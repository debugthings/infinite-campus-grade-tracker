from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import re
import time
from typing import Any
from zoneinfo import ZoneInfo

from storage import get_store
from trackerlib import load_config, run_pipeline, save_config


DEFAULT_SCHEDULER_CONFIG: dict[str, Any] = {
    "enabled": True,
    "times_of_day": ["07:30", "16:30"],
    "jitter_minutes": 20,
    "active_weekdays": [0, 1, 2, 3, 4],  # 0=Mon .. 6=Sun
    "school_year_start": "",  # YYYY-MM-DD (optional)
    "school_year_end": "",    # YYYY-MM-DD (optional)
    "holidays": [],           # ["YYYY-MM-DD"] or [{"start": "YYYY-MM-DD", "end": "YYYY-MM-DD", "name": "..."}]
    "headless": True,
}


def load_scheduler_config(config: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = config if isinstance(config, dict) else load_config()
    raw = cfg.get("scheduler") if isinstance(cfg.get("scheduler"), dict) else {}
    merged = dict(DEFAULT_SCHEDULER_CONFIG)
    merged.update(raw)
    merged["timezone"] = str(raw.get("timezone") or cfg.get("timezone") or "America/Denver")
    return merged


def _parse_date(value: Any) -> dt.date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError:
        return None


_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _optional_date(value: Any, label: str) -> dt.date | None:
    text = str(value or "").strip()
    if not text:
        return None
    parsed = _parse_date(text)
    if parsed is None or text[:10] != parsed.isoformat():
        raise ValueError(f"{label} must be a YYYY-MM-DD date.")
    return parsed


def _normalize_holiday(entry: Any) -> str | dict[str, str]:
    if isinstance(entry, str):
        day = _optional_date(entry, "Holiday")
        if day is None:
            raise ValueError("Each holiday needs a start date.")
        return day.isoformat()
    if not isinstance(entry, dict):
        raise ValueError("Each holiday needs a start date.")
    start = _optional_date(entry.get("start") or entry.get("date"), "Holiday start")
    if start is None:
        raise ValueError("Each holiday needs a start date.")
    end = _optional_date(entry.get("end") or entry.get("start") or entry.get("date"), "Holiday end") or start
    if end < start:
        raise ValueError("A holiday end date must be on or after its start.")
    name = str(entry.get("name") or "").strip()
    if len(name) > 80:
        raise ValueError("Holiday names must be 80 characters or fewer.")
    if start == end and not name:
        return start.isoformat()
    item = {"start": start.isoformat(), "end": end.isoformat()}
    if name:
        item["name"] = name
    return item


def normalize_scheduler_config(raw: Any, *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate a Settings payload and return the scheduler object to store."""
    source = raw if isinstance(raw, dict) else {}
    current = existing if isinstance(existing, dict) else {}

    enabled = bool(source.get("enabled", current.get("enabled", True)))

    times_in = source.get("times_of_day", current.get("times_of_day") or [])
    if isinstance(times_in, str):
        times_in = [part.strip() for part in times_in.split(",")]
    if not isinstance(times_in, list):
        raise ValueError("Times must be a list of HH:MM values.")
    times: list[str] = []
    for item in times_in:
        text = str(item or "").strip()
        if not text:
            continue
        if not _TIME_RE.match(text):
            raise ValueError(f"Time must look like 07:30, not {text}.")
        if text not in times:
            times.append(text)
    times.sort()
    if enabled and not times:
        raise ValueError("Add at least one refresh time, or turn automatic refresh off.")
    if len(times) > 8:
        raise ValueError("Use at most 8 refresh times.")

    try:
        jitter = int(source.get("jitter_minutes", current.get("jitter_minutes", 20)))
    except (TypeError, ValueError) as exc:
        raise ValueError("Jitter must be a whole number of minutes.") from exc
    if jitter < 0 or jitter > 180:
        raise ValueError("Jitter must be between 0 and 180 minutes.")

    weekdays_in = source.get("active_weekdays", current.get("active_weekdays") or [])
    if not isinstance(weekdays_in, list):
        raise ValueError("Choose the weekdays to refresh.")
    weekdays: list[int] = []
    for item in weekdays_in:
        try:
            day = int(item)
        except (TypeError, ValueError) as exc:
            raise ValueError("Weekdays must be Monday through Sunday.") from exc
        if day < 0 or day > 6:
            raise ValueError("Weekdays must be Monday through Sunday.")
        if day not in weekdays:
            weekdays.append(day)
    weekdays.sort()
    if enabled and not weekdays:
        raise ValueError("Pick at least one weekday, or turn automatic refresh off.")

    start = _optional_date(source.get("school_year_start", current.get("school_year_start") or ""), "School year start")
    end = _optional_date(source.get("school_year_end", current.get("school_year_end") or ""), "School year end")
    if start and end and start > end:
        raise ValueError("School year start must be on or before the end.")

    holidays_in = source.get("holidays", current.get("holidays") or [])
    if not isinstance(holidays_in, list):
        raise ValueError("Holidays must be a list.")
    if len(holidays_in) > 60:
        raise ValueError("Use at most 60 holidays.")
    holidays = [_normalize_holiday(entry) for entry in holidays_in]

    result: dict[str, Any] = {
        "enabled": enabled,
        "times_of_day": times,
        "jitter_minutes": jitter,
        "active_weekdays": weekdays,
        "school_year_start": start.isoformat() if start else "",
        "school_year_end": end.isoformat() if end else "",
        "holidays": holidays,
        "headless": bool(current.get("headless", source.get("headless", True))),
    }
    timezone = str(current.get("timezone") or source.get("timezone") or "").strip()
    if timezone:
        result["timezone"] = timezone
    return result


def scheduler_fingerprint(sched_cfg: dict[str, Any]) -> str:
    """Stable identity of the schedule, ignoring the random jitter offset."""
    payload = {
        "enabled": bool(sched_cfg.get("enabled", True)),
        "times_of_day": list(sched_cfg.get("times_of_day") or []),
        "jitter_minutes": int(sched_cfg.get("jitter_minutes") or 0),
        "active_weekdays": list(sched_cfg.get("active_weekdays") or []),
        "school_year_start": str(sched_cfg.get("school_year_start") or ""),
        "school_year_end": str(sched_cfg.get("school_year_end") or ""),
        "holidays": sched_cfg.get("holidays") or [],
        "timezone": str(sched_cfg.get("timezone") or ""),
        "headless": bool(sched_cfg.get("headless", True)),
    }
    return json.dumps(payload, sort_keys=True, default=str)


def save_scheduler_config(updates: dict[str, Any]) -> dict[str, Any]:
    config = load_config()
    existing = config.get("scheduler") if isinstance(config.get("scheduler"), dict) else {}
    normalized = normalize_scheduler_config(updates, existing=existing)
    save_config({"scheduler": normalized})
    return load_scheduler_config()


def holidays_for_form(sched_cfg: dict[str, Any]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for entry in sched_cfg.get("holidays") or []:
        if isinstance(entry, str):
            rows.append({"name": "", "start": str(entry)[:10], "end": ""})
            continue
        if not isinstance(entry, dict):
            continue
        start = str(entry.get("start") or entry.get("date") or "")[:10]
        end = str(entry.get("end") or "")[:10]
        if end == start:
            end = ""
        rows.append({"name": str(entry.get("name") or ""), "start": start, "end": end})
    return rows


def check_active_day(day: dt.date, sched_cfg: dict[str, Any]) -> tuple[bool, str]:
    """Return (is_active, reason) for a given local date."""
    start = _parse_date(sched_cfg.get("school_year_start"))
    end = _parse_date(sched_cfg.get("school_year_end"))
    if start and day < start:
        return False, f"before school_year_start ({start.isoformat()})"
    if end and day > end:
        return False, f"after school_year_end ({end.isoformat()})"

    weekdays = sched_cfg.get("active_weekdays")
    if isinstance(weekdays, list) and weekdays:
        allowed = {int(w) for w in weekdays}
        if day.weekday() not in allowed:
            return False, f"inactive weekday ({day.strftime('%A')})"

    for entry in sched_cfg.get("holidays") or []:
        if isinstance(entry, str):
            hday = _parse_date(entry)
            if hday and day == hday:
                return False, f"holiday ({entry})"
        elif isinstance(entry, dict):
            hstart = _parse_date(entry.get("start") or entry.get("date"))
            hend = _parse_date(entry.get("end") or entry.get("start") or entry.get("date"))
            if hstart and hend and hstart <= day <= hend:
                name = str(entry.get("name") or f"{hstart.isoformat()}..{hend.isoformat()}")
                return False, f"holiday ({name})"

    return True, "active"


def compute_next_run(
    now: dt.datetime,
    sched_cfg: dict[str, Any],
    *,
    rng: random.Random | None = None,
) -> tuple[dt.datetime | None, str]:
    """Compute the next jittered run datetime in the configured timezone."""
    tz = ZoneInfo(str(sched_cfg.get("timezone") or "America/Denver"))
    local_now = now.astimezone(tz)
    times = [str(t).strip() for t in (sched_cfg.get("times_of_day") or []) if str(t).strip()]
    if not times:
        return None, "no times_of_day configured"

    jitter_max = max(0, int(sched_cfg.get("jitter_minutes") or 0))
    rng = rng or random.Random()

    for day_offset in range(0, 366):
        candidate_day = local_now.date() + dt.timedelta(days=day_offset)
        active, _ = check_active_day(candidate_day, sched_cfg)
        if not active:
            continue

        slots: list[dt.datetime] = []
        for t_str in times:
            parts = t_str.split(":")
            if len(parts) < 2:
                continue
            hour, minute = int(parts[0]), int(parts[1])
            base_dt = dt.datetime(
                candidate_day.year,
                candidate_day.month,
                candidate_day.day,
                hour,
                minute,
                tzinfo=tz,
            )
            jitter = rng.randint(-jitter_max, jitter_max) if jitter_max > 0 else 0
            jittered = base_dt + dt.timedelta(minutes=jitter)
            if jittered > local_now:
                slots.append(jittered)

        if slots:
            slots.sort()
            return slots[0], "scheduled"

    return None, "no active school days found within 365 days"


def run_scheduled_cycle(*, trigger: str = "scheduler", force: bool = False) -> dict[str, Any]:
    """Run capture + merge and record the run in SQLite."""
    config = load_config()
    sched_cfg = load_scheduler_config(config)
    tz = ZoneInfo(str(sched_cfg.get("timezone") or "America/Denver"))
    now = dt.datetime.now(tz)
    store = get_store()

    if not force:
        active, reason = check_active_day(now.date(), sched_cfg)
        if not active:
            store.set_scheduler_state("last_skip_reason", reason)
            store.set_scheduler_state("last_check_at", now.isoformat())
            return {"skipped": True, "reason": reason}

    run_id = store.start_run(trigger=trigger, metadata={"force": force})
    try:
        from ic_capture import capture_infinite_campus

        headless = bool(sched_cfg.get("headless", True))
        capture_result = capture_infinite_campus(headless=headless, complete_job=False)
        merge_result = run_pipeline(run_id=run_id)
        store.finish_run(
            run_id,
            status="ok",
            capture_method=str(capture_result.get("captureMethod") or ""),
            student_count=int(capture_result.get("studentCount") or 0),
            assignment_count=int(merge_result.get("assignmentCount") or 0),
            new_count=int(merge_result.get("newCount") or 0),
            updated_count=int(merge_result.get("updatedCount") or 0),
        )
        store.set_scheduler_state("last_run_at", now.isoformat())
        store.set_scheduler_state("last_status", "ok")
        store.set_scheduler_state("last_error", "")
        return {"ok": True, "runId": run_id, "capture": capture_result, "merge": merge_result}
    except Exception as exc:
        store.finish_run(run_id, status="error", error=str(exc))
        store.set_scheduler_state("last_run_at", now.isoformat())
        store.set_scheduler_state("last_status", "error")
        store.set_scheduler_state("last_error", str(exc))
        raise


def run_daemon() -> None:
    store = get_store()
    print("[scheduler] Starting auto-refresh daemon…", flush=True)
    planned_at: dt.datetime | None = None
    planned_fingerprint = ""
    while True:
        config = load_config()
        sched_cfg = load_scheduler_config(config)
        tz = ZoneInfo(str(sched_cfg.get("timezone") or "America/Denver"))
        now = dt.datetime.now(tz)
        fingerprint = scheduler_fingerprint(sched_cfg)

        if not sched_cfg.get("enabled", True):
            if planned_fingerprint != fingerprint or planned_at is not None:
                store.set_scheduler_state("next_run_at", "")
                store.set_scheduler_state("last_skip_reason", "scheduler disabled")
                print("[scheduler] Automatic refresh is off.", flush=True)
            planned_at = None
            planned_fingerprint = fingerprint
            time.sleep(20)
            continue

        if planned_at is None or fingerprint != planned_fingerprint:
            next_dt, reason = compute_next_run(now, sched_cfg)
            planned_fingerprint = fingerprint
            planned_at = next_dt
            if next_dt is None:
                store.set_scheduler_state("next_run_at", "")
                store.set_scheduler_state("last_skip_reason", reason)
                print(f"[scheduler] {reason}; re-checking in 5 minutes.", flush=True)
                time.sleep(300)
                continue
            store.set_scheduler_state("next_run_at", next_dt.isoformat())
            store.set_scheduler_state("last_skip_reason", "")
            minutes = max(0, int((next_dt - now).total_seconds() // 60))
            print(f"[scheduler] Next run at {next_dt.isoformat()} (in {minutes}m)", flush=True)

        remaining = (planned_at - dt.datetime.now(tz)).total_seconds() if planned_at else 0
        if remaining > 20:
            time.sleep(20)
            continue
        if remaining > 0:
            time.sleep(remaining)

        try:
            result = run_scheduled_cycle(trigger="scheduler")
            print(f"[scheduler] Cycle finished: {result.get('ok', False)}", flush=True)
        except Exception as exc:
            print(f"[scheduler] Cycle failed: {exc}", flush=True)
        planned_at = None
        planned_fingerprint = ""


def main() -> None:
    parser = argparse.ArgumentParser(description="Grade Tracker auto-refresh scheduler")
    parser.add_argument("--once", action="store_true", help="Run a single check/cycle and exit")
    parser.add_argument("--force", action="store_true", help="Bypass school-year/holiday checks (with --once)")
    args = parser.parse_args()

    if args.once:
        result = run_scheduled_cycle(trigger="scheduler-once", force=args.force)
        print(result, flush=True)
    else:
        run_daemon()


if __name__ == "__main__":
    main()
