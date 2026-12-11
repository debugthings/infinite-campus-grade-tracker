from __future__ import annotations

import datetime as dt
import json
import math
import threading
from collections import Counter
from typing import Any

from flask import Flask, jsonify, render_template, request

from job_progress import begin_job, end_job, get_progress, set_progress
from trackerlib import (
    NORMALIZED_DIR,
    OVERRIDES_PATH,
    ROOT,
    SIGHTINGS_PATH,
    add_course_assignment,
    add_pair_link,
    add_title_alias,
    classify_grade,
    delete_pair_link,
    delete_title_alias,
    date_only,
    empty_scrape_diff,
    ensure_dirs,
    format_grade_badge_html,
    format_rich_text_html,
    get_ui_prefs,
    load_config,
    load_overrides,
    load_sightings,
    names_match,
    normalize_text,
    resolve_webcal_for_student,
    run_pipeline,
    save_config,
    save_ui_prefs,
    save_overrides,
    set_informational_titles,
    student_slug,
    summarize_lead_days,
    upsert_row_override,
    validate_webcal_url,
)

app = Flask(__name__, template_folder=str(ROOT / "templates"))
app.jinja_env.filters["richtext"] = format_rich_text_html
app.jinja_env.filters["gradebadge"] = format_grade_badge_html


def format_short_date(value: Any) -> str:
    text = date_only(normalize_text(value)) or ""
    return text or "—"


def format_short_datetime(value: Any) -> str:
    text = normalize_text(value)
    if not text:
        return "—"
    if "T" in text:
        return text.replace("T", " ")[:16]
    return text[:10]


app.jinja_env.filters["shortdate"] = format_short_date
app.jinja_env.filters["shortdt"] = format_short_datetime
_job_lock = threading.Lock()
_last_error: str | None = None


def parse_datetime(value: Any) -> dt.datetime | None:
    text = normalize_text(value)
    if not text:
        return None
    try:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            return dt.datetime.fromisoformat(text).astimezone()
        cleaned = text.replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(cleaned)
        if parsed.tzinfo is None:
            return parsed.astimezone()
        return parsed
    except ValueError:
        return None


def days_between(start: dt.datetime | None, end: dt.datetime | None) -> int | None:
    if not start or not end:
        return None
    return (end.date() - start.date()).days


def lag_bucket(days: int) -> str:
    if days < 0:
        return "beforeAssign"
    if days <= 1:
        return "0-1"
    if days <= 7:
        return "2-7"
    if days <= 14:
        return "8-14"
    if days <= 30:
        return "15-30"
    return "31+"


def due_date_for_badge(item: dict[str, Any]) -> dt.datetime | None:
    """Pick the due timestamp parents should see on ungraded rows.

    Merged / IC rows use Infinite Campus dueDate; calendar-only rows use DTSTART.
    """
    source = normalize_text(item.get("source")).lower()
    if source == "calendar":
        return parse_datetime(item.get("dueDateFromCalendar") or item.get("bestDueDate"))
    return parse_datetime(item.get("dueDateFromIC") or item.get("bestDueDate"))


def format_due_in_badge(delta_days: int) -> dict[str, str]:
    if delta_days < 0:
        overdue = abs(delta_days)
        if overdue == 1:
            return {"kind": "due", "label": "1 day overdue", "tone": "danger"}
        if overdue < 7:
            return {"kind": "due", "label": f"{overdue} days overdue", "tone": "danger"}
        weeks = max(1, overdue // 7)
        label = "1 week overdue" if weeks == 1 else f"{weeks} weeks overdue"
        return {"kind": "due", "label": label, "tone": "danger"}
    if delta_days == 0:
        return {"kind": "due", "label": "due today", "tone": "danger"}
    if delta_days == 1:
        return {"kind": "due", "label": "due tomorrow", "tone": "warn"}
    if delta_days < 7:
        return {"kind": "due", "label": f"due in {delta_days} days", "tone": "info"}
    weeks = delta_days // 7
    label = "due in 1 week" if weeks == 1 else f"due in {weeks} weeks"
    tone = "info" if weeks <= 2 else "neutral"
    return {"kind": "due", "label": label, "tone": tone}


def due_badge_for_assignment(item: dict[str, Any], completion: str) -> dict[str, str] | None:
    if completion == "graded":
        return None
    if normalize_text(item.get("itemKind")).lower() == "informational":
        return None
    if normalize_text(item.get("grade")) or normalize_text(item.get("icGradedAt")):
        return None
    due = due_date_for_badge(item)
    if not due:
        return None
    today = dt.datetime.now().astimezone().date()
    delta_days = (due.date() - today).days
    source = normalize_text(item.get("source")).lower()
    # Overdue is gradebook-only: Infinite Campus / merged rows with a due date.
    # Calendar-only events can show upcoming due cues, never overdue.
    if delta_days < 0 and source not in {"ic", "merged"}:
        return None
    return format_due_in_badge(delta_days)


def enrich_assignment(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    completion = item.get("completion") or (
        "missing" if item.get("missing") else ("graded" if item.get("grade") else "assigned")
    )
    item_kind = normalize_text(item.get("itemKind")) or "graded_work"
    grade_info = classify_grade(item.get("grade"))
    assigned = parse_datetime(item.get("icAssignedAt"))
    graded = parse_datetime(item.get("icGradedAt"))
    due = parse_datetime(item.get("bestDueDate"))
    badge_due = due_date_for_badge(item)
    # Only authentic calendar CREATED counts in publish-order comparisons — not import time.
    first_cal = parse_datetime(item.get("calendarCreatedAt"))
    first_ic = parse_datetime(item.get("firstSeenIcAt"))
    grading_lag = days_between(assigned, graded)
    graded_vs_due = days_between(due, graded)
    cal_before_ic = days_between(first_cal, first_ic) if first_cal else None

    insight_bits: list[str] = []
    analytics_badges: list[dict[str, str]] = []
    if item_kind == "informational":
        analytics_badges.append({"kind": "info", "label": "info / agenda", "tone": "neutral"})
        insight_bits.append("informational (non-graded)")
    due_badge = due_badge_for_assignment(item, completion)
    if due_badge:
        analytics_badges.append(due_badge)
        insight_bits.append(due_badge["label"])
    if badge_due and item_kind != "informational":
        due_delta = (badge_due.date() - dt.datetime.now().astimezone().date()).days
        source = normalize_text(item.get("source")).lower()
        if due_delta < 0 and source not in {"ic", "merged"}:
            pass
        else:
            item["dueBadgeDate"] = badge_due.date().isoformat()
            item["dueInDays"] = due_delta
    lead = item.get("leadDays")
    lead_tone = "neutral"
    if lead is not None:
        try:
            lead_int = int(lead)
            if lead_int < 0:
                lead_tone = "danger"
                label = f"seen {abs(lead_int)}d after due"
            elif lead_int <= 1:
                lead_tone = "warn"
                label = f"{lead_int}d notice"
            elif lead_int <= 7:
                lead_tone = "info"
                label = f"{lead_int}d notice"
            else:
                lead_tone = "good"
                label = f"{lead_int}d notice"
            insight_bits.append(
                f"{lead_int}d notice before due" if lead_int >= 0 else f"first seen {abs(lead_int)}d after due"
            )
            analytics_badges.append({"kind": "lead", "label": label, "tone": lead_tone})
        except (TypeError, ValueError):
            pass

    lag_tone = "neutral"
    if grading_lag is not None:
        if grading_lag < 0:
            lag_tone = "accent"
            label = f"graded {abs(grading_lag)}d before assign"
            insight_bits.append(f"graded {abs(grading_lag)}d before listed assign date")
        elif grading_lag <= 1:
            lag_tone = "good"
            label = f"{grading_lag}d assign→grade"
            insight_bits.append(label)
        elif grading_lag <= 7:
            lag_tone = "info"
            label = f"{grading_lag}d assign→grade"
            insight_bits.append(label)
        elif grading_lag <= 14:
            lag_tone = "warn"
            label = f"{grading_lag}d assign→grade"
            insight_bits.append(label)
        else:
            lag_tone = "danger"
            label = f"{grading_lag}d assign→grade"
            insight_bits.append(label)
        analytics_badges.append({"kind": "lag", "label": label, "tone": lag_tone})

    source = normalize_text(item.get("source")).lower()
    if source == "calendar":
        analytics_badges.append({"kind": "source", "label": "Schoology Only", "tone": "calendar"})
        insight_bits.append("Schoology only")
    elif source == "ic":
        analytics_badges.append({"kind": "source", "label": "IC Only", "tone": "ic"})
        insight_bits.append("IC only")

    first_tone = "neutral"
    if cal_before_ic is not None:
        if cal_before_ic > 0:
            first_tone = "calendar"
            label = f"Schoology +{cal_before_ic}d"
            insight_bits.append(f"Schoology beat IC by {cal_before_ic}d")
        elif cal_before_ic < 0:
            first_tone = "ic"
            label = f"IC +{abs(cal_before_ic)}d"
            insight_bits.append(f"IC beat Schoology by {abs(cal_before_ic)}d")
        else:
            first_tone = "merged"
            label = "same-day first seen"
            insight_bits.append("Schoology & IC same day")
        analytics_badges.append({"kind": "first", "label": label, "tone": first_tone})

    graded_vs_due_tone = "neutral"
    if graded_vs_due is not None:
        if graded_vs_due < 0:
            graded_vs_due_tone = "good"
        elif graded_vs_due == 0:
            graded_vs_due_tone = "info"
        elif graded_vs_due <= 7:
            graded_vs_due_tone = "warn"
        else:
            graded_vs_due_tone = "danger"

    item.update(
        {
            "completion": completion,
            "gradePercent": grade_info.get("percent"),
            "gradeLetter": grade_info.get("letter") or "",
            "gradeBand": grade_info.get("band") or "none",
            "gradingLagDays": grading_lag,
            "gradedVsDueDays": graded_vs_due,
            "calendarVsIcDays": cal_before_ic,
            "itemKind": item_kind,
            "analyticsInsight": " · ".join(insight_bits),
            "analyticsBadges": analytics_badges,
            "leadTone": lead_tone,
            "lagTone": lag_tone,
            "firstSeenTone": first_tone,
            "gradedVsDueTone": graded_vs_due_tone,
        }
    )
    return item


def _rerun_merge_unlocked() -> dict[str, Any]:
    set_progress("Re-merging with item overrides…", phase="overrides", step=1, total=2)
    result = run_pipeline()
    set_progress("Overrides applied.", phase="done", step=2, total=2)
    return result


def empty_dashboard_analytics() -> dict[str, Any]:
    return {
        "scope": "all",
        "scopeLabel": "All classes",
        "counts": {
            "total": 0,
            "graded": 0,
            "assigned": 0,
            "missing": 0,
            "new": 0,
            "updated": 0,
        },
        "gradeLetters": {"A": 0, "B": 0, "C": 0, "D": 0, "F": 0, "none": 0},
        "firstSeen": {"calendar": 0, "ic": 0, "unknown": 0},
        "gradingLag": {
            "count": 0,
            "medianDays": None,
            "meanDays": None,
            "negativeCount": 0,
            "buckets": {
                "beforeAssign": 0,
                "0-1": 0,
                "2-7": 0,
                "8-14": 0,
                "15-30": 0,
                "31+": 0,
            },
        },
        "lead": {
            "count": 0,
            "medianDays": None,
            "buckets": {"0-1": 0, "2-7": 0, "8-14": 0, "15-30": 0, "31+": 0, "afterDue": 0},
        },
        "gradingLagBySubject": [],
        "avgPercentBySubject": [],
        "processNotes": [],
        "chart": {
            "gradeLetters": {"labels": [], "values": []},
            "leadBuckets": {"labels": [], "values": []},
            "gradingLagBuckets": {"labels": [], "values": []},
            "firstSeen": {"labels": [], "values": []},
            "subjectGrades": {"labels": [], "values": []},
            "subjectTurnaround": {"labels": [], "values": []},
        },
    }


def first_seen_channel(row: dict[str, Any]) -> str:
    """Which source showed the work first for dashboard charts.

    Prefers leadChannel when present. Calendar-only (unmerged) Schoology items
    count as Schoology even when ICS CREATED / leadChannel is missing.
    """
    channel = normalize_text(row.get("leadChannel")).lower()
    if channel in {"ic", "calendar"}:
        return channel

    source = normalize_text(row.get("source")).lower()
    if source == "calendar":
        return "calendar"
    if source == "ic":
        return "ic"

    has_cal = bool(normalize_text(row.get("firstSeenCalendarAt")))
    has_ic = bool(normalize_text(row.get("firstSeenIcAt")) or normalize_text(row.get("icAssignedAt")))
    if has_cal and not has_ic:
        return "calendar"
    if has_ic and not has_cal:
        return "ic"
    return "unknown"


def build_process_notes(
    assignments: list[dict[str, Any]],
    grading_lags: list[int],
    lead_stats: dict[str, Any],
    *,
    scope_label: str,
) -> list[str]:
    notes: list[str] = []
    if scope_label and scope_label != "All classes":
        notes.append(f"Patterns below are limited to {scope_label}.")
    if lead_stats.get("medianDays") is not None:
        notes.append(
            f"Typical advance notice is about {lead_stats['medianDays']} days "
            f"(median across {lead_stats.get('count') or 0} dated assignments)."
        )
    if grading_lags:
        ordered = sorted(grading_lags)
        median = ordered[len(ordered) // 2]
        negative = sum(1 for value in grading_lags if value < 0)
        notes.append(
            f"Median assign→grade turnaround is {median} day(s) "
            f"across {len(grading_lags)} graded items."
        )
        if negative:
            share = round(100 * negative / len(grading_lags))
            notes.append(
                f"{negative} grades ({share}%) were entered before the listed assign date — "
                "teachers often create future-dated assignments and score earlier work first."
            )
    cal_first = sum(1 for row in assignments if first_seen_channel(row) == "calendar")
    ic_first = sum(1 for row in assignments if first_seen_channel(row) == "ic")
    if cal_first or ic_first:
        notes.append(
            f"First visibility: {cal_first} via Schoology (including calendar-only items), "
            f"{ic_first} via Infinite Campus. For merged work, the earlier of the two wins."
        )
    notes.append(
        "Assigned = Infinite Campus assignedDate. Graded = scoreModifiedDate. "
        "Schoology calendar-only rows count under Schoology even when ICS CREATED is missing."
    )
    return notes


def build_dashboard_analytics(
    assignments: list[dict[str, Any]],
    courses: list[dict[str, Any]],
    *,
    scope: str = "all",
    scope_label: str = "All classes",
) -> dict[str, Any]:
    analytics = empty_dashboard_analytics()
    analytics["scope"] = scope
    analytics["scopeLabel"] = scope_label
    letter_counts: Counter[str] = Counter()
    first_seen_counts: Counter[str] = Counter()
    grading_lags: list[int] = []
    lead_values: list[int] = []
    lag_buckets = analytics["gradingLag"]["buckets"]
    lag_by_subject: dict[str, list[int]] = {}
    percent_by_subject: dict[str, list[float]] = {}

    # Info/agenda rows stay out of assignment counts and pattern stats.
    work_rows = [
        row
        for row in assignments
        if normalize_text(row.get("itemKind")).lower() != "informational"
    ]

    for row in work_rows:
        completion = row.get("completion") or "assigned"
        analytics["counts"]["total"] += 1
        if completion == "graded":
            analytics["counts"]["graded"] += 1
        elif completion == "missing":
            analytics["counts"]["missing"] += 1
        else:
            analytics["counts"]["assigned"] += 1
        if row.get("change") == "new":
            analytics["counts"]["new"] += 1
        elif row.get("change") == "updated":
            analytics["counts"]["updated"] += 1

        letter = normalize_text(row.get("gradeLetter")).upper()
        if letter in {"A", "B", "C", "D", "F"}:
            letter_counts[letter] += 1
        else:
            letter_counts["none"] += 1

        channel = first_seen_channel(row)
        first_seen_counts[channel] += 1

        subject = normalize_text(row.get("subject")) or "Uncategorized"
        percent = row.get("gradePercent")
        if isinstance(percent, (int, float)) and not math.isnan(float(percent)):
            percent_by_subject.setdefault(subject, []).append(float(percent))

        lead = row.get("leadDays")
        if lead is not None:
            try:
                lead_values.append(int(lead))
            except (TypeError, ValueError):
                pass

        lag = row.get("gradingLagDays")
        if isinstance(lag, int):
            grading_lags.append(lag)
            lag_buckets[lag_bucket(lag)] = lag_buckets.get(lag_bucket(lag), 0) + 1
            lag_by_subject.setdefault(subject, []).append(lag)

    for letter in ("A", "B", "C", "D", "F", "none"):
        analytics["gradeLetters"][letter] = int(letter_counts.get(letter, 0))
    for channel in ("calendar", "ic", "unknown"):
        analytics["firstSeen"][channel] = int(first_seen_counts.get(channel, 0))

    lead_stats = summarize_lead_days(lead_values)
    analytics["lead"] = {
        "count": lead_stats.get("count") or 0,
        "medianDays": lead_stats.get("medianDays"),
        "buckets": lead_stats.get("buckets")
        or {"0-1": 0, "2-7": 0, "8-14": 0, "15-30": 0, "31+": 0, "afterDue": 0},
    }

    lag_stats = summarize_lead_days([max(0, value) for value in grading_lags])
    analytics["gradingLag"].update(
        {
            "count": len(grading_lags),
            "medianDays": lag_stats.get("medianDays"),
            "meanDays": lag_stats.get("meanDays"),
            "negativeCount": sum(1 for value in grading_lags if value < 0),
            "buckets": lag_buckets,
        }
    )

    subject_turnaround = []
    for subject, values in sorted(lag_by_subject.items(), key=lambda item: item[0].lower()):
        stats = summarize_lead_days([max(0, value) for value in values])
        subject_turnaround.append(
            {
                "subject": subject,
                "count": len(values),
                "medianDays": stats.get("medianDays"),
                "negativeCount": sum(1 for value in values if value < 0),
            }
        )
    analytics["gradingLagBySubject"] = subject_turnaround

    avg_percents = []
    for subject, values in sorted(percent_by_subject.items(), key=lambda item: item[0].lower()):
        avg_percents.append(
            {
                "subject": subject,
                "count": len(values),
                "avgPercent": round(sum(values) / len(values), 1),
            }
        )
    analytics["avgPercentBySubject"] = avg_percents
    analytics["processNotes"] = build_process_notes(
        work_rows,
        grading_lags,
        lead_stats,
        scope_label=scope_label,
    )

    letter_labels = ["A", "B", "C", "D", "F", "No grade"]
    letter_values = [
        analytics["gradeLetters"]["A"],
        analytics["gradeLetters"]["B"],
        analytics["gradeLetters"]["C"],
        analytics["gradeLetters"]["D"],
        analytics["gradeLetters"]["F"],
        analytics["gradeLetters"]["none"],
    ]
    lead_labels = ["0–1d", "2–7d", "8–14d", "15–30d", "31d+", "After due"]
    lead_keys = ["0-1", "2-7", "8-14", "15-30", "31+", "afterDue"]
    lag_labels = ["Before assign", "0–1d", "2–7d", "8–14d", "15–30d", "31d+"]
    lag_keys = ["beforeAssign", "0-1", "2-7", "8-14", "15-30", "31+"]
    lead_buckets = analytics["lead"]["buckets"]

    scoped_courses = courses
    if scope != "all":
        scoped_courses = [
            course
            for course in courses
            if normalize_text(course.get("subject")) == scope
        ] or [
            {
                "subject": scope,
                "overallGradeLetter": "",
                "overallGrade": "",
            }
        ]

    course_labels = [normalize_text(course.get("subject")) for course in scoped_courses]
    course_values = []
    for course in scoped_courses:
        letter = normalize_text(course.get("overallGradeLetter") or course.get("overallGrade")).upper()
        score = {"A": 95, "B": 85, "C": 75, "D": 65, "F": 50}.get(letter[:1] if letter else "", None)
        if score is None:
            match = next(
                (
                    item["avgPercent"]
                    for item in avg_percents
                    if item["subject"] == normalize_text(course.get("subject"))
                ),
                None,
            )
            score = match
        course_values.append(score if score is not None else 0)

    turnaround_rows = subject_turnaround
    if scope != "all":
        turnaround_rows = [item for item in subject_turnaround if item["subject"] == scope]

    analytics["chart"] = {
        "gradeLetters": {"labels": letter_labels, "values": letter_values},
        "leadBuckets": {
            "labels": lead_labels,
            "values": [int(lead_buckets.get(key, 0)) for key in lead_keys],
        },
        "gradingLagBuckets": {
            "labels": lag_labels,
            "values": [int(lag_buckets.get(key, 0)) for key in lag_keys],
        },
        "firstSeen": {
            "labels": ["Schoology first", "Infinite Campus first", "Unknown"],
            "values": [
                int(analytics["firstSeen"]["calendar"]),
                int(analytics["firstSeen"]["ic"]),
                int(analytics["firstSeen"]["unknown"]),
            ],
        },
        "subjectGrades": {"labels": course_labels, "values": course_values},
        "subjectTurnaround": {
            "labels": [item["subject"] for item in turnaround_rows],
            "values": [
                item["medianDays"] if item["medianDays"] is not None else 0 for item in turnaround_rows
            ],
        },
    }
    return analytics


def build_analytics_bundle(
    assignments: list[dict[str, Any]],
    courses: list[dict[str, Any]],
) -> dict[str, Any]:
    overall = build_dashboard_analytics(assignments, courses, scope="all", scope_label="All classes")
    by_subject: dict[str, Any] = {}
    subjects = sorted(
        {normalize_text(row.get("subject")) or "Uncategorized" for row in assignments},
        key=str.lower,
    )
    for subject in subjects:
        filtered = [
            row
            for row in assignments
            if (normalize_text(row.get("subject")) or "Uncategorized") == subject
        ]
        by_subject[subject] = build_dashboard_analytics(
            filtered,
            courses,
            scope=subject,
            scope_label=subject,
        )
    return {"all": overall, "bySubject": by_subject}


def empty_lead_time() -> dict[str, Any]:
    empty_stats = {
        "count": 0,
        "observedCount": 0,
        "meanDays": None,
        "medianDays": None,
        "p25Days": None,
        "p75Days": None,
        "minDays": None,
        "maxDays": None,
        "buckets": {"0-1": 0, "2-7": 0, "8-14": 0, "15-30": 0, "31+": 0, "afterDue": 0},
    }
    return {
        "explanation": "",
        "overall": dict(empty_stats),
        "calendar": dict(empty_stats),
        "infiniteCampus": dict(empty_stats),
        "bySubject": [],
        "samples": [],
    }


def empty_summary() -> dict[str, Any]:
    return {
        "upcoming": [],
        "missing": [],
        "calendarOnly": [],
        "icOnly": [],
        "all": [],
        "courses": [],
        "leadTime": empty_lead_time(),
        "scrapeDiff": empty_scrape_diff(),
        "analytics": empty_dashboard_analytics(),
        "analyticsBundle": {"all": empty_dashboard_analytics(), "bySubject": {}},
        "filters": {
            "teachers": [],
            "subjects": [],
            "sources": [],
            "changes": [],
            "kinds": [],
        },
        "linkCandidates": {"ic": [], "calendar": []},
    }


def load_latest_summary() -> dict[str, Any]:
    path = NORMALIZED_DIR / "latest-merged.json"
    empty = {
        "generatedAt": "",
        "student": "",
        "students": [],
        "summary": empty_summary(),
    }
    if not path.exists():
        return empty
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return empty
    return payload if isinstance(payload, dict) else empty


def course_teacher_maps(payload: dict[str, Any] | None = None) -> tuple[dict[str, str], dict[str, str]]:
    """Return subject→teacher and teacher→subject maps from latest course cards."""
    data = payload if isinstance(payload, dict) else load_latest_summary()
    subject_teachers: dict[str, str] = {}
    teacher_subjects: dict[str, str] = {}

    def ingest(courses: Any) -> None:
        if not isinstance(courses, list):
            return
        for course in courses:
            if not isinstance(course, dict):
                continue
            subject = normalize_text(course.get("subject"))
            teacher = normalize_text(course.get("teacher"))
            if not subject or not teacher:
                continue
            subject_teachers[subject.lower()] = teacher
            teacher_subjects.setdefault(teacher.lower(), subject)

    students = data.get("students")
    if isinstance(students, list) and students:
        for item in students:
            if not isinstance(item, dict):
                continue
            summary = item.get("summary") or {}
            ingest(summary.get("courses"))
    else:
        summary = data.get("summary") or empty_summary()
        ingest(summary.get("courses"))
    return subject_teachers, teacher_subjects


def subject_teacher_lookup(payload: dict[str, Any] | None = None) -> dict[str, str]:
    """Map class/subject name → teacher from the latest merge course cards."""
    return course_teacher_maps(payload)[0]


def resolve_teacher_for_subject(subject: str, teacher: str | None = None) -> str:
    cleaned_teacher = normalize_text(teacher)
    if cleaned_teacher:
        return cleaned_teacher
    cleaned_subject = normalize_text(subject)
    if not cleaned_subject:
        return ""
    return subject_teacher_lookup().get(cleaned_subject.lower(), "")


def resolve_subject_for_teacher(teacher: str, subject: str | None = None) -> str:
    cleaned_subject = normalize_text(subject)
    if cleaned_subject:
        return cleaned_subject
    cleaned_teacher = normalize_text(teacher)
    if not cleaned_teacher:
        return ""
    return course_teacher_maps()[1].get(cleaned_teacher.lower(), "")


def has_dashboard_data(payload: dict[str, Any]) -> bool:
    students = payload.get("students")
    if isinstance(students, list) and students:
        return True
    summary = payload.get("summary") or {}
    return bool(summary.get("all") or summary.get("courses"))


def with_unknown_filter_option(options: list[Any], rows: list[dict[str, Any]], field: str) -> list[str]:
    """Ensure Unknown is available when blank subject/teacher rows exist."""
    cleaned = [normalize_text(item) for item in options if normalize_text(item)]
    cleaned = [item for item in cleaned if item.lower() != "unknown"]
    has_blank = any(not normalize_text(row.get(field)) for row in rows)
    if has_blank:
        return ["Unknown", *cleaned]
    return cleaned


def _view_student(name: str, summary: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    filters = summary.get("filters") or {}
    webcal_url = resolve_webcal_for_student(config, name)
    courses = summary.get("courses", [])
    lead_time = summary.get("leadTime") or empty_lead_time()
    enriched_all = [enrich_assignment(row) for row in summary.get("all", [])]
    analytics_bundle = build_analytics_bundle(enriched_all, courses)
    analytics = analytics_bundle["all"]
    subject_teachers = {
        normalize_text(course.get("subject")): normalize_text(course.get("teacher"))
        for course in courses
        if isinstance(course, dict)
        and normalize_text(course.get("subject"))
        and normalize_text(course.get("teacher"))
    }
    teacher_subjects: dict[str, str] = {}
    for subject_name, teacher_name in subject_teachers.items():
        # First course wins when a teacher has multiple classes.
        teacher_subjects.setdefault(teacher_name, subject_name)
    return {
        "student": name,
        "slug": student_slug(name),
        "webcalUrl": webcal_url,
        "hasWebcal": bool(webcal_url),
        "subjectTeachers": subject_teachers,
        "teacherSubjects": teacher_subjects,
        "summary": {
            "upcoming": summary.get("upcoming", []),
            "missing": summary.get("missing", []),
            "calendarOnly": summary.get("calendarOnly", []),
            "icOnly": summary.get("icOnly", []),
            "all": enriched_all,
            "courses": courses,
            "leadTime": lead_time,
            "scrapeDiff": summary.get("scrapeDiff") or empty_scrape_diff(),
            "analytics": analytics,
            "analyticsBundle": analytics_bundle,
            "filters": {
                "teachers": with_unknown_filter_option(
                    filters.get("teachers", []), enriched_all, "teacher"
                ),
                "subjects": with_unknown_filter_option(
                    filters.get("subjects", []), enriched_all, "subject"
                ),
                "sources": [
                    key
                    for key in ("ic", "calendar", "merged")
                    if key in {
                        normalize_text(item).lower()
                        for item in (filters.get("sources") or [])
                    }
                    or any(
                        normalize_text(row.get("source")).lower() == key
                        for row in enriched_all
                    )
                ]
                or list(filters.get("sources") or []),
                "changes": filters.get("changes", []),
                "kinds": filters.get("kinds", []),
            },
            "linkCandidates": summary.get("linkCandidates")
            or {"ic": [], "calendar": []},
        },
    }


def students_for_view(payload: dict[str, Any]) -> list[dict[str, Any]]:
    if not has_dashboard_data(payload):
        return []

    config = load_config()
    students = payload.get("students")
    if isinstance(students, list) and students:
        result = []
        for item in students:
            name = item.get("student") or "Student"
            summary = item.get("summary") or empty_summary()
            result.append(_view_student(name, summary, config))
        return result

    # Legacy single-summary payload.
    name = payload.get("student") or config.get("student_name") or "Student"
    summary = payload.get("summary") or empty_summary()
    return [_view_student(name, summary, config)]


def has_any_webcal(config: dict[str, Any]) -> bool:
    if str(config.get("schoology_webcal_url") or "").strip():
        return True
    return any(
        isinstance(item, dict) and str(item.get("schoology_webcal_url") or "").strip()
        for item in config.get("students", [])
    )


@app.get("/")
def dashboard():
    ensure_dirs()
    payload = load_latest_summary()
    config = load_config()
    students = students_for_view(payload)
    missing_webcal = [item["student"] for item in students if not item.get("hasWebcal")]
    first_launch = not students
    return render_template(
        "dashboard.html",
        generated_at=payload.get("generatedAt", ""),
        students=students,
        has_webcal=has_any_webcal(config),
        missing_webcal=missing_webcal,
        needs_webcal_setup=bool(students) and bool(missing_webcal),
        first_launch=first_launch,
        ui=get_ui_prefs(config),
    )


@app.get("/help")
def help_page():
    return render_template("help.html")


@app.get("/settings")
def settings_page():
    ensure_dirs()
    payload = load_latest_summary()
    config = load_config()
    students = students_for_view(payload)
    # Include configured students even before a merge so calendars can be set.
    if not students:
        for item in config.get("students") or []:
            if not isinstance(item, dict):
                continue
            name = normalize_text(item.get("name"))
            if not name:
                continue
            url = str(item.get("schoology_webcal_url") or "").strip()
            students.append(
                {
                    "student": name,
                    "slug": student_slug(name),
                    "webcalUrl": url,
                    "hasWebcal": bool(url),
                }
            )
    overrides = load_overrides()
    schedule = _schedule_view(config)
    return render_template(
        "settings.html",
        students=students,
        overrides=overrides,
        missing_webcal=[item["student"] for item in students if not item.get("hasWebcal")],
        has_students=bool(students),
        ui=get_ui_prefs(config),
        scheduler=schedule["scheduler"],
        holidays=schedule["holidays"],
        schedule_status=schedule["status"],
        weekdays=[(0, "Mon"), (1, "Tue"), (2, "Wed"), (3, "Thu"), (4, "Fri"), (5, "Sat"), (6, "Sun")],
    )


def _format_schedule_time(value: Any, tz: dt.tzinfo) -> str:
    if not value:
        return ""
    try:
        parsed = dt.datetime.fromisoformat(str(value))
    except ValueError:
        return str(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    local = parsed.astimezone(tz)
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{local.strftime('%a %b')} {local.day}, {hour}:{local.strftime('%M %p')}"


def _plain_schedule_reason(reason: str) -> str:
    text = str(reason or "").strip()
    if text == "active":
        return "Today is a refresh day."
    if text == "scheduler disabled":
        return "Automatic refresh is off."
    if text.startswith("inactive weekday"):
        return "Today is not one of the selected weekdays."
    if text.startswith("before school_year_start"):
        return "Today is before the school year starts."
    if text.startswith("after school_year_end"):
        return "Today is after the school year ends."
    if text.startswith("holiday"):
        return f"Today is skipped ({text.removeprefix('holiday').strip(' ()') or 'holiday'})."
    return text or "No refresh is scheduled."


def _schedule_view(config: dict[str, Any] | None = None) -> dict[str, Any]:
    from scheduler import check_active_day, holidays_for_form, load_scheduler_config
    from storage import get_store
    from zoneinfo import ZoneInfo

    sched = load_scheduler_config(config)
    tz = ZoneInfo(str(sched.get("timezone") or "America/Denver"))
    today = dt.datetime.now(tz).date()
    active, reason = check_active_day(today, sched)
    enabled = bool(sched.get("enabled", True))
    state = get_store().get_scheduler_state()
    return {
        "scheduler": sched,
        "holidays": holidays_for_form(sched),
        "status": {
            "today": "Automatic refresh is off." if not enabled else _plain_schedule_reason(reason),
            "today_active": enabled and active,
            "next_run": _format_schedule_time(state.get("next_run_at"), tz) if enabled else "",
            "last_run": _format_schedule_time(state.get("last_run_at"), tz),
            "last_status": str(state.get("last_status") or ""),
            "last_error": str(state.get("last_error") or "").strip(),
        },
    }


def _request_webcal_url() -> str | None:
    payload = request.get_json(silent=True) or {}
    value = payload.get("webcal_url") or request.args.get("webcal_url") or ""
    value = str(value).strip()
    return value or None


@app.get("/api/status")
def status():
    payload = load_latest_summary()
    students = students_for_view(payload)
    config = load_config()
    return jsonify(
        {
            "generatedAt": payload.get("generatedAt"),
            "students": [
                {
                    "name": item["student"],
                    "hasWebcal": bool(item.get("hasWebcal")),
                }
                for item in students
            ],
            "studentCount": len(students),
            "missingWebcal": [item["student"] for item in students if not item.get("hasWebcal")],
            "upcomingCount": sum(len(item["summary"]["upcoming"]) for item in students),
            "missingCount": sum(len(item["summary"]["missing"]) for item in students),
            "assignmentCount": sum(len(item["summary"]["all"]) for item in students),
            "lastError": _last_error,
            "hasMergedData": (NORMALIZED_DIR / "latest-merged.json").exists(),
            "hasWebcalUrl": has_any_webcal(config),
        }
    )


@app.get("/api/students")
def list_students():
    payload = load_latest_summary()
    students = students_for_view(payload)
    return jsonify(
        {
            "students": [
                {
                    "name": item["student"],
                    "slug": item["slug"],
                    "hasWebcal": bool(item.get("hasWebcal")),
                }
                for item in students
            ],
            "missingWebcal": [item["student"] for item in students if not item.get("hasWebcal")],
        }
    )


@app.get("/api/meta")
def meta_analysis():
    payload = load_latest_summary()
    students = students_for_view(payload)
    sightings = load_sightings()
    return jsonify(
        {
            "generatedAt": payload.get("generatedAt"),
            "sightingsPath": str(SIGHTINGS_PATH),
            "sightingCount": len(sightings.get("items") or {}),
            "students": [
                {
                    "name": item["student"],
                    "leadTime": item["summary"].get("leadTime") or empty_lead_time(),
                }
                for item in students
            ],
            "meta": payload.get("meta") or {},
        }
    )


@app.get("/api/progress")
def progress():
    return jsonify(get_progress())


@app.get("/api/overrides")
def get_overrides():
    store = load_overrides()
    return jsonify({"ok": True, "overrides": store, "path": str(OVERRIDES_PATH)})


@app.put("/api/overrides")
def put_overrides():
    payload = request.get_json(silent=True) or {}
    store = payload.get("overrides") if isinstance(payload.get("overrides"), dict) else payload
    if not isinstance(store, dict):
        return jsonify({"error": "Provide overrides object."}), 400
    save_overrides(store)
    if not _job_lock.acquire(blocking=False):
        return jsonify({"ok": True, "overrides": load_overrides(), "warning": "Saved; remesh skipped (job running)."}), 200
    try:
        begin_job("overrides", "Saving overrides and re-merging…", total=2)
        result = _rerun_merge_unlocked()
        end_job("Overrides saved and merge refreshed.")
        return jsonify({"ok": True, "overrides": load_overrides(), "result": result, "progress": get_progress()})
    except Exception as exc:
        end_job("Override save failed.", error=str(exc))
        return jsonify({"error": str(exc), "progress": get_progress()}), 500
    finally:
        _job_lock.release()


@app.post("/api/overrides/row")
def overrides_row():
    payload = request.get_json(silent=True) or {}
    key = normalize_text(payload.get("key"))
    if not key:
        return jsonify({"error": "Provide key."}), 400
    kind = payload.get("kind")
    teacher = payload.get("teacher") if "teacher" in payload else None
    subject = payload.get("subject") if "subject" in payload else None
    if kind is None and teacher is None and subject is None:
        return jsonify({"error": "Provide kind, teacher, and/or subject."}), 400
    if subject is not None and (teacher is None or not normalize_text(teacher)):
        teacher = resolve_teacher_for_subject(str(subject), None) or teacher
    if teacher is not None and (subject is None or not normalize_text(subject)):
        subject = resolve_subject_for_teacher(str(teacher), None) or subject
    upsert_row_override(
        key=key,
        kind=None if kind is None else str(kind),
        teacher=None if teacher is None else str(teacher),
        subject=None if subject is None else str(subject),
    )
    if payload.get("title") and (teacher or subject):
        add_course_assignment(
            title=str(payload.get("title") or ""),
            calendar_uid=str(payload.get("calendarUid") or ""),
            subject=str(subject or ""),
            teacher=str(teacher or ""),
        )
    if not _job_lock.acquire(blocking=False):
        return jsonify({"ok": True, "overrides": load_overrides(), "warning": "Saved; remesh skipped (job running)."})
    try:
        begin_job("overrides", "Updating row override…", total=2)
        result = _rerun_merge_unlocked()
        end_job("Row override applied.")
        return jsonify({"ok": True, "overrides": load_overrides(), "result": result, "progress": get_progress()})
    except Exception as exc:
        end_job("Row override failed.", error=str(exc))
        return jsonify({"error": str(exc), "progress": get_progress()}), 500
    finally:
        _job_lock.release()


@app.post("/api/overrides/alias")
def overrides_alias():
    payload = request.get_json(silent=True) or {}
    titles = payload.get("titles") or []
    if not isinstance(titles, list):
        return jsonify({"error": "Provide titles: [a, b, …]."}), 400
    try:
        store = add_title_alias(
            [str(item) for item in titles],
            alias_id=str(payload.get("id") or ""),
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if not _job_lock.acquire(blocking=False):
        return jsonify({"ok": True, "overrides": store, "warning": "Saved; remesh skipped (job running)."})
    try:
        begin_job("overrides", "Saving title alias…", total=2)
        result = _rerun_merge_unlocked()
        end_job("Title alias applied.")
        return jsonify({"ok": True, "overrides": load_overrides(), "result": result, "progress": get_progress()})
    except Exception as exc:
        end_job("Alias save failed.", error=str(exc))
        return jsonify({"error": str(exc), "progress": get_progress()}), 500
    finally:
        _job_lock.release()


@app.delete("/api/overrides/alias")
def overrides_alias_delete():
    payload = request.get_json(silent=True) or {}
    try:
        store = delete_title_alias(str(payload.get("id") or request.args.get("id") or ""))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if not _job_lock.acquire(blocking=False):
        return jsonify({"ok": True, "overrides": store, "warning": "Saved; remesh skipped (job running)."})
    try:
        begin_job("overrides", "Deleting title alias…", total=2)
        result = _rerun_merge_unlocked()
        end_job("Title alias deleted.")
        return jsonify({"ok": True, "overrides": load_overrides(), "result": result, "progress": get_progress()})
    except Exception as exc:
        end_job("Alias delete failed.", error=str(exc))
        return jsonify({"error": str(exc), "progress": get_progress()}), 500
    finally:
        _job_lock.release()


@app.delete("/api/overrides/pair")
def overrides_pair_delete():
    payload = request.get_json(silent=True) or {}
    try:
        store = delete_pair_link(str(payload.get("id") or request.args.get("id") or ""))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if not _job_lock.acquire(blocking=False):
        return jsonify({"ok": True, "overrides": store, "warning": "Saved; remesh skipped (job running)."})
    try:
        begin_job("overrides", "Deleting pair link…", total=2)
        result = _rerun_merge_unlocked()
        end_job("Pair link deleted.")
        return jsonify({"ok": True, "overrides": load_overrides(), "result": result, "progress": get_progress()})
    except Exception as exc:
        end_job("Pair delete failed.", error=str(exc))
        return jsonify({"error": str(exc), "progress": get_progress()}), 500
    finally:
        _job_lock.release()


@app.post("/api/overrides/pair")
def overrides_pair():
    payload = request.get_json(silent=True) or {}
    try:
        store = add_pair_link(
            student=str(payload.get("student") or ""),
            ic_key=str(payload.get("icKey") or ""),
            calendar_uid=str(payload.get("calendarUid") or ""),
            save_alias=bool(payload.get("saveAlias")),
            ic_title=str(payload.get("icTitle") or ""),
            calendar_title=str(payload.get("calendarTitle") or ""),
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if not _job_lock.acquire(blocking=False):
        return jsonify({"ok": True, "overrides": store, "warning": "Saved; remesh skipped (job running)."})
    try:
        begin_job("overrides", "Saving pair link…", total=2)
        result = _rerun_merge_unlocked()
        end_job("Pair link applied.")
        return jsonify({"ok": True, "overrides": load_overrides(), "result": result, "progress": get_progress()})
    except Exception as exc:
        end_job("Pair link failed.", error=str(exc))
        return jsonify({"error": str(exc), "progress": get_progress()}), 500
    finally:
        _job_lock.release()


@app.post("/api/overrides/classifiers")
def overrides_classifiers():
    payload = request.get_json(silent=True) or {}
    titles = payload.get("informationalTitles")
    if not isinstance(titles, list):
        return jsonify({"error": "Provide informationalTitles: []."}), 400
    store = set_informational_titles([str(item) for item in titles])
    if not _job_lock.acquire(blocking=False):
        return jsonify({"ok": True, "overrides": store, "warning": "Saved; remesh skipped (job running)."})
    try:
        begin_job("overrides", "Updating informational classifiers…", total=2)
        result = _rerun_merge_unlocked()
        end_job("Classifiers applied.")
        return jsonify({"ok": True, "overrides": load_overrides(), "result": result, "progress": get_progress()})
    except Exception as exc:
        end_job("Classifier update failed.", error=str(exc))
        return jsonify({"error": str(exc), "progress": get_progress()}), 500
    finally:
        _job_lock.release()


@app.post("/api/overrides/batch")
def overrides_batch():
    """Apply bulk row edits and/or one IC↔calendar merge, then remesh once."""
    payload = request.get_json(silent=True) or {}
    rows = payload.get("rows") if isinstance(payload.get("rows"), list) else []
    merge = payload.get("merge") if isinstance(payload.get("merge"), dict) else None
    if not rows and not merge:
        return jsonify({"error": "Provide rows and/or merge."}), 400

    try:
        for entry in rows:
            if not isinstance(entry, dict):
                continue
            key = normalize_text(entry.get("key"))
            if not key:
                continue
            kind = entry.get("kind")
            teacher = entry.get("teacher") if "teacher" in entry else None
            subject = entry.get("subject") if "subject" in entry else None
            if subject is not None and (teacher is None or not normalize_text(teacher)):
                teacher = resolve_teacher_for_subject(str(subject), None) or teacher
            if teacher is not None and (subject is None or not normalize_text(subject)):
                subject = resolve_subject_for_teacher(str(teacher), None) or subject
            upsert_row_override(
                key=key,
                kind=None if kind is None else str(kind),
                teacher=None if teacher is None else str(teacher),
                subject=None if subject is None else str(subject),
            )
            if entry.get("title") and (teacher or subject):
                add_course_assignment(
                    title=str(entry.get("title") or ""),
                    calendar_uid=str(entry.get("calendarUid") or ""),
                    subject=str(subject or ""),
                    teacher=str(teacher or ""),
                )
        if merge:
            add_pair_link(
                student=str(merge.get("student") or ""),
                ic_key=str(merge.get("icKey") or ""),
                calendar_uid=str(merge.get("calendarUid") or ""),
                save_alias=bool(merge.get("saveAlias", True)),
                ic_title=str(merge.get("icTitle") or ""),
                calendar_title=str(merge.get("calendarTitle") or ""),
            )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if not _job_lock.acquire(blocking=False):
        return jsonify({"ok": True, "overrides": load_overrides(), "warning": "Saved; remesh skipped (job running)."})
    try:
        begin_job("overrides", "Applying bulk edits…", total=2)
        result = _rerun_merge_unlocked()
        end_job("Bulk edits applied.")
        return jsonify({"ok": True, "overrides": load_overrides(), "result": result, "progress": get_progress()})
    except Exception as exc:
        end_job("Bulk edit failed.", error=str(exc))
        return jsonify({"error": str(exc), "progress": get_progress()}), 500
    finally:
        _job_lock.release()


@app.get("/api/config/ui")
def get_ui_config():
    return jsonify({"ok": True, "ui": get_ui_prefs()})


@app.get("/api/config/scheduler")
def get_scheduler_config():
    schedule = _schedule_view()
    return jsonify({"ok": True, "scheduler": schedule["scheduler"], "status": schedule["status"]})


@app.post("/api/config/scheduler")
def set_scheduler_config():
    from scheduler import save_scheduler_config

    payload = request.get_json(silent=True) or {}
    scheduler_payload = payload.get("scheduler") if isinstance(payload.get("scheduler"), dict) else payload
    try:
        saved = save_scheduler_config(scheduler_payload if isinstance(scheduler_payload, dict) else {})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    schedule = _schedule_view()
    return jsonify({"ok": True, "scheduler": saved, "status": schedule["status"]})


@app.post("/api/config/ui")
def set_ui_config():
    payload = request.get_json(silent=True) or {}
    ui_payload = payload.get("ui") if isinstance(payload.get("ui"), dict) else payload
    try:
        ui = save_ui_prefs(ui_payload if isinstance(ui_payload, dict) else {})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "ui": ui})


@app.post("/api/config/webcal")
def set_webcal():
    payload = request.get_json(silent=True) or {}
    if "webcal_url" not in payload and "webcal_url" not in request.args:
        return jsonify({"error": "Provide webcal_url for a specific student."}), 400
    raw_webcal = str(payload.get("webcal_url") or request.args.get("webcal_url") or "").strip()
    try:
        webcal_url = validate_webcal_url(raw_webcal)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    student_name = str(payload.get("student") or request.args.get("student") or "").strip()
    if not student_name:
        return jsonify({"error": "Provide student name. Webcal links are saved per child after IC scrape."}), 400

    config = load_config()
    students = list(config.get("students") or [])
    updated = False
    for item in students:
        if isinstance(item, dict) and names_match(item.get("name", ""), student_name):
            item["name"] = item.get("name") or student_name
            item["schoology_webcal_url"] = webcal_url
            updated = True
            break
    if not updated:
        students.append({"name": student_name, "personID": "", "schoology_webcal_url": webcal_url})
    config = save_config({"students": students})
    return jsonify(
        {
            "ok": True,
            "student": student_name,
            "webcalUrl": webcal_url,
            "hasWebcal": bool(webcal_url),
            "hasWebcalUrl": has_any_webcal(config),
            "missingWebcal": [
                item.get("name")
                for item in config.get("students", [])
                if isinstance(item, dict) and not str(item.get("schoology_webcal_url") or "").strip()
            ],
        }
    )


@app.post("/api/refresh")
def refresh():
    global _last_error
    if not _job_lock.acquire(blocking=False):
        return jsonify({"error": "Another job is already running.", "progress": get_progress()}), 409
    try:
        begin_job("refresh", "Refreshing Schoology calendars and merging…", total=3)
        set_progress("Fetching calendars / merging assignments…", phase="merge", step=2, total=3)
        result = run_pipeline(webcal_url=_request_webcal_url())
        end_job(
            f"Refresh complete: {result.get('assignmentCount', 0)} assignments "
            f"({result.get('newCount', 0)} new, {result.get('updatedCount', 0)} updated)."
        )
        _last_error = None
        return jsonify({"ok": True, "result": result, "progress": get_progress()})
    except Exception as exc:
        _last_error = str(exc)
        end_job("Refresh failed.", error=str(exc))
        return jsonify({"error": str(exc), "progress": get_progress()}), 500
    finally:
        _job_lock.release()


@app.post("/api/capture")
def capture():
    global _last_error
    if not _job_lock.acquire(blocking=False):
        return jsonify({"error": "Another job is already running.", "progress": get_progress()}), 409
    try:
        from ic_capture import capture_infinite_campus

        headless = str(request.args.get("headless", "0")).lower() in {"1", "true", "yes"}
        capture_result = capture_infinite_campus(headless=headless, complete_job=False)
        set_progress("Capture finished. Merging with Schoology calendars…", phase="merge", step=5, total=6, running=True)
        merge_result = run_pipeline(webcal_url=_request_webcal_url())
        end_job(
            f"All done via {capture_result.get('captureMethod', 'capture')}: "
            f"{capture_result.get('studentCount', 0)} student(s), "
            f"{merge_result.get('assignmentCount', 0)} assignments."
        )
        _last_error = None
        return jsonify(
            {
                "ok": True,
                "capture": capture_result,
                "result": merge_result,
                "progress": get_progress(),
            }
        )
    except Exception as exc:
        _last_error = str(exc)
        end_job("Capture failed.", error=str(exc))
        return jsonify({"error": str(exc), "progress": get_progress()}), 500
    finally:
        _job_lock.release()


@app.get("/api/health")
def api_health():
    from secrets_store import get_openbao_client
    from storage import get_store
    from trackerlib import is_hosted_mode

    store = get_store()
    return jsonify(
        {
            "ok": True,
            "mode": "hosted" if is_hosted_mode() else "local",
            "dbPath": str(store.db_path),
            "openbaoConfigured": get_openbao_client().is_configured(),
        }
    )


@app.get("/api/runs")
def api_runs():
    from storage import get_store

    limit = int(request.args.get("limit", 25))
    return jsonify({"runs": get_store().list_runs(limit=limit)})


@app.get("/api/scheduler/status")
def api_scheduler_status():
    from scheduler import check_active_day, load_scheduler_config
    from storage import get_store
    from zoneinfo import ZoneInfo

    sched_cfg = load_scheduler_config()
    tz = ZoneInfo(str(sched_cfg.get("timezone") or "America/Denver"))
    today = dt.datetime.now(tz).date()
    active, reason = check_active_day(today, sched_cfg)
    return jsonify(
        {
            "config": sched_cfg,
            "todayActive": active,
            "todayReason": reason,
            "state": get_store().get_scheduler_state(),
        }
    )


@app.get("/api/ai/status")
def api_ai_status():
    import ai_insights
    from storage import get_store

    cfg = ai_insights.get_ai_config()
    cached = get_store().get_latest_ai_insights()
    return jsonify(
        {
            "configured": ai_insights.is_configured(),
            "model": cfg.get("model", ""),
            "cachedStudents": list(cached.keys()),
        }
    )


@app.get("/api/ai/insights")
def api_ai_insights():
    import ai_insights
    from storage import get_store

    return jsonify(
        {
            "configured": ai_insights.is_configured(),
            "insights": get_store().get_latest_ai_insights(),
        }
    )


@app.post("/api/ai/generate")
def api_ai_generate():
    import ai_insights

    if not ai_insights.is_configured():
        return jsonify({"error": "LiteLLM is not configured (set LITELLM_BASE_URL and LITELLM_MODEL)."}), 400
    try:
        results = ai_insights.generate_insights_for_snapshot()
        return jsonify({"ok": True, "results": results})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.post("/api/ai/ask")
def api_ai_ask():
    import ai_insights

    payload = request.get_json(silent=True) or {}
    question = str(payload.get("question") or "").strip()
    student = str(payload.get("student") or "").strip() or None
    if not question:
        return jsonify({"error": "Provide a question."}), 400
    try:
        result = ai_insights.answer_question(question, student=student)
        return jsonify({"ok": True, **result})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


def main() -> None:
    import os
    from trackerlib import is_hosted_mode

    ensure_dirs()
    config = load_config()
    hosted = is_hosted_mode(config)
    default_host = "0.0.0.0" if hosted else "127.0.0.1"
    host = str(os.environ.get("TRACKER_HOST") or config.get("http_host") or default_host)
    port = int(os.environ.get("TRACKER_PORT") or config.get("http_port", 5055))
    if host not in {"127.0.0.1", "localhost", "::1"} and not hosted:
        print(
            f"WARNING: http_host={host!r} is not loopback. "
            "The unauthenticated local API (capture, config, calendars) will be reachable on your network."
        )
    print(f"Opening grade tracker ({'hosted' if hosted else 'local'} mode) at http://{host}:{port}")
    print("Capture will auto-scrape every student available in Infinite Campus.")
    app.run(host=host, port=port, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    main()
