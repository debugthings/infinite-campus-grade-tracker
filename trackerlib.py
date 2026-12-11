from __future__ import annotations

import datetime as dt
import html
import ipaddress
import json
import os
import re
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("TRACKER_DATA_DIR") or (ROOT / "data"))
RAW_IC_DIR = DATA_DIR / "raw" / "infinite-campus"
RAW_SCHOOLOGY_DIR = DATA_DIR / "raw" / "schoology"
NORMALIZED_DIR = DATA_DIR / "normalized"
NOTES_DIR = DATA_DIR / "notes"
META_DIR = DATA_DIR / "meta"
OUTPUT_DIR = Path(os.environ.get("TRACKER_OUTPUT_DIR") or (ROOT / "output"))
DEFAULT_CONFIG_PATH = Path(os.environ.get("TRACKER_CONFIG_PATH") or (ROOT / "config.json"))
EXAMPLE_CONFIG_PATH = ROOT / "config.example.json"
SIGHTINGS_PATH = META_DIR / "assignment-sightings.json"
CHANGE_MARKS_PATH = META_DIR / "change-marks.json"
OVERRIDES_PATH = META_DIR / "item-overrides.json"
# New/updated badges stay filterable for a full day, including after a later scrape.
CHANGE_VISIBLE_HOURS = 24
# A snapshot that flags most of the catalog as new is the first filled merge, not a day's work.
BOOTSTRAP_BULK_NEW_FRACTION = 0.5
DEFAULT_INFORMATIONAL_TITLES = ["Class Agenda"]


def is_hosted_mode(config: dict[str, Any] | None = None) -> bool:
    env_mode = os.environ.get("TRACKER_MODE", "").strip().lower()
    if env_mode in {"hosted", "server", "lxc"}:
        return True
    if env_mode in {"local", "desktop"}:
        return False
    cfg = config if isinstance(config, dict) else load_config()
    return str(cfg.get("mode", "local")).strip().lower() in {"hosted", "server", "lxc"}


def timestamp_slug(now: dt.datetime | None = None) -> str:
    now = now or dt.datetime.now().astimezone()
    return now.strftime("%Y%m%d-%H%M%S")


def ensure_dirs() -> None:
    for path in [RAW_IC_DIR, RAW_SCHOOLOGY_DIR, NORMALIZED_DIR, NOTES_DIR, META_DIR, OUTPUT_DIR]:
        path.mkdir(parents=True, exist_ok=True)


DEFAULT_UI_PREFS: dict[str, Any] = {
    "hidePatterns": False,
    "showInformationalByDefault": False,
}


def normalize_ui_prefs(raw: Any) -> dict[str, Any]:
    source = raw if isinstance(raw, dict) else {}
    return {
        "hidePatterns": bool(source.get("hidePatterns", DEFAULT_UI_PREFS["hidePatterns"])),
        "showInformationalByDefault": bool(
            source.get("showInformationalByDefault", DEFAULT_UI_PREFS["showInformationalByDefault"])
        ),
    }


def load_config() -> dict[str, Any]:
    base = {
        "student_name": "Student Name",
        "students": [],
        "infinite_campus_url": "https://YOUR-DISTRICT.infinitecampus.org/campus/portal/parents/INDEX.jsp",
        "schoology_webcal_url": "",
        "timezone": "America/Denver",
        "lookahead_days": 21,
        "http_host": "127.0.0.1",
        "http_port": 5055,
        "playwright_headless": False,
        "login_timeout_seconds": 300,
        "ui": dict(DEFAULT_UI_PREFS),
    }
    source = EXAMPLE_CONFIG_PATH
    if DEFAULT_CONFIG_PATH.exists():
        source = DEFAULT_CONFIG_PATH
    if source.exists():
        with source.open("r", encoding="utf-8") as handle:
            loaded = json.load(handle)
        base.update(loaded)
    base["ui"] = normalize_ui_prefs(base.get("ui"))
    return base


def save_config(updates: dict[str, Any]) -> dict[str, Any]:
    config = load_config()
    config.update(updates)
    if "ui" in updates:
        config["ui"] = normalize_ui_prefs(updates.get("ui"))
    ensure_dirs()
    DEFAULT_CONFIG_PATH.write_text(json.dumps(config, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    return config


def get_ui_prefs(config: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = config if isinstance(config, dict) else load_config()
    return normalize_ui_prefs(cfg.get("ui"))


def save_ui_prefs(updates: dict[str, Any]) -> dict[str, Any]:
    current = get_ui_prefs()
    current.update({key: bool(value) for key, value in (updates or {}).items() if key in DEFAULT_UI_PREFS})
    save_config({"ui": current})
    return current


def student_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", normalize_text(name).lower()).strip("-")
    return slug or "student"


def iter_capture_students(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize legacy single-student captures and multi-student captures."""
    students = data.get("students")
    if isinstance(students, list) and students:
        result = []
        for item in students:
            if not isinstance(item, dict):
                continue
            result.append(
                {
                    "student": normalize_text(item.get("student") or item.get("name") or data.get("student")),
                    "personID": normalize_text(item.get("personID")),
                    "courses": item.get("courses", []),
                }
            )
        return result
    return [
        {
            "student": normalize_text(data.get("student")),
            "personID": normalize_text(data.get("personID")),
            "courses": data.get("courses", []),
        }
    ]


def webcal_to_https(url: str) -> str:
    if url.startswith("webcal://"):
        return "https://" + url[len("webcal://") :]
    return url


def validate_webcal_url(url: str) -> str:
    """Normalize a Schoology calendar URL, or return '' to clear. Raises ValueError if invalid."""
    text = normalize_text(url)
    if not text:
        return ""
    resolved = webcal_to_https(text).strip()
    parsed = urlparse(resolved)
    if parsed.scheme != "https":
        raise ValueError("Calendar URL must use https:// or webcal://")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("Calendar URL is missing a hostname")
    if "schoology" not in host:
        raise ValueError("Calendar URL must be a Schoology feed (hostname containing 'schoology')")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved):
        raise ValueError("Calendar URL cannot target a private or local address")
    return resolved


def schoology_latest_path(student_name: str = "") -> Path:
    slug = student_slug(student_name) if normalize_text(student_name) else "shared"
    return RAW_SCHOOLOGY_DIR / f"schoology-{slug}-latest.ics"


def fetch_schoology_ics(url: str, student_name: str = "") -> tuple[Path, Path]:
    resolved_url = validate_webcal_url(url)
    if not resolved_url:
        raise ValueError("Calendar URL is required")
    request = urllib.request.Request(
        resolved_url,
        headers={"User-Agent": "InfiniteCampusGradeTracker/1.0"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        content = response.read().decode("utf-8", errors="replace")

    ensure_dirs()
    stamp = timestamp_slug()
    dated_path = RAW_SCHOOLOGY_DIR / f"schoology-{stamp}.ics"
    latest_path = schoology_latest_path(student_name)
    dated_path.write_text(content, encoding="utf-8")
    latest_path.write_text(content, encoding="utf-8")
    return dated_path, latest_path


def unfold_ics_lines(content: str) -> list[str]:
    unfolded: list[str] = []
    for line in content.splitlines():
        if line.startswith((" ", "\t")) and unfolded:
            unfolded[-1] += line[1:]
        else:
            unfolded.append(line)
    return unfolded


def parse_ics_datetime(value: str) -> str | None:
    value = value.strip()
    if not value:
        return None
    if re.fullmatch(r"\d{8}", value):
        return dt.datetime.strptime(value, "%Y%m%d").date().isoformat()
    cleaned = value.rstrip("Z")
    for pattern in ("%Y%m%dT%H%M%S", "%Y%m%dT%H%M"):
        try:
            parsed = dt.datetime.strptime(cleaned, pattern)
            return parsed.isoformat()
        except ValueError:
            continue
    return None


def parse_ics_events(content: str) -> list[dict[str, Any]]:
    lines = unfold_ics_lines(content)
    events: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for line in lines:
        if line == "BEGIN:VEVENT":
            current = {}
            continue
        if line == "END:VEVENT":
            if current:
                events.append(current)
            current = None
            continue
        if current is None or ":" not in line:
            continue

        raw_key, raw_value = line.split(":", 1)
        key = raw_key.split(";", 1)[0].upper()
        value = raw_value.strip()
        if key in {"DTSTART", "DTEND", "DUE", "CREATED", "LAST-MODIFIED", "DTSTAMP"}:
            current[key] = parse_ics_datetime(value)
        else:
            current[key] = value
    return events


def load_latest_infinite_campus_capture() -> dict[str, Any] | None:
    files = sorted(RAW_IC_DIR.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    for path in files:
        if path.name in {"capture-template.json", "ic-demo-sample.json"}:
            continue
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    return None


def normalize_text(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).replace("\xa0", " ").strip().split())


def names_match(left: str, right: str) -> bool:
    """True when full names match, or first+last match ignoring middle initials/punctuation."""
    a = normalize_text(left).lower().replace(".", " ")
    b = normalize_text(right).lower().replace(".", " ")
    a = " ".join(a.split())
    b = " ".join(b.split())
    if not a or not b:
        return False
    if a == b:
        return True
    a_parts = a.split()
    b_parts = b.split()
    if len(a_parts) >= 2 and len(b_parts) >= 2:
        return a_parts[0] == b_parts[0] and a_parts[-1] == b_parts[-1]
    return False


def unescape_ics_text(value: str) -> str:
    if not value:
        return ""
    text = str(value)
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            nxt = text[index + 1]
            if nxt in "nN":
                out.append("\n")
                index += 2
                continue
            if nxt == "t":
                out.append("\t")
                index += 2
                continue
            if nxt in ",;\\":
                out.append(nxt)
                index += 2
                continue
        out.append(char)
        index += 1
    return "".join(out)


def normalize_multiline_text(value: Any) -> str:
    """Preserve line breaks while collapsing excess whitespace and blank lines."""
    if value is None:
        return ""
    text = unescape_ics_text(str(value)).replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).rstrip() for line in text.split("\n")]
    cleaned: list[str] = []
    blank_run = 0
    for line in lines:
        if not line.strip():
            blank_run += 1
            if blank_run <= 1:
                cleaned.append("")
            continue
        blank_run = 0
        cleaned.append(line.strip())
    return "\n".join(cleaned).strip()


def _bullet_body(line: str) -> str | None:
    """Return bullet text if the line is a list item, else None."""
    match = re.match(r"^\s*([-•*]|\u2022)\s+(.*)$", line)
    if match:
        return match.group(2).strip()
    # Schoology agendas often use "-Copy down..." without a space after the dash.
    if line.startswith("-") and len(line) > 1 and not line.startswith("--"):
        return line[1:].strip()
    return None


def _looks_like_section_header(line: str) -> bool:
    cleaned = line.strip()
    if not cleaned:
        return False
    if cleaned.endswith(":") and len(cleaned) <= 80:
        return True
    if re.match(r"^\d{1,2}/\d{1,2}:", cleaned):
        return True
    if cleaned.lower() in {
        "date",
        "warmup",
        "warm up/beginning of class",
        "learning goal (daily or weekly)",
        "class work (cw)",
        "to do (hw)",
    }:
        return True
    return False


def format_rich_text_html(value: Any) -> str:
    """Render plain ICS/Schoology text (not Markdown) with breaks and simple lists."""
    text = normalize_multiline_text(value)
    if not text:
        return ""

    lines = text.split("\n")
    blocks: list[str] = []
    paragraph: list[str] = []
    bullets: list[str] = []
    mode: str | None = None

    def flush_paragraph() -> None:
        nonlocal paragraph, mode
        if paragraph:
            body = "<br>\n".join(html.escape(part) for part in paragraph)
            blocks.append(f"<p>{body}</p>")
            paragraph = []
        if mode == "paragraph":
            mode = None

    def flush_bullets() -> None:
        nonlocal bullets, mode
        if bullets:
            items = "".join(f"<li>{html.escape(item)}</li>" for item in bullets)
            blocks.append(f"<ul>{items}</ul>")
            bullets = []
        if mode == "bullets":
            mode = None

    for line in lines:
        if not line.strip():
            flush_bullets()
            flush_paragraph()
            continue

        bullet_body = _bullet_body(line)
        if bullet_body is not None:
            flush_paragraph()
            bullets.append(bullet_body)
            mode = "bullets"
            continue

        if line.startswith(("→", "->", "⇒")):
            flush_paragraph()
            bullets.append(re.sub(r"^(→|->|⇒)\s*", "", line).strip())
            mode = "bullets"
            continue

        if mode == "bullets" and bullets and not _looks_like_section_header(line):
            bullets[-1] = f"{bullets[-1]} {line}".strip()
            continue
        if mode == "paragraph" and paragraph and not _looks_like_section_header(line):
            paragraph[-1] = f"{paragraph[-1]} {line}".strip()
            continue

        flush_bullets()
        if _looks_like_section_header(line):
            flush_paragraph()
            paragraph = [line]
            mode = "paragraph"
            flush_paragraph()
            continue

        paragraph.append(line)
        mode = "paragraph"

    flush_bullets()
    flush_paragraph()
    return f'<div class="rich-text">{"".join(blocks)}</div>'


def keyify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", normalize_text(value).lower()).strip()


def parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "missing"}


def date_only(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        return None


def parse_timestamp(value: Any) -> dt.datetime | None:
    text = normalize_text(value)
    if not text:
        return None
    try:
        if text.endswith("Z"):
            return dt.datetime.fromisoformat(text[:-1] + "+00:00")
        parsed = dt.datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=dt.timezone.utc)
        return parsed
    except ValueError:
        day = date_only(text)
        if not day:
            return None
        return dt.datetime.fromisoformat(day).replace(tzinfo=dt.timezone.utc)


def earliest_timestamp(*values: Any) -> str:
    parsed = [item for item in (parse_timestamp(value) for value in values) if item is not None]
    if not parsed:
        return ""
    return min(parsed).isoformat()


def lead_days_between(appeared_at: Any, due_date: Any) -> int | None:
    appeared = parse_timestamp(appeared_at)
    due = date_only(due_date)
    if not appeared or not due:
        return None
    try:
        due_day = dt.date.fromisoformat(due)
    except ValueError:
        return None
    return (due_day - appeared.date()).days


def calendar_lead_days(created_at: Any, due_date: Any) -> int | None:
    """Lead time for Schoology/webcal rows.

    Only authentic ICS CREATED (or equivalent) may drive notice/lead math.
    Import/scrape time is intentionally excluded — Schoology feeds in this district
    omit CREATED and stamp every event with the same export DTSTAMP.
    """
    if not normalize_text(created_at):
        return None
    return lead_days_between(created_at, due_date)


def percentile(sorted_values: list[float], pct: float) -> float | None:
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    rank = (len(sorted_values) - 1) * pct
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    weight = rank - low
    return float(sorted_values[low] * (1 - weight) + sorted_values[high] * weight)


def summarize_lead_days(values: list[int]) -> dict[str, Any]:
    buckets = {"0-1": 0, "2-7": 0, "8-14": 0, "15-30": 0, "31+": 0, "afterDue": 0}
    for value in values:
        if value < 0:
            buckets["afterDue"] += 1
        elif value <= 1:
            buckets["0-1"] += 1
        elif value <= 7:
            buckets["2-7"] += 1
        elif value <= 14:
            buckets["8-14"] += 1
        elif value <= 30:
            buckets["15-30"] += 1
        else:
            buckets["31+"] += 1

    # Mean/median describe advance notice only (appeared on/before due date).
    # Negatives usually mean we first scraped the item after it was already due.
    advance = [value for value in values if value >= 0]
    if not advance:
        return {
            "count": 0,
            "observedCount": len(values),
            "meanDays": None,
            "medianDays": None,
            "p25Days": None,
            "p75Days": None,
            "minDays": None,
            "maxDays": None,
            "buckets": buckets,
        }
    ordered = sorted(float(value) for value in advance)
    return {
        "count": len(advance),
        "observedCount": len(values),
        "meanDays": round(sum(ordered) / len(ordered), 1),
        "medianDays": round(percentile(ordered, 0.5) or 0, 1),
        "p25Days": round(percentile(ordered, 0.25) or 0, 1),
        "p75Days": round(percentile(ordered, 0.75) or 0, 1),
        "minDays": int(min(advance)),
        "maxDays": int(max(advance)),
        "buckets": buckets,
    }


def load_sightings() -> dict[str, Any]:
    ensure_dirs()
    if not SIGHTINGS_PATH.exists():
        return {"updatedAt": "", "items": {}}
    try:
        payload = json.loads(SIGHTINGS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"updatedAt": "", "items": {}}
    if not isinstance(payload, dict):
        return {"updatedAt": "", "items": {}}
    items = payload.get("items")
    if not isinstance(items, dict):
        items = {}
    return {"updatedAt": normalize_text(payload.get("updatedAt")), "items": items}


def save_sightings(store: dict[str, Any]) -> Path:
    ensure_dirs()
    store = {
        "updatedAt": dt.datetime.now().astimezone().isoformat(),
        "items": store.get("items") or {},
    }
    SIGHTINGS_PATH.write_text(json.dumps(store, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    return SIGHTINGS_PATH


def calendar_sighting_key(student: str, record: dict[str, Any]) -> str:
    uid = normalize_text(record.get("calendarUid"))
    if uid:
        # UID is stable across scrapes; keep it student-agnostic so history bootstraps cleanly.
        return f"calendar|{uid}"
    return (
        "calendar|"
        f"{normalize_text(student).lower()}|"
        f"{keyify(record.get('assignmentTitle', ''))}|"
        f"{date_only(record.get('bestDueDate') or record.get('dueDateFromCalendar')) or ''}"
    )


def ic_sighting_key(student: str, record: dict[str, Any]) -> str:
    return (
        "ic|"
        f"{normalize_text(student).lower()}|"
        f"{keyify(record.get('subject', ''))}|"
        f"{keyify(record.get('assignmentTitle', ''))}|"
        f"{date_only(record.get('dueDateFromIC') or record.get('bestDueDate')) or ''}"
    )


def override_row_key(record: dict[str, Any]) -> str:
    """Stable key for per-row overrides (prefer calendar UID, else IC sighting key)."""
    student = normalize_text(record.get("student"))
    uid = normalize_text(record.get("calendarUid"))
    source = normalize_text(record.get("source")).lower()
    if uid:
        return f"calendar|{uid}"
    if source in {"ic", "merged"}:
        return ic_sighting_key(student, record)
    return calendar_sighting_key(student, record)


def empty_overrides() -> dict[str, Any]:
    return {
        "updatedAt": "",
        "classifiers": {
            "informationalTitles": list(DEFAULT_INFORMATIONAL_TITLES),
            "informationalTitlePatterns": [],
        },
        "rows": {},
        "titleAliases": [],
        "pairLinks": [],
        "courseAssignments": [],
    }


def load_overrides() -> dict[str, Any]:
    ensure_dirs()
    seed = empty_overrides()
    if not OVERRIDES_PATH.exists():
        save_overrides(seed)
        return seed
    try:
        payload = json.loads(OVERRIDES_PATH.read_text(encoding="utf-8"))
    except Exception:
        return seed
    if not isinstance(payload, dict):
        return seed
    classifiers = payload.get("classifiers") if isinstance(payload.get("classifiers"), dict) else {}
    titles = classifiers.get("informationalTitles")
    if not isinstance(titles, list):
        titles = list(DEFAULT_INFORMATIONAL_TITLES)
    patterns = classifiers.get("informationalTitlePatterns")
    if not isinstance(patterns, list):
        patterns = []
    rows = payload.get("rows") if isinstance(payload.get("rows"), dict) else {}
    aliases = payload.get("titleAliases") if isinstance(payload.get("titleAliases"), list) else []
    pairs = payload.get("pairLinks") if isinstance(payload.get("pairLinks"), list) else []
    courses = payload.get("courseAssignments") if isinstance(payload.get("courseAssignments"), list) else []
    return {
        "updatedAt": normalize_text(payload.get("updatedAt")),
        "classifiers": {
            "informationalTitles": [normalize_text(item) for item in titles if normalize_text(item)],
            "informationalTitlePatterns": [normalize_text(item) for item in patterns if normalize_text(item)],
        },
        "rows": rows,
        "titleAliases": aliases,
        "pairLinks": pairs,
        "courseAssignments": courses,
    }


def save_overrides(store: dict[str, Any]) -> Path:
    ensure_dirs()
    payload = {
        "updatedAt": dt.datetime.now().astimezone().isoformat(),
        "classifiers": (store.get("classifiers") or empty_overrides()["classifiers"]),
        "rows": store.get("rows") or {},
        "titleAliases": store.get("titleAliases") or [],
        "pairLinks": store.get("pairLinks") or [],
        "courseAssignments": store.get("courseAssignments") or [],
    }
    OVERRIDES_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    return OVERRIDES_PATH


def build_title_alias_index(overrides: dict[str, Any] | None = None) -> dict[str, str]:
    """Map keyified title -> alias group id."""
    store = overrides if overrides is not None else load_overrides()
    index: dict[str, str] = {}
    for entry in store.get("titleAliases") or []:
        if not isinstance(entry, dict):
            continue
        group_id = normalize_text(entry.get("id")) or f"alias-{len(index)}"
        for title in entry.get("titles") or []:
            key = keyify(title)
            if key:
                index[key] = group_id
    return index


def titles_match(left: str, right: str, alias_index: dict[str, str] | None = None) -> bool:
    left_key = keyify(left)
    right_key = keyify(right)
    if not left_key or not right_key:
        return False
    if left_key == right_key:
        return True
    if not alias_index:
        return False
    left_group = alias_index.get(left_key)
    right_group = alias_index.get(right_key)
    return bool(left_group and right_group and left_group == right_group)


def new_override_id(prefix: str = "id") -> str:
    stamp = timestamp_slug().replace("-", "")
    return f"{prefix}-{stamp}-{len(prefix):02d}"


def upsert_row_override(
    *,
    key: str,
    kind: str | None = None,
    teacher: str | None = None,
    subject: str | None = None,
) -> dict[str, Any]:
    store = load_overrides()
    rows = store.get("rows") if isinstance(store.get("rows"), dict) else {}
    entry = dict(rows.get(key) or {}) if isinstance(rows.get(key), dict) else {}
    if kind is not None:
        entry["kind"] = normalize_text(kind)
    if teacher is not None:
        entry["teacher"] = normalize_text(teacher)
    if subject is not None:
        entry["subject"] = normalize_text(subject)
    rows[key] = entry
    store["rows"] = rows
    save_overrides(store)
    return store


def add_title_alias(titles: list[str], *, alias_id: str = "") -> dict[str, Any]:
    cleaned = [normalize_text(title) for title in titles if normalize_text(title)]
    # Dedupe while preserving order.
    deduped: list[str] = []
    seen: set[str] = set()
    for title in cleaned:
        key = keyify(title)
        if not key or key in seen:
            continue
        seen.add(key)
        deduped.append(title)
    if len(deduped) < 2:
        raise ValueError("Alias needs at least two distinct titles")
    store = load_overrides()
    aliases = list(store.get("titleAliases") or [])
    target_id = normalize_text(alias_id)

    if target_id:
        updated = False
        for entry in aliases:
            if not isinstance(entry, dict):
                continue
            if normalize_text(entry.get("id")) != target_id:
                continue
            entry["titles"] = deduped
            updated = True
            break
        if not updated:
            aliases.append({"id": target_id, "titles": deduped})
    else:
        # Merge into an existing group if either title already appears.
        index = build_title_alias_index(store)
        existing_ids = {index.get(keyify(title)) for title in deduped if index.get(keyify(title))}
        existing_ids.discard(None)
        if existing_ids:
            target_id = sorted(existing_ids)[0]
            for entry in aliases:
                if not isinstance(entry, dict):
                    continue
                if normalize_text(entry.get("id")) != target_id:
                    continue
                current = [normalize_text(item) for item in (entry.get("titles") or []) if normalize_text(item)]
                for title in deduped:
                    if keyify(title) not in {keyify(item) for item in current}:
                        current.append(title)
                entry["titles"] = current
                break
        else:
            aliases.append({"id": new_override_id("alias"), "titles": deduped})

    store["titleAliases"] = aliases
    save_overrides(store)
    return store


def delete_title_alias(alias_id: str) -> dict[str, Any]:
    target_id = normalize_text(alias_id)
    if not target_id:
        raise ValueError("Provide alias id")
    store = load_overrides()
    aliases = [
        entry
        for entry in (store.get("titleAliases") or [])
        if isinstance(entry, dict) and normalize_text(entry.get("id")) != target_id
    ]
    store["titleAliases"] = aliases
    save_overrides(store)
    return store


def delete_pair_link(pair_id: str) -> dict[str, Any]:
    target_id = normalize_text(pair_id)
    if not target_id:
        raise ValueError("Provide pair id")
    store = load_overrides()
    pairs = [
        entry
        for entry in (store.get("pairLinks") or [])
        if isinstance(entry, dict) and normalize_text(entry.get("id")) != target_id
    ]
    store["pairLinks"] = pairs
    save_overrides(store)
    return store


def add_pair_link(
    *,
    student: str,
    ic_key: str,
    calendar_uid: str,
    save_alias: bool = False,
    ic_title: str = "",
    calendar_title: str = "",
) -> dict[str, Any]:
    store = load_overrides()
    pairs = list(store.get("pairLinks") or [])
    student_name = normalize_text(student)
    uid = normalize_text(calendar_uid)
    ic = normalize_text(ic_key)
    if not uid or not ic:
        raise ValueError("pair link requires icKey and calendarUid")
    # Replace any existing link for this UID or IC key for the student.
    filtered = []
    for entry in pairs:
        if not isinstance(entry, dict):
            continue
        same_student = names_match(str(entry.get("student") or ""), student_name) or not student_name
        if same_student and (
            normalize_text(entry.get("calendarUid")) == uid or normalize_text(entry.get("icKey")) == ic
        ):
            continue
        filtered.append(entry)
    filtered.append(
        {
            "id": new_override_id("pair"),
            "student": student_name,
            "icKey": ic,
            "calendarUid": uid,
        }
    )
    store["pairLinks"] = filtered
    save_overrides(store)
    if save_alias and ic_title and calendar_title:
        add_title_alias([ic_title, calendar_title])
        store = load_overrides()
    return store


def add_course_assignment(
    *,
    title: str = "",
    calendar_uid: str = "",
    subject: str = "",
    teacher: str = "",
) -> dict[str, Any]:
    store = load_overrides()
    courses = list(store.get("courseAssignments") or [])
    match: dict[str, str] = {}
    if normalize_text(calendar_uid):
        match["calendarUid"] = normalize_text(calendar_uid)
    if normalize_text(title):
        match["title"] = normalize_text(title)
    if not match:
        raise ValueError("course assignment needs title or calendarUid")
    # Replace matching rule.
    kept = []
    for entry in courses:
        if not isinstance(entry, dict):
            continue
        existing_match = entry.get("match") if isinstance(entry.get("match"), dict) else {}
        if match.get("calendarUid") and normalize_text(existing_match.get("calendarUid")) == match.get("calendarUid"):
            continue
        if (
            match.get("title")
            and keyify(existing_match.get("title", "")) == keyify(match.get("title", ""))
            and not match.get("calendarUid")
        ):
            continue
        kept.append(entry)
    kept.append(
        {
            "id": new_override_id("course"),
            "match": match,
            "subject": normalize_text(subject),
            "teacher": normalize_text(teacher),
        }
    )
    store["courseAssignments"] = kept
    save_overrides(store)
    return store


def set_informational_titles(titles: list[str]) -> dict[str, Any]:
    store = load_overrides()
    classifiers = dict(store.get("classifiers") or {})
    cleaned = [normalize_text(title) for title in titles if normalize_text(title)]
    classifiers["informationalTitles"] = cleaned
    classifiers.setdefault("informationalTitlePatterns", [])
    store["classifiers"] = classifiers
    save_overrides(store)
    return store


def resolve_item_kind(record: dict[str, Any], overrides: dict[str, Any] | None = None) -> str:
    store = overrides if overrides is not None else load_overrides()
    key = override_row_key(record)
    row = (store.get("rows") or {}).get(key)
    if isinstance(row, dict) and normalize_text(row.get("kind")):
        kind = normalize_text(row.get("kind")).lower()
        if kind in {"informational", "graded_work", "normal"}:
            return "informational" if kind == "informational" else "graded_work"
    title = normalize_text(record.get("assignmentTitle"))
    title_key = keyify(title)
    for listed in (store.get("classifiers") or {}).get("informationalTitles") or []:
        if keyify(listed) == title_key:
            return "informational"
    for pattern in (store.get("classifiers") or {}).get("informationalTitlePatterns") or []:
        pat = normalize_text(pattern)
        if not pat:
            continue
        try:
            if re.search(pat, title, flags=re.I):
                return "informational"
        except re.error:
            if pat.lower() in title.lower():
                return "informational"
    return "graded_work"


def apply_course_assignments(
    record: dict[str, Any],
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    store = overrides if overrides is not None else load_overrides()
    item = dict(record)
    source = normalize_text(item.get("source")).lower()
    key = override_row_key(item)
    row = (store.get("rows") or {}).get(key)

    def apply_teacher_subject(teacher: str, subject: str, *, force: bool) -> None:
        if teacher and (force or source != "ic" or not normalize_text(item.get("teacher"))):
            item["teacher"] = teacher
        if subject and (force or source != "ic" or not normalize_text(item.get("subject"))):
            item["subject"] = subject

    # Title/UID course rules fill gaps on calendar/merged (and empty IC fields only).
    title_key = keyify(item.get("assignmentTitle", ""))
    uid = normalize_text(item.get("calendarUid"))
    for entry in store.get("courseAssignments") or []:
        if not isinstance(entry, dict):
            continue
        match = entry.get("match") if isinstance(entry.get("match"), dict) else {}
        matched = False
        if normalize_text(match.get("calendarUid")) and uid and normalize_text(match.get("calendarUid")) == uid:
            matched = True
        elif keyify(match.get("title", "")) and keyify(match.get("title", "")) == title_key:
            matched = True
        if not matched:
            continue
        apply_teacher_subject(
            normalize_text(entry.get("teacher")),
            normalize_text(entry.get("subject")),
            force=False,
        )
        break

    # Per-row overrides win and may force teacher/subject even on calendar/merged.
    if isinstance(row, dict):
        apply_teacher_subject(
            normalize_text(row.get("teacher")),
            normalize_text(row.get("subject")),
            force=source != "ic",
        )
    return item


def apply_item_overrides(
    records: list[dict[str, Any]],
    overrides: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    store = overrides if overrides is not None else load_overrides()
    annotated: list[dict[str, Any]] = []
    for record in records:
        item = apply_course_assignments(record, store)
        kind = resolve_item_kind(item, store)
        student = normalize_text(item.get("student"))
        source = normalize_text(item.get("source")).lower()
        item["itemKind"] = kind
        item["overrideKey"] = override_row_key(item)
        item["icKey"] = ic_sighting_key(student, item) if source in {"ic", "merged"} else ""
        item["calendarUid"] = normalize_text(item.get("calendarUid"))
        annotated.append(item)
    return annotated


def _touch_sighting(
    items: dict[str, Any],
    key: str,
    *,
    channel: str,
    student: str,
    record: dict[str, Any],
    observed_at: str,
    created_at: str = "",
) -> dict[str, Any]:
    title = normalize_text(record.get("assignmentTitle"))
    due = date_only(record.get("bestDueDate") or record.get("dueDateFromCalendar") or record.get("dueDateFromIC"))
    existing = items.get(key) if isinstance(items.get(key), dict) else {}
    imported_at = earliest_timestamp(existing.get("importedAt"), existing.get("firstSeenAt"), observed_at) or observed_at
    created = earliest_timestamp(existing.get("createdAt"), created_at)
    channel_l = normalize_text(channel).lower()
    if channel_l == "calendar":
        # Import/scrape time is metadata only — never a stand-in for "posted/seen" notice.
        first_appeared = created
        lead = calendar_lead_days(created, due)
    else:
        first_appeared = earliest_timestamp(created, imported_at) or imported_at
        lead = lead_days_between(first_appeared, due)
    entry = {
        "key": key,
        "channel": channel,
        "student": student,
        "title": title,
        "subject": normalize_text(record.get("subject") or existing.get("subject")),
        "teacher": normalize_text(record.get("teacher") or existing.get("teacher")),
        "dueDate": due or existing.get("dueDate") or "",
        "uid": normalize_text(record.get("calendarUid") or existing.get("uid")),
        "createdAt": created,
        "importedAt": imported_at,
        "firstSeenAt": imported_at,
        "firstAppearedAt": first_appeared,
        "lastSeenAt": observed_at or existing.get("lastSeenAt") or imported_at,
        "leadDays": lead,
        "sightingCount": int(existing.get("sightingCount") or 0) + 1,
    }
    items[key] = entry
    return entry


def annotate_records_with_sightings(
    records: list[dict[str, Any]],
    *,
    observed_at: str | None = None,
    ic_observed_at: str | None = None,
) -> list[dict[str, Any]]:
    """Persist import/sighting history and attach lead-time fields to assignment rows.

    WebCal import time is tracked for history/UI but must not drive lead/notice math unless
    the ICS row includes an authentic CREATED timestamp (rare for Schoology feeds here).
    Infinite Campus prefers assignedDate; otherwise capture/scrape time is the proxy.
    """
    store = load_sightings()
    items = store.get("items") or {}
    now = observed_at or dt.datetime.now().astimezone().isoformat()
    annotated: list[dict[str, Any]] = []

    for record in records:
        item = dict(record)
        student = normalize_text(item.get("student")) or "Student"
        source = normalize_text(item.get("source")).lower()
        calendar_entry = None
        ic_entry = None

        if source in {"calendar", "merged"}:
            calendar_entry = _touch_sighting(
                items,
                calendar_sighting_key(student, item),
                channel="calendar",
                student=student,
                record=item,
                observed_at=now,
                created_at=normalize_text(item.get("calendarCreatedAt")),
            )
        if source in {"ic", "merged"}:
            ic_entry = _touch_sighting(
                items,
                ic_sighting_key(student, item),
                channel="ic",
                student=student,
                record=item,
                observed_at=ic_observed_at or normalize_text(item.get("lastSeenAt")) or now,
                created_at=normalize_text(item.get("icAssignedAt")),
            )

        calendar_imported = (calendar_entry or {}).get("importedAt") or (calendar_entry or {}).get("firstSeenAt") or ""
        calendar_created = (
            normalize_text(item.get("calendarCreatedAt"))
            or (calendar_entry or {}).get("createdAt")
            or ""
        )
        first_ic = (ic_entry or {}).get("firstAppearedAt") or ""
        # Prefer authentic IC assignedDate over scrape-first-seen when present.
        ic_assigned = normalize_text(item.get("icAssignedAt"))
        if ic_assigned:
            first_ic = earliest_timestamp(ic_assigned, first_ic) or ic_assigned

        # Only authentic calendar CREATED participates in "who showed it first" / lead.
        first_appeared = earliest_timestamp(calendar_created, first_ic)
        due = date_only(item.get("bestDueDate"))
        if calendar_created and (
            not first_ic
            or (parse_timestamp(calendar_created) or dt.datetime.max.replace(tzinfo=dt.timezone.utc))
            <= (parse_timestamp(first_ic) or dt.datetime.max.replace(tzinfo=dt.timezone.utc))
        ):
            lead_channel = "calendar"
            lead = calendar_lead_days(calendar_created, due)
        elif first_ic:
            lead_channel = "ic"
            lead = lead_days_between(first_ic, due)
        else:
            lead_channel = ""
            lead = None

        item["calendarImportedAt"] = calendar_imported
        item["firstSeenCalendarAt"] = calendar_imported
        item["firstSeenIcAt"] = first_ic
        item["firstAppearedAt"] = first_appeared
        item["leadDays"] = lead
        item["leadChannel"] = lead_channel
        annotated.append(item)

    save_sightings({"items": items})
    return annotated


DIFF_COMPARE_FIELDS = (
    ("grade", "grade"),
    ("missing", "missing"),
    ("completion", "status"),
    ("status", "status detail"),
    ("bestDueDate", "due date"),
    ("source", "source"),
    ("overallGrade", "class grade"),
    ("icAssignedAt", "assigned"),
    ("icGradedAt", "graded"),
)


def assignment_diff_key(record: dict[str, Any]) -> str:
    student = normalize_text(record.get("student")).lower()
    uid = normalize_text(record.get("calendarUid"))
    if uid:
        return f"uid|{uid}|{student}"
    return (
        f"row|{student}|"
        f"{keyify(record.get('subject', ''))}|"
        f"{keyify(record.get('assignmentTitle', ''))}|"
        f"{date_only(record.get('bestDueDate')) or ''}"
    )


def index_assignments_from_payload(payload: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    if not isinstance(payload, dict):
        return index
    students = payload.get("students")
    rows: list[dict[str, Any]] = []
    if isinstance(students, list) and students:
        for student in students:
            summary = (student or {}).get("summary") or {}
            for row in summary.get("all") or []:
                if isinstance(row, dict):
                    rows.append(row)
    else:
        summary = payload.get("summary") or {}
        for row in summary.get("all") or []:
            if isinstance(row, dict):
                rows.append(row)
    for row in rows:
        index[assignment_diff_key(row)] = row
    return index


def _normalize_diff_value(field: str, value: Any) -> str:
    if field == "missing":
        return "true" if parse_bool(value) else "false"
    return normalize_text(value).lower()


def annotate_records_with_scrape_diff(
    records: list[dict[str, Any]],
    previous_payload: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Compare this scrape to the previous merged snapshot and tag rows."""
    previous_index = index_assignments_from_payload(previous_payload)
    has_baseline = bool(previous_index) or bool(
        isinstance(previous_payload, dict) and previous_payload.get("generatedAt")
    )
    annotated: list[dict[str, Any]] = []
    new_count = 0
    updated_count = 0
    unchanged_count = 0
    changed_samples: list[dict[str, Any]] = []

    current_keys: set[str] = set()
    for record in records:
        item = dict(record)
        key = assignment_diff_key(item)
        current_keys.add(key)
        prior = previous_index.get(key)

        if not has_baseline:
            item["change"] = ""
            item["changeDetails"] = []
        elif prior is None:
            item["change"] = "new"
            item["changeDetails"] = ["appeared within the last day"]
            new_count += 1
            changed_samples.append(
                {
                    "title": normalize_text(item.get("assignmentTitle")),
                    "subject": normalize_text(item.get("subject")),
                    "change": "new",
                    "details": item["changeDetails"],
                    "dueDate": date_only(item.get("bestDueDate")) or "",
                }
            )
        else:
            details: list[str] = []
            for field, label in DIFF_COMPARE_FIELDS:
                left = _normalize_diff_value(field, prior.get(field))
                right = _normalize_diff_value(field, item.get(field))
                if left != right:
                    if field == "missing":
                        details.append("marked missing" if parse_bool(item.get("missing")) else "no longer missing")
                    elif field in {"grade", "overallGrade", "bestDueDate", "source", "completion", "status"}:
                        before = normalize_text(prior.get(field)) or "—"
                        after = normalize_text(item.get(field)) or "—"
                        details.append(f"{label}: {before} → {after}")
                    else:
                        details.append(f"{label} changed")
            # Deduplicate overlapping status labels.
            deduped: list[str] = []
            for detail in details:
                if detail not in deduped:
                    deduped.append(detail)
            if deduped:
                item["change"] = "updated"
                item["changeDetails"] = deduped
                updated_count += 1
                changed_samples.append(
                    {
                        "title": normalize_text(item.get("assignmentTitle")),
                        "subject": normalize_text(item.get("subject")),
                        "change": "updated",
                        "details": deduped,
                        "dueDate": date_only(item.get("bestDueDate")) or "",
                    }
                )
            else:
                item["change"] = ""
                item["changeDetails"] = []
                unchanged_count += 1
        annotated.append(item)

    removed: list[dict[str, Any]] = []
    if has_baseline:
        for key, prior in previous_index.items():
            if key in current_keys:
                continue
            removed.append(
                {
                    "title": normalize_text(prior.get("assignmentTitle")),
                    "subject": normalize_text(prior.get("subject")),
                    "dueDate": date_only(prior.get("bestDueDate")) or "",
                    "source": normalize_text(prior.get("source")),
                    "grade": normalize_text(prior.get("grade")),
                }
            )

    changed_samples.sort(key=lambda row: (row.get("change") != "new", row.get("dueDate") or "", row.get("title") or ""))
    summary = {
        "comparedTo": normalize_text((previous_payload or {}).get("generatedAt")) if previous_payload else "",
        "hasBaseline": has_baseline,
        "newCount": new_count,
        "updatedCount": updated_count,
        "unchangedCount": unchanged_count,
        "removedCount": len(removed),
        "new": [row for row in changed_samples if row.get("change") == "new"][:40],
        "updated": [row for row in changed_samples if row.get("change") == "updated"][:40],
        "removed": removed[:40],
        "visibleForHours": CHANGE_VISIBLE_HOURS,
    }
    return annotated, summary


def change_still_visible(detected_at: Any, now: dt.datetime | None = None) -> bool:
    """True while a new/updated mark is still inside the retention window."""
    detected = parse_timestamp(detected_at)
    if detected is None:
        return False
    current = now or dt.datetime.now().astimezone()
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt.timezone.utc)
    age = current - detected.astimezone(current.tzinfo)
    return dt.timedelta(0) <= age < dt.timedelta(hours=CHANGE_VISIBLE_HOURS)


def _change_sample(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": normalize_text(item.get("assignmentTitle")),
        "subject": normalize_text(item.get("subject")),
        "change": normalize_text(item.get("change")),
        "details": list(item.get("changeDetails") or []),
        "dueDate": date_only(item.get("bestDueDate")) or "",
    }


def load_change_marks(now: dt.datetime | None = None) -> dict[str, dict[str, Any]]:
    """Load retained new/updated marks, or rebuild them from recent snapshots."""
    ensure_dirs()
    if CHANGE_MARKS_PATH.exists():
        try:
            payload = json.loads(CHANGE_MARKS_PATH.read_text(encoding="utf-8"))
        except Exception:
            payload = None
        items = payload.get("items") if isinstance(payload, dict) else None
        if isinstance(items, dict):
            return {key: value for key, value in items.items() if isinstance(value, dict)}
    return bootstrap_change_marks(now or dt.datetime.now().astimezone())


def save_change_marks(items: dict[str, dict[str, Any]]) -> Path:
    ensure_dirs()
    payload = {
        "updatedAt": dt.datetime.now().astimezone().isoformat(),
        "visibleForHours": CHANGE_VISIBLE_HOURS,
        "items": items,
    }
    CHANGE_MARKS_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    return CHANGE_MARKS_PATH


def _rows_with_student(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Assignment rows from a merged snapshot, with the student name filled in."""
    rows: list[dict[str, Any]] = []
    students = payload.get("students")
    if isinstance(students, list) and students:
        for block in students:
            if not isinstance(block, dict):
                continue
            student_name = normalize_text(block.get("student"))
            summary = block.get("summary") or {}
            for row in summary.get("all") or []:
                if not isinstance(row, dict):
                    continue
                item = dict(row)
                if student_name and not normalize_text(item.get("student")):
                    item["student"] = student_name
                rows.append(item)
        return rows
    return list(index_assignments_from_payload(payload).values())


def bootstrap_change_marks(now: dt.datetime) -> dict[str, dict[str, Any]]:
    """Recover today's badges from dated merges made before retention existed."""
    marks: dict[str, dict[str, Any]] = {}
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    if not NORMALIZED_DIR.exists():
        return marks
    cutoff = now - dt.timedelta(hours=CHANGE_VISIBLE_HOURS)
    for path in sorted(NORMALIZED_DIR.glob("merged-*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        generated = normalize_text(payload.get("generatedAt"))
        detected = parse_timestamp(generated)
        if detected is None or detected.astimezone(now.tzinfo) < cutoff:
            continue
        rows = _rows_with_student(payload)
        flagged = []
        for row in rows:
            change = normalize_text(row.get("change"))
            if change in {"new", "updated"}:
                flagged.append((change, row))
        new_count = sum(1 for change, _row in flagged if change == "new")
        # The first merge against an empty catalog flags almost every row. Keeping
        # those would make the New filter useless, so only small increments are recovered.
        skip_bulk_new = bool(rows) and (new_count / len(rows)) > BOOTSTRAP_BULK_NEW_FRACTION
        for change, row in flagged:
            if change == "new" and skip_bulk_new:
                continue
            key = assignment_diff_key(row)
            entry = marks.setdefault(key, {})
            details = row.get("changeDetails") if isinstance(row.get("changeDetails"), list) else []
            if change == "new":
                previous = parse_timestamp(entry.get("newAt"))
                if previous is None or detected < previous:
                    entry["newAt"] = generated
                    entry["newDetails"] = details or ["appeared within the last day"]
            else:
                previous = parse_timestamp(entry.get("updatedAt"))
                if previous is None or detected > previous:
                    entry["updatedAt"] = generated
                    entry["updatedDetails"] = details
    return marks


def prune_change_marks(
    marks: dict[str, dict[str, Any]],
    now: dt.datetime,
) -> dict[str, dict[str, Any]]:
    """Drop marks well past the window so the file does not grow without bound."""
    horizon = dt.timedelta(days=7)
    kept: dict[str, dict[str, Any]] = {}
    for key, entry in marks.items():
        if not isinstance(entry, dict):
            continue
        cleaned: dict[str, Any] = {}
        for field, detail_field in (("newAt", "newDetails"), ("updatedAt", "updatedDetails")):
            detected = parse_timestamp(entry.get(field))
            if detected is None:
                continue
            age = now - detected.astimezone(now.tzinfo)
            if age >= horizon:
                continue
            cleaned[field] = normalize_text(entry.get(field))
            details = entry.get(detail_field)
            if isinstance(details, list):
                cleaned[detail_field] = details
        if cleaned:
            kept[key] = cleaned
    return kept


def _retained_new_details(entry: dict[str, Any]) -> list[str]:
    details = [
        normalize_text(detail)
        for detail in (entry.get("newDetails") or [])
        if normalize_text(detail) and "appeared" not in normalize_text(detail).lower()
    ]
    return ["appeared within the last day", *details]


def apply_sticky_change_marks(
    records: list[dict[str, Any]],
    marks: dict[str, dict[str, Any]],
    *,
    now: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Keep new/updated badges until they are a day old, across later scrapes.

    A row that first appeared during the window stays "new" even if a later
    scrape also changed a grade or date. Update details are still attached.
    """
    current = now or dt.datetime.now().astimezone()
    now_iso = current.isoformat()
    for item in records:
        key = assignment_diff_key(item)
        entry = marks.get(key)
        if not isinstance(entry, dict):
            entry = {}
        immediate = normalize_text(item.get("change"))
        details = [normalize_text(detail) for detail in (item.get("changeDetails") or []) if normalize_text(detail)]
        if immediate == "new":
            entry["newAt"] = now_iso
            entry["newDetails"] = details or ["appeared within the last day"]
        elif immediate == "updated":
            entry["updatedAt"] = now_iso
            entry["updatedDetails"] = details

        new_visible = change_still_visible(entry.get("newAt"), current)
        updated_visible = change_still_visible(entry.get("updatedAt"), current)
        if new_visible:
            sticky_details = _retained_new_details(entry)
            if updated_visible:
                for detail in entry.get("updatedDetails") or []:
                    text = normalize_text(detail)
                    if text and text not in sticky_details:
                        sticky_details.append(text)
            item["change"] = "new"
            item["changeDetails"] = sticky_details
        elif updated_visible:
            item["change"] = "updated"
            item["changeDetails"] = [
                normalize_text(detail)
                for detail in (entry.get("updatedDetails") or [])
                if normalize_text(detail)
            ]
        else:
            item["change"] = ""
            item["changeDetails"] = []

        if entry.get("newAt") or entry.get("updatedAt"):
            marks[key] = entry
    return records


def recount_retained_changes(
    records: list[dict[str, Any]],
    scrape_diff: dict[str, Any],
) -> dict[str, Any]:
    """Make the summary counts match badges that are still inside the window."""
    updated = dict(scrape_diff)
    new_rows = [_change_sample(item) for item in records if item.get("change") == "new"]
    updated_rows = [_change_sample(item) for item in records if item.get("change") == "updated"]
    new_rows.sort(key=lambda row: (row.get("dueDate") or "", row.get("title") or ""))
    updated_rows.sort(key=lambda row: (row.get("dueDate") or "", row.get("title") or ""))
    updated["newCount"] = len(new_rows)
    updated["updatedCount"] = len(updated_rows)
    updated["unchangedCount"] = sum(1 for item in records if not item.get("change"))
    updated["new"] = new_rows[:40]
    updated["updated"] = updated_rows[:40]
    updated["visibleForHours"] = CHANGE_VISIBLE_HOURS
    return updated


def build_lead_time_analysis(records: list[dict[str, Any]]) -> dict[str, Any]:
    by_channel: dict[str, list[int]] = {"calendar": [], "ic": [], "either": []}
    by_subject: dict[str, list[int]] = {}
    samples: list[dict[str, Any]] = []

    for record in records:
        lead = record.get("leadDays")
        if lead is None:
            continue
        try:
            lead_int = int(lead)
        except (TypeError, ValueError):
            continue
        channel = normalize_text(record.get("leadChannel")).lower()
        if channel in by_channel:
            by_channel[channel].append(lead_int)
        by_channel["either"].append(lead_int)
        subject = normalize_text(record.get("subject")) or "Uncategorized"
        by_subject.setdefault(subject, []).append(lead_int)
        samples.append(
            {
                "title": normalize_text(record.get("assignmentTitle")),
                "subject": subject,
                "dueDate": date_only(record.get("bestDueDate")) or "",
                "firstAppearedAt": normalize_text(record.get("firstAppearedAt")),
                "leadDays": lead_int,
                "leadChannel": channel or "unknown",
                "source": normalize_text(record.get("source")),
            }
        )

    samples.sort(key=lambda row: (row.get("dueDate") or "", row.get("title") or ""), reverse=True)
    subject_stats = [
        {"subject": subject, **summarize_lead_days(values)}
        for subject, values in sorted(by_subject.items(), key=lambda item: item[0].lower())
    ]
    return {
        "explanation": (
            "Lead time is how many days before the due date an assignment first appeared. "
            "Infinite Campus API assignedDate is preferred when available (with gradedAt from "
            "scoreModifiedDate). WebCal contributes only when ICS includes CREATED — import/"
            "scrape time is never treated as publish time."
        ),
        "overall": summarize_lead_days(by_channel["either"]),
        "calendar": summarize_lead_days(by_channel["calendar"]),
        "infiniteCampus": summarize_lead_days(by_channel["ic"]),
        "bySubject": subject_stats,
        "samples": samples[:40],
    }


def bootstrap_sightings_from_history() -> dict[str, Any]:
    """Seed first-seen times from dated ICS/IC snapshot files already on disk."""
    store = load_sightings()
    items = store.get("items") or {}

    for path in sorted(RAW_SCHOOLOGY_DIR.glob("schoology-*.ics")):
        if path.name.endswith("-latest.ics"):
            continue
        match = re.search(r"(\d{8}-\d{6})", path.name)
        if match:
            stamp = dt.datetime.strptime(match.group(1), "%Y%m%d-%H%M%S").astimezone().isoformat()
        else:
            stamp = dt.datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat()
        try:
            events = normalize_schoology_events(parse_ics_events(path.read_text(encoding="utf-8")))
        except Exception:
            continue
        for record in events:
            _touch_sighting(
                items,
                calendar_sighting_key("", record),
                channel="calendar",
                student="",
                record=record,
                observed_at=stamp,
                created_at=normalize_text(record.get("calendarCreatedAt")),
            )

    for path in sorted(RAW_IC_DIR.glob("ic-*.json")):
        if path.name in {"ic-demo-sample.json"}:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        captured_at = normalize_text(payload.get("capturedAt"))
        if not captured_at:
            match = re.search(r"(\d{8}-\d{6})", path.name)
            captured_at = (
                dt.datetime.strptime(match.group(1), "%Y%m%d-%H%M%S").astimezone().isoformat()
                if match
                else dt.datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat()
            )
        for record in normalize_ic_capture(payload):
            _touch_sighting(
                items,
                ic_sighting_key(normalize_text(record.get("student")), record),
                channel="ic",
                student=normalize_text(record.get("student")),
                record=record,
                observed_at=captured_at,
            )

    return {"items": items}


def ensure_sightings_bootstrapped() -> None:
    """Bootstrap sighting history once when the store is empty; skip on later merges."""
    store = load_sightings()
    if store.get("items"):
        return
    save_sightings(bootstrap_sightings_from_history())


def normalize_ic_capture(data: dict[str, Any], student_name: str | None = None) -> list[dict[str, Any]]:
    captured_at = normalize_text(data.get("capturedAt"))
    source_url = normalize_text(data.get("sourceUrl"))
    normalized: list[dict[str, Any]] = []

    targets = iter_capture_students(data)
    if student_name:
        wanted = normalize_text(student_name).lower()
        targets = [item for item in targets if normalize_text(item.get("student")).lower() == wanted]

    for student_block in targets:
        student = normalize_text(student_block.get("student"))
        for course in student_block.get("courses", []):
            subject = normalize_text(course.get("subject"))
            teacher = normalize_text(course.get("teacher"))
            overall_grade = normalize_text(course.get("overallGrade") or course.get("grade"))
            assignments = list(course.get("assignments", []))

            # Keep course-level grades even when assignment rows were not captured.
            if not assignments and overall_grade and subject and subject.lower() != "assignments":
                assignments = [
                    {
                        "title": f"{subject} current grade",
                        "description": "Course-level grade captured from Infinite Campus Grades page",
                        "grade": overall_grade,
                        "status": "course-grade",
                        "missing": False,
                        "dueDate": None,
                        "notes": "",
                    }
                ]

            course_details = normalize_multiline_text(course.get("details"))
            for assignment in assignments:
                title = normalize_text(assignment.get("title"))
                if not title:
                    continue
                grade = normalize_text(assignment.get("grade"))
                grade = repair_extra_credit_grade(assignment, grade)
                missing = parse_bool(assignment.get("missing"))
                status = normalize_text(assignment.get("status"))
                if missing:
                    completion = "missing"
                elif grade or status.lower() in {"graded", "score", "complete", "completed"}:
                    completion = "graded"
                else:
                    completion = "assigned"
                notes = normalize_multiline_text(assignment.get("notes"))
                if course_details and title.endswith("current grade") and not notes:
                    notes = course_details
                assigned_at = normalize_text(
                    assignment.get("assignedDate")
                    or assignment.get("createdAt")
                    or assignment.get("startDate")
                )
                graded_at = normalize_text(
                    assignment.get("gradedAt")
                    or assignment.get("scoreModifiedDate")
                    or assignment.get("modifiedAt")
                )
                due_raw = normalize_text(
                    assignment.get("dueDate") or assignment.get("endDate")
                )
                record = {
                    "student": student,
                    "subject": subject,
                    "teacher": teacher,
                    "assignmentTitle": title,
                    "assignmentDescription": normalize_multiline_text(assignment.get("description")),
                    "grade": grade,
                    "overallGrade": overall_grade,
                    "status": status,
                    "completion": completion,
                    "missing": missing,
                    "dueDateFromIC": date_only(due_raw),
                    "dueDateFromCalendar": None,
                    "bestDueDate": date_only(due_raw),
                    "source": "ic",
                    "lastSeenAt": captured_at,
                    "notes": notes,
                    "calendarDescription": "",
                    "calendarLocation": "",
                    "sourceUrl": source_url,
                    "icAssignedAt": assigned_at,
                    "icGradedAt": graded_at,
                    "icModifiedAt": normalize_text(assignment.get("modifiedAt") or graded_at),
                    "icReleasedAt": normalize_text(assignment.get("releasedAt") or assignment.get("releaseScoresTimeStamp")),
                    "icObjectSectionID": assignment.get("objectSectionID"),
                    "icSectionID": assignment.get("sectionID"),
                }
                normalized.append(record)
    return normalized


def normalize_schoology_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for event in events:
        title = normalize_text(event.get("SUMMARY"))
        if not title:
            continue
        description = normalize_multiline_text(event.get("DESCRIPTION"))
        due_value = event.get("DUE") or event.get("DTSTART")
        created_at = normalize_text(event.get("CREATED"))
        modified_at = normalize_text(event.get("LAST-MODIFIED"))
        # Schoology webcal often stamps every event with the feed export DTSTAMP,
        # so DTSTAMP alone is not a reliable per-assignment creation time.
        normalized.append(
            {
                "student": "",
                "subject": normalize_text(event.get("CATEGORIES")),
                "teacher": "",
                "assignmentTitle": title,
                "assignmentDescription": description,
                "grade": "",
                "overallGrade": "",
                "status": "calendar",
                "completion": "assigned",
                "missing": False,
                "dueDateFromIC": None,
                "dueDateFromCalendar": date_only(due_value),
                "bestDueDate": date_only(due_value),
                "source": "calendar",
                "lastSeenAt": modified_at or created_at,
                "notes": "",
                "calendarSummary": title,
                "calendarDescription": description,
                "calendarLocation": normalize_text(event.get("LOCATION")),
                "calendarUid": normalize_text(event.get("UID")),
                "calendarCreatedAt": created_at,
                "calendarModifiedAt": modified_at,
                "sourceUrl": normalize_text(event.get("URL")),
            }
        )
    return normalized


def due_distance_days(left: str | None, right: str | None) -> int:
    if not left or not right:
        return 99
    try:
        left_date = dt.date.fromisoformat(left)
        right_date = dt.date.fromisoformat(right)
    except ValueError:
        return 99
    return abs((left_date - right_date).days)


def days_from_today(value: str | None) -> int:
    if not value:
        return 999
    try:
        due_date = dt.date.fromisoformat(value)
    except ValueError:
        return 999
    return (due_date - dt.date.today()).days


def candidate_score(
    ic_record: dict[str, Any],
    cal_record: dict[str, Any],
    alias_index: dict[str, str] | None = None,
) -> int:
    if not titles_match(
        str(ic_record.get("assignmentTitle") or ""),
        str(cal_record.get("assignmentTitle") or ""),
        alias_index,
    ):
        return -1

    score = 100
    if alias_index and keyify(ic_record.get("assignmentTitle", "")) != keyify(cal_record.get("assignmentTitle", "")):
        # Alias hit — slightly less than exact title, still strong.
        score = 95
    ic_subject = keyify(ic_record.get("subject", ""))
    cal_subject = keyify(cal_record.get("subject", ""))
    if ic_subject and cal_subject and ic_subject == cal_subject:
        score += 20

    distance = due_distance_days(ic_record.get("dueDateFromIC"), cal_record.get("dueDateFromCalendar"))
    if distance == 0:
        score += 15
    elif distance <= 2:
        score += 10
    elif distance <= 7:
        score += 5

    # When Infinite Campus does not have a due date, repeated Schoology titles
    # are common. Prefer the closest current or upcoming calendar item rather
    # than an older historical duplicate.
    if not ic_record.get("dueDateFromIC"):
        offset = days_from_today(cal_record.get("dueDateFromCalendar"))
        if offset >= 0:
            score += max(0, 20 - offset)
        else:
            score += max(0, 10 + offset)

    return score


def teacher_last_name(teacher: str) -> str:
    text = normalize_text(teacher)
    if not text:
        return ""
    # Common IC form: "Last, First M"
    if "," in text:
        return keyify(text.split(",", 1)[0])
    parts = text.split()
    return keyify(parts[-1]) if parts else ""


def title_family_key(title: str) -> str:
    """Collapse week/term/year noise so related titles group together."""
    text = keyify(title)
    text = re.sub(r"\bq\d+\s*w\d+\b", "termweek", text)
    text = re.sub(r"\bweek\s*\d+\b", "week", text)
    text = re.sub(r"\b\d{4}\b", "", text)
    text = re.sub(r"\b\d+\b", "", text)
    return " ".join(text.split())


def build_course_context(ic_records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    courses: dict[str, dict[str, Any]] = {}
    for record in ic_records:
        subject = normalize_text(record.get("subject"))
        if not subject:
            continue
        key = subject.lower()
        course = courses.setdefault(
            key,
            {
                "subject": subject,
                "teacher": normalize_text(record.get("teacher")),
                "lastName": teacher_last_name(record.get("teacher", "")),
                "titleKeys": set(),
                "familyKeys": set(),
            },
        )
        if not course.get("teacher") and record.get("teacher"):
            course["teacher"] = normalize_text(record.get("teacher"))
            course["lastName"] = teacher_last_name(record.get("teacher", ""))
        title = normalize_text(record.get("assignmentTitle"))
        if title and not title.lower().endswith("current grade"):
            course["titleKeys"].add(keyify(title))
            family = title_family_key(title)
            if family:
                course["familyKeys"].add(family)
    return list(courses.values())


def infer_course_for_calendar(
    cal_record: dict[str, Any],
    courses: list[dict[str, Any]],
) -> tuple[str, str]:
    """Guess subject/teacher for calendar-only rows using IC course context.

    Schoology ICS feeds often omit CATEGORIES, which otherwise becomes Unknown.
    """
    if normalize_text(cal_record.get("subject")):
        return normalize_text(cal_record.get("subject")), normalize_text(cal_record.get("teacher"))
    if not courses:
        return "", ""

    title = normalize_text(cal_record.get("assignmentTitle"))
    blob = " ".join(
        [
            title,
            normalize_text(cal_record.get("assignmentDescription")),
            normalize_text(cal_record.get("calendarDescription")),
            normalize_text(cal_record.get("calendarLocation")),
        ]
    ).lower()
    title_key = keyify(title)
    family = title_family_key(title)

    # 1) Exact IC title already seen in one course.
    exact_hits = [course for course in courses if title_key and title_key in course["titleKeys"]]
    if len(exact_hits) == 1:
        return exact_hits[0]["subject"], exact_hits[0]["teacher"]

    # 2) Same title family (Practice Log Week N, Q2W4 Practice Log, etc.).
    family_hits = [course for course in courses if family and family in course["familyKeys"]]
    if len(family_hits) == 1:
        return family_hits[0]["subject"], family_hits[0]["teacher"]

    # 2b) Strong token overlap with a single IC title (handles minor wording drift).
    title_tokens = {token for token in title_key.split() if len(token) >= 4}
    if len(title_tokens) >= 2:
        overlap_hits: list[tuple[int, dict[str, Any]]] = []
        for course in courses:
            best_overlap = 0
            for ic_title in course["titleKeys"]:
                ic_tokens = {token for token in ic_title.split() if len(token) >= 4}
                if not ic_tokens:
                    continue
                overlap = len(title_tokens & ic_tokens)
                needed = max(2, min(len(title_tokens), len(ic_tokens)))
                if overlap >= needed and overlap / max(len(title_tokens), 1) >= 0.6:
                    best_overlap = max(best_overlap, overlap)
            if best_overlap:
                overlap_hits.append((best_overlap, course))
        if overlap_hits:
            overlap_hits.sort(key=lambda item: item[0], reverse=True)
            best = overlap_hits[0][0]
            top = [course for score, course in overlap_hits if score == best]
            if len(top) == 1:
                return top[0]["subject"], top[0]["teacher"]

    # 3) Teacher last name appears in the calendar title/description ("Smith Agenda").
    teacher_hits = []
    for course in courses:
        last = course.get("lastName") or ""
        if last and len(last) >= 3 and re.search(rf"\b{re.escape(last)}\b", blob):
            teacher_hits.append(course)
    if len(teacher_hits) == 1:
        return teacher_hits[0]["subject"], teacher_hits[0]["teacher"]

    # 4) Distinctive course keywords from the IC subject name.
    keyword_hits = []
    for course in courses:
        subject = course["subject"]
        tokens = [
            token
            for token in re.findall(r"[a-zA-Z]{3,}", subject.lower())
            if token not in {"the", "and", "grade", "ms", "hs", "class", "course"}
        ]
        # Prefer the most specific token (band, algebra) over generic ones.
        if any(re.search(rf"\b{re.escape(token)}\b", blob) for token in tokens):
            keyword_hits.append((len(max(tokens, key=len)) if tokens else 0, course))
    if keyword_hits:
        keyword_hits.sort(key=lambda item: item[0], reverse=True)
        best_len = keyword_hits[0][0]
        top = [course for length, course in keyword_hits if length == best_len]
        if len(top) == 1:
            return top[0]["subject"], top[0]["teacher"]

    # 5) Concert / ensemble wording maps to a Band/Choir/Orchestra course when unique.
    music_blob = bool(re.search(r"\b(concert|ensemble|rehearsal|uniform|practice log)\b", blob))
    if music_blob:
        music_courses = [
            course
            for course in courses
            if re.search(r"\b(band|choir|orchestra|music)\b", course["subject"].lower())
        ]
        if len(music_courses) == 1:
            return music_courses[0]["subject"], music_courses[0]["teacher"]

    return "", ""


def apply_course_inference(
    record: dict[str, Any],
    courses: list[dict[str, Any]],
) -> dict[str, Any]:
    item = dict(record)
    subject, teacher = infer_course_for_calendar(item, courses)
    if subject and not normalize_text(item.get("subject")):
        item["subject"] = subject
    if teacher and not normalize_text(item.get("teacher")):
        item["teacher"] = teacher
    return item


def _merge_ic_calendar_pair(ic_record: dict[str, Any], cal_record: dict[str, Any]) -> dict[str, Any]:
    due_ic = ic_record.get("dueDateFromIC")
    due_calendar = cal_record.get("dueDateFromCalendar")
    return {
        **ic_record,
        "dueDateFromCalendar": due_calendar,
        "bestDueDate": due_ic or due_calendar,
        "source": "merged",
        "calendarSummary": cal_record.get("calendarSummary", ""),
        "calendarDescription": cal_record.get("calendarDescription", ""),
        "calendarLocation": cal_record.get("calendarLocation", ""),
        "calendarUid": cal_record.get("calendarUid", ""),
        "calendarCreatedAt": cal_record.get("calendarCreatedAt", ""),
        "calendarModifiedAt": cal_record.get("calendarModifiedAt", ""),
        "assignmentDescription": ic_record.get("assignmentDescription")
        or cal_record.get("assignmentDescription", ""),
    }


def merge_records(
    ic_records: list[dict[str, Any]],
    cal_records: list[dict[str, Any]],
    overrides: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    store = overrides if overrides is not None else load_overrides()
    alias_index = build_title_alias_index(store)
    merged: list[dict[str, Any]] = []
    used_calendar: set[int] = set()
    used_ic: set[int] = set()
    course_context = build_course_context(ic_records)

    # 1) Forced one-off pair links.
    for link in store.get("pairLinks") or []:
        if not isinstance(link, dict):
            continue
        link_student = normalize_text(link.get("student"))
        ic_key = normalize_text(link.get("icKey"))
        uid = normalize_text(link.get("calendarUid"))
        if not ic_key or not uid:
            continue
        ic_index = None
        cal_index = None
        for index, ic_record in enumerate(ic_records):
            if index in used_ic:
                continue
            student = normalize_text(ic_record.get("student"))
            if link_student and student and not names_match(link_student, student):
                continue
            if ic_sighting_key(student, ic_record) == ic_key:
                ic_index = index
                break
        for index, cal_record in enumerate(cal_records):
            if index in used_calendar:
                continue
            if normalize_text(cal_record.get("calendarUid")) == uid:
                cal_index = index
                break
        if ic_index is None or cal_index is None:
            continue
        used_ic.add(ic_index)
        used_calendar.add(cal_index)
        merged.append(_merge_ic_calendar_pair(ic_records[ic_index], cal_records[cal_index]))

    # 2) Automatic / alias-assisted merge.
    for ic_index, ic_record in enumerate(ic_records):
        if ic_index in used_ic:
            continue
        best_index: int | None = None
        best_score = -1
        for index, cal_record in enumerate(cal_records):
            if index in used_calendar:
                continue
            score = candidate_score(ic_record, cal_record, alias_index)
            if score > best_score:
                best_index = index
                best_score = score

        if best_index is None:
            merged.append({**ic_record, "source": "ic"})
            continue

        used_ic.add(ic_index)
        used_calendar.add(best_index)
        merged.append(_merge_ic_calendar_pair(ic_record, cal_records[best_index]))

    for index, cal_record in enumerate(cal_records):
        if index in used_calendar:
            continue
        enriched = apply_course_inference({**cal_record, "source": "calendar"}, course_context)
        merged.append(enriched)

    merged = apply_item_overrides(merged, store)

    merged.sort(
        key=lambda item: (
            item.get("bestDueDate") or "9999-12-31",
            keyify(item.get("subject", "")),
            keyify(item.get("assignmentTitle", "")),
        )
    )
    return merged


def is_extra_credit_grade(value: Any) -> bool:
    """True for Infinite Campus extra-credit scores like 5/0 (points earned, zero possible)."""
    text = normalize_text(value)
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*/\s*0(?:\s*\([^)]*\))?", text)
    if not match:
        return False
    try:
        return float(match.group(1)) > 0
    except ValueError:
        return False


def repair_extra_credit_grade(assignment: dict[str, Any], grade: str) -> str:
    """Normalize zero-total IC scores to earned/0 so badges can treat them as extra credit."""
    if is_extra_credit_grade(grade):
        return grade
    total_raw = assignment.get("totalPoints")
    earned_raw = assignment.get("scorePoints")
    if total_raw in (None, "") or earned_raw in (None, ""):
        return grade
    try:
        total = float(total_raw)
        earned = float(earned_raw)
    except (TypeError, ValueError):
        return grade
    if total == 0 and earned > 0:
        return f"{earned:g}/0"
    return grade


def parse_grade_percent(value: Any) -> float | None:
    text = normalize_text(value)
    if not text:
        return None
    if is_extra_credit_grade(text):
        return None
    pct = re.search(r"\((\d+(?:\.\d+)?)%\)", text)
    if pct:
        return float(pct.group(1))
    ratio = re.fullmatch(r"(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", text)
    if ratio:
        earned = float(ratio.group(1))
        possible = float(ratio.group(2))
        if possible > 0:
            return (earned / possible) * 100.0
    # Bare numbers are only treated as percents when marked with %.
    # Otherwise "5" from an extra-credit score would look like 5% (F).
    bare = re.fullmatch(r"(\d+(?:\.\d+)?)%", text)
    if bare:
        number = float(bare.group(1))
        if number <= 100:
            return number
    return None


def letter_from_percent(percent: float) -> str:
    if percent >= 90:
        return "A"
    if percent >= 80:
        return "B"
    if percent >= 70:
        return "C"
    if percent >= 60:
        return "D"
    return "F"


def normalize_letter_grade(value: Any) -> str | None:
    text = normalize_text(value).upper()
    match = re.fullmatch(r"([ABCDF])([+-])?", text)
    if not match:
        return None
    return match.group(1)


def classify_grade(value: Any) -> dict[str, Any]:
    """Map a raw score/letter into a display letter and color band.

    Scale:
    - A >= 90
    - B 80-89
    - C 70-79
    - D 60-69
    - F < 60

    Color bands: A/B green, C/D yellow, F red.
    """
    raw = normalize_text(value)
    if not raw:
        return {
            "raw": "",
            "letter": "",
            "band": "none",
            "percent": None,
            "label": "No grade yet",
        }

    if is_extra_credit_grade(raw):
        return {
            "raw": raw,
            "letter": "EC",
            "band": "good",
            "percent": None,
            "label": raw,
        }

    letter = normalize_letter_grade(raw)
    percent = parse_grade_percent(raw)
    if letter is None and percent is not None:
        letter = letter_from_percent(percent)
    if letter is None:
        return {
            "raw": raw,
            "letter": "",
            "band": "unknown",
            "percent": percent,
            "label": raw,
        }

    if letter in {"A", "B"}:
        band = "good"
    elif letter in {"C", "D"}:
        band = "warn"
    else:
        band = "bad"

    if raw.upper() == letter or re.fullmatch(r"[ABCDF][+-]?", raw.upper()):
        detail = letter
    else:
        detail = raw

    return {
        "raw": raw,
        "letter": letter,
        "band": band,
        "percent": percent,
        "label": detail,
    }


def format_grade_badge_html(value: Any) -> str:
    info = classify_grade(value)
    if not info["raw"]:
        return '<span class="badge no-grade">No grade yet</span>'
    band = info["band"]
    letter = html.escape(info["letter"] or "?")
    detail = html.escape(info["label"])
    if detail.upper() == letter:
        body = f'<span class="grade-letter">{letter}</span>'
    else:
        body = f'<span class="grade-letter">{letter}</span> {detail}'
    return (
        f'<span class="badge grade-band-{html.escape(band)}" title="{html.escape(info["raw"])}">'
        f"{body}"
        f"</span>"
    )


def annotate_completion(record: dict[str, Any]) -> dict[str, Any]:
    item = dict(record)
    status = str(item.get("status", "")).lower()
    if item.get("missing") or status == "missing":
        item["completion"] = "missing"
        item["missing"] = True
    elif item.get("grade") or status in {"graded", "score", "complete", "completed"}:
        item["completion"] = "graded"
        item["missing"] = False
    else:
        item["completion"] = item.get("completion") or "assigned"
        item["missing"] = False
    return item


def build_course_scorecards(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    courses: dict[str, dict[str, Any]] = {}
    for record in records:
        subject = normalize_text(record.get("subject"))
        if not subject or subject.lower() == "unknown":
            # Calendar rows without an inferred class stay out of scorecards.
            continue
        key = subject.lower()
        card = courses.setdefault(
            key,
            {
                "subject": subject,
                "teacher": normalize_text(record.get("teacher")),
                "overallGrade": normalize_text(record.get("overallGrade")),
                "overallGradeLetter": "",
                "overallGradeBand": "none",
                "assigned": 0,
                "graded": 0,
                "missing": 0,
                "total": 0,
            },
        )
        if not card.get("teacher") and record.get("teacher"):
            card["teacher"] = normalize_text(record.get("teacher"))
        if not card.get("overallGrade") and record.get("overallGrade"):
            card["overallGrade"] = normalize_text(record.get("overallGrade"))
        title = normalize_text(record.get("assignmentTitle"))
        if title.endswith("current grade"):
            if record.get("grade") and not card.get("overallGrade"):
                card["overallGrade"] = normalize_text(record.get("grade"))
            continue
        card["total"] += 1
        completion = record.get("completion") or "assigned"
        if completion == "missing":
            card["missing"] += 1
        elif completion == "graded":
            card["graded"] += 1
        else:
            card["assigned"] += 1

    for card in courses.values():
        if card.get("overallGrade"):
            overall_info = classify_grade(card["overallGrade"])
            card["overallGradeLetter"] = overall_info["letter"]
            card["overallGradeBand"] = overall_info["band"]
    return sorted(courses.values(), key=lambda item: item.get("subject", "").lower())


def empty_scrape_diff() -> dict[str, Any]:
    return {
        "comparedTo": "",
        "hasBaseline": False,
        "newCount": 0,
        "updatedCount": 0,
        "unchangedCount": 0,
        "removedCount": 0,
        "new": [],
        "updated": [],
        "removed": [],
        "visibleForHours": CHANGE_VISIBLE_HOURS,
    }


def build_summary(
    records: list[dict[str, Any]],
    lookahead_days: int,
    scrape_diff: dict[str, Any] | None = None,
) -> dict[str, Any]:
    today = dt.date.today()
    horizon = today + dt.timedelta(days=lookahead_days)
    upcoming: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    calendar_only: list[dict[str, Any]] = []
    ic_only: list[dict[str, Any]] = []
    annotated: list[dict[str, Any]] = []

    for record in records:
        item = annotate_completion(record)
        if not normalize_text(item.get("itemKind")):
            item["itemKind"] = "graded_work"
        if not normalize_text(item.get("overrideKey")):
            item["overrideKey"] = override_row_key(item)
        annotated.append(item)
        is_info = normalize_text(item.get("itemKind")).lower() == "informational"
        if not is_info and (item.get("missing") or item.get("completion") == "missing"):
            missing.append(item)

        if item.get("source") == "calendar":
            calendar_only.append(item)
        elif item.get("source") == "ic":
            ic_only.append(item)

        due = item.get("bestDueDate")
        if due and not is_info:
            try:
                due_date = dt.date.fromisoformat(due)
            except ValueError:
                continue
            if today <= due_date <= horizon:
                upcoming.append(item)

    teachers = sorted(
        {
            normalize_text(item.get("teacher"))
            for item in annotated
            if normalize_text(item.get("teacher"))
        }
    )
    subjects = sorted(
        {
            normalize_text(item.get("subject"))
            for item in annotated
            if normalize_text(item.get("subject"))
        }
    )
    # Keep blanks filterable so parents can group unassigned calendar/IC rows.
    if any(not normalize_text(item.get("teacher")) for item in annotated):
        teachers = ["Unknown", *teachers]
    if any(not normalize_text(item.get("subject")) for item in annotated):
        subjects = ["Unknown", *subjects]
    changes = sorted(
        {
            normalize_text(item.get("change"))
            for item in annotated
            if normalize_text(item.get("change"))
        }
    )
    kinds = sorted(
        {
            normalize_text(item.get("itemKind")) or "graded_work"
            for item in annotated
        }
    )

    def sort_key_newest(item: dict[str, Any]) -> tuple:
        return (
            item.get("bestDueDate") or "",
            normalize_text(item.get("assignmentTitle")).lower(),
        )

    # New/updated first, then newest due dates within each group.
    grouped: list[dict[str, Any]] = []
    for rank in (0, 1, 2):
        chunk = [
            item
            for item in annotated
            if (0 if item.get("change") == "new" else 1 if item.get("change") == "updated" else 2) == rank
        ]
        chunk.sort(key=sort_key_newest, reverse=True)
        grouped.extend(chunk)
    annotated = grouped

    for bucket in (upcoming, missing, calendar_only, ic_only):
        bucket.sort(key=sort_key_newest, reverse=True)

    return {
        "today": today.isoformat(),
        "lookaheadDays": lookahead_days,
        "upcoming": upcoming,
        "missing": missing,
        "calendarOnly": calendar_only,
        "icOnly": ic_only,
        "all": annotated,
        "courses": build_course_scorecards(
            [item for item in annotated if normalize_text(item.get("itemKind")).lower() != "informational"]
        ),
        "leadTime": build_lead_time_analysis(
            [item for item in annotated if normalize_text(item.get("itemKind")).lower() != "informational"]
        ),
        "scrapeDiff": scrape_diff or empty_scrape_diff(),
        "filters": {
            "teachers": teachers,
            "subjects": subjects,
            "sources": sorted(
                {normalize_text(item.get("source")) for item in annotated if item.get("source")}
            ),
            "changes": changes,
            "kinds": kinds,
        },
        "linkCandidates": {
            "ic": [
                {
                    "overrideKey": item.get("overrideKey") or override_row_key(item),
                    "icKey": ic_sighting_key(normalize_text(item.get("student")), item),
                    "title": normalize_text(item.get("assignmentTitle")),
                    "subject": normalize_text(item.get("subject")),
                    "due": date_only(item.get("bestDueDate") or item.get("dueDateFromIC")),
                }
                for item in annotated
                if normalize_text(item.get("source")).lower() == "ic"
            ],
            "calendar": [
                {
                    "overrideKey": item.get("overrideKey") or override_row_key(item),
                    "calendarUid": normalize_text(item.get("calendarUid")),
                    "title": normalize_text(item.get("assignmentTitle")),
                    "subject": normalize_text(item.get("subject")),
                    "due": date_only(item.get("bestDueDate") or item.get("dueDateFromCalendar")),
                }
                for item in annotated
                if normalize_text(item.get("source")).lower() == "calendar"
                and normalize_text(item.get("calendarUid"))
            ],
        },
    }


def write_json_snapshot(payload: dict[str, Any]) -> tuple[Path, Path]:
    stamp = timestamp_slug()
    dated_path = NORMALIZED_DIR / f"merged-{stamp}.json"
    latest_path = NORMALIZED_DIR / "latest-merged.json"
    text = json.dumps(payload, indent=2, ensure_ascii=True)
    dated_path.write_text(text + "\n", encoding="utf-8")
    latest_path.write_text(text + "\n", encoding="utf-8")
    return dated_path, latest_path


def render_record_markdown(record: dict[str, Any]) -> str:
    due = record.get("bestDueDate") or "n/a"
    grade = record.get("grade") or "n/a"
    status = record.get("status") or "n/a"
    subject = record.get("subject") or "n/a"
    teacher = record.get("teacher") or "n/a"
    return (
        f"- **{record.get('assignmentTitle', 'Untitled')}**"
        f" | subject: {subject}"
        f" | teacher: {teacher}"
        f" | due: {due}"
        f" | grade: {grade}"
        f" | status: {status}"
        f" | source: {record.get('source', 'n/a')}"
    )


def write_markdown_note(students: list[dict[str, Any]]) -> tuple[Path, Path]:
    generated_at = dt.datetime.now().astimezone().isoformat()
    lines = [
        f"# Grade Tracker Run - {generated_at}",
        "",
        f"- Students: {', '.join(item.get('student', '') for item in students)}",
        "",
    ]
    for item in students:
        summary = item.get("summary", {})
        lines.extend(
            [
                f"## {item.get('student', 'Student')}",
                "",
                f"- Upcoming assignments: {len(summary.get('upcoming', []))}",
                f"- Missing assignments: {len(summary.get('missing', []))}",
                f"- Calendar-only assignments: {len(summary.get('calendarOnly', []))}",
                f"- Infinite Campus-only assignments: {len(summary.get('icOnly', []))}",
                "",
                "### Upcoming Assignments",
            ]
        )
        if summary.get("upcoming"):
            lines.extend(render_record_markdown(row) for row in summary["upcoming"])
        else:
            lines.append("- None")

        lines.extend(["", "### Missing Assignments"])
        if summary.get("missing"):
            lines.extend(render_record_markdown(row) for row in summary["missing"])
        else:
            lines.append("- None")
        lines.append("")

    stamp = timestamp_slug()
    dated_path = NOTES_DIR / f"note-{stamp}.md"
    latest_path = NOTES_DIR / "latest.md"
    content = "\n".join(lines) + "\n"
    dated_path.write_text(content, encoding="utf-8")
    latest_path.write_text(content, encoding="utf-8")
    return dated_path, latest_path


def render_record_html(record: dict[str, Any]) -> str:
    title = html.escape(record.get("assignmentTitle", "Untitled"))
    subject = html.escape(record.get("subject", "") or "Unknown subject")
    teacher = html.escape(record.get("teacher", "") or "Unknown teacher")
    due = html.escape(record.get("bestDueDate", "") or "No due date")
    grade = html.escape(record.get("grade", "") or "No grade")
    status = html.escape(record.get("status", "") or "Unknown")
    source = html.escape(record.get("source", "") or "Unknown")
    description = format_rich_text_html(
        record.get("assignmentDescription", "") or record.get("calendarDescription", "") or ""
    )
    notes = format_rich_text_html(record.get("notes", "") or "")
    return (
        "<article class=\"assignment\">"
        f"<h3>{title}</h3>"
        f"<p><strong>Subject:</strong> {subject}</p>"
        f"<p><strong>Teacher:</strong> {teacher}</p>"
        f"<p><strong>Due:</strong> {due}</p>"
        f"<p><strong>Grade:</strong> {grade}</p>"
        f"<p><strong>Status:</strong> {status}</p>"
        f"<p><strong>Source:</strong> {source}</p>"
        f"{description}"
        f"{notes}"
        "</article>"
    )


def section_html(title: str, items: list[dict[str, Any]]) -> str:
    if not items:
        body = "<p>No assignments in this section.</p>"
    else:
        body = "".join(render_record_html(item) for item in items)
    return f"<section><h2>{html.escape(title)}</h2>{body}</section>"


def write_dashboard(students: list[dict[str, Any]], generated_at: str) -> Path:
    tabs = []
    panels = []
    for index, item in enumerate(students):
        name = item.get("student", f"Student {index + 1}")
        slug = student_slug(name)
        active = " active" if index == 0 else ""
        summary = item.get("summary", {})
        tabs.append(
            f'<button class="tab{active}" data-tab="{html.escape(slug)}" type="button">{html.escape(name)}</button>'
        )
        panels.append(
            f'<div class="tab-panel{active}" id="panel-{html.escape(slug)}">'
            f'<div class="meta"><p><strong>Upcoming:</strong> {len(summary.get("upcoming", []))}</p>'
            f'<p><strong>Missing:</strong> {len(summary.get("missing", []))}</p></div>'
            f'{section_html("Upcoming Assignments", summary.get("upcoming", []))}'
            f'{section_html("Missing Assignments", summary.get("missing", []))}'
            f'{section_html("Assignments Present Only In Schoology", summary.get("calendarOnly", []))}'
            f'{section_html("Assignments Present Only In Infinite Campus", summary.get("icOnly", []))}'
            f'{section_html("All Assignments", summary.get("all", []))}'
            "</div>"
        )

    document = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Infinite Campus Grade Tracker</title>
  <style>
    body {{ font-family: Arial, sans-serif; margin: 0; background: #f6f7fb; color: #1f2937; }}
    header {{ background: #1d4ed8; color: white; padding: 24px; }}
    .tabs {{ display: flex; gap: 8px; flex-wrap: wrap; margin-top: 16px; }}
    .tab {{ border: 0; background: rgba(255,255,255,0.2); color: white; padding: 10px 14px; border-radius: 999px; cursor: pointer; font-weight: 600; }}
    .tab.active {{ background: white; color: #1d4ed8; }}
    main {{ padding: 24px; display: grid; gap: 24px; }}
    .tab-panel {{ display: none; gap: 24px; }}
    .tab-panel.active {{ display: grid; }}
    section {{ background: white; border-radius: 12px; padding: 20px; box-shadow: 0 2px 8px rgba(0,0,0,0.08); }}
    .assignment {{ border-top: 1px solid #e5e7eb; padding-top: 12px; margin-top: 12px; }}
    .assignment:first-of-type {{ border-top: none; padding-top: 0; margin-top: 0; }}
    .rich-text {{ color: #4b5563; margin-top: 8px; }}
    .rich-text p {{ margin: 0 0 10px; }}
    .rich-text ul {{ margin: 0 0 10px; padding-left: 1.25rem; }}
    .meta {{ display: flex; gap: 16px; flex-wrap: wrap; margin-bottom: 8px; }}
    .meta p {{ margin: 0; }}
  </style>
</head>
<body>
  <header>
    <h1>Infinite Campus Grade Tracker</h1>
    <div class="meta"><p><strong>Generated:</strong> {html.escape(generated_at)}</p><p><strong>Students:</strong> {len(students)}</p></div>
    <div class="tabs">{''.join(tabs)}</div>
  </header>
  <main>{''.join(panels)}</main>
  <script>
    document.querySelectorAll('.tab').forEach(tab => {{
      tab.addEventListener('click', () => {{
        document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
        document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
        tab.classList.add('active');
        document.getElementById('panel-' + tab.dataset.tab).classList.add('active');
      }});
    }});
  </script>
</body>
</html>
"""
    output_path = OUTPUT_DIR / "index.html"
    output_path.write_text(document, encoding="utf-8")
    return output_path


def resolve_webcal_for_student(
    config: dict[str, Any],
    student_name: str,
    override: str | None = None,
) -> str:
    configured = [item for item in config.get("students", []) if isinstance(item, dict)]
    # Global override only applies when there is a single configured child.
    if override and len(configured) <= 1:
        return override.strip()
    for item in configured:
        if names_match(str(item.get("name") or ""), student_name):
            return str(item.get("schoology_webcal_url") or "").strip()
    if len(configured) <= 1:
        return str(config.get("schoology_webcal_url") or "").strip()
    return ""


def run_pipeline(webcal_url: str | None = None, *, run_id: int | None = None) -> dict[str, Any]:
    ensure_dirs()
    config = load_config()

    ic_capture = load_latest_infinite_campus_capture() or {
        "student": config.get("student_name", ""),
        "students": [{"student": config.get("student_name", ""), "courses": []}],
        "courses": [],
    }
    capture_students = iter_capture_students(ic_capture)
    if not capture_students:
        capture_students = [{"student": config.get("student_name", "Student Name"), "courses": []}]

    if webcal_url and len(capture_students) <= 1:
        config = save_config({"schoology_webcal_url": webcal_url.strip()})

    calendar_cache: dict[str, list[dict[str, Any]]] = {}
    schoology_dated = None
    schoology_latest = None
    student_results: list[dict[str, Any]] = []

    # Seed first-seen history once from dated snapshots; do not re-inflate counts every merge.
    ensure_sightings_bootstrapped()
    observed_at = dt.datetime.now().astimezone().isoformat()
    ic_observed_at = normalize_text(ic_capture.get("capturedAt")) or observed_at

    previous_path = NORMALIZED_DIR / "latest-merged.json"
    previous_payload: dict[str, Any] | None = None
    if previous_path.exists():
        try:
            previous_payload = json.loads(previous_path.read_text(encoding="utf-8"))
        except Exception:
            previous_payload = None

    observed_dt = parse_timestamp(observed_at) or dt.datetime.now().astimezone()
    change_marks = load_change_marks(observed_dt)

    for student_block in capture_students:
        student_name = student_block.get("student") or "Student Name"
        calendar_url = resolve_webcal_for_student(config, student_name, webcal_url)
        cal_records: list[dict[str, Any]] = []
        if calendar_url:
            if calendar_url not in calendar_cache:
                dated, latest = fetch_schoology_ics(calendar_url, student_name=student_name)
                schoology_dated, schoology_latest = dated, latest
                events = parse_ics_events(latest.read_text(encoding="utf-8"))
                calendar_cache[calendar_url] = normalize_schoology_events(events)
            cal_records = calendar_cache[calendar_url]

        ic_records = normalize_ic_capture(
            {
                "capturedAt": ic_capture.get("capturedAt"),
                "sourceUrl": ic_capture.get("sourceUrl"),
                "students": [student_block],
            },
            student_name=student_name,
        )
        student_cal_records = [{**record, "student": student_name} for record in cal_records]
        overrides = load_overrides()
        merged_records = merge_records(ic_records, student_cal_records, overrides=overrides)
        annotated_records = annotate_records_with_sightings(
            merged_records,
            observed_at=observed_at,
            ic_observed_at=ic_observed_at,
        )
        # Limit previous snapshot comparison to this student when possible.
        previous_for_student = previous_payload
        if previous_payload and isinstance(previous_payload.get("students"), list):
            matched_prev = [
                block
                for block in previous_payload.get("students", [])
                if names_match(str((block or {}).get("student") or ""), student_name)
            ]
            if matched_prev:
                previous_for_student = {
                    "generatedAt": previous_payload.get("generatedAt", ""),
                    "students": matched_prev,
                }
        diffed_records, scrape_diff = annotate_records_with_scrape_diff(
            annotated_records,
            previous_for_student,
        )
        diffed_records = apply_sticky_change_marks(
            diffed_records,
            change_marks,
            now=observed_dt,
        )
        scrape_diff = recount_retained_changes(diffed_records, scrape_diff)
        summary = build_summary(
            diffed_records,
            int(config.get("lookahead_days", 21)),
            scrape_diff=scrape_diff,
        )
        student_results.append(
            {
                "student": student_name,
                "personID": student_block.get("personID", ""),
                "summary": summary,
            }
        )

    save_change_marks(prune_change_marks(change_marks, observed_dt))

    generated_at = observed_at
    combined_diff = empty_scrape_diff()
    combined_diff["comparedTo"] = normalize_text((previous_payload or {}).get("generatedAt"))
    combined_diff["hasBaseline"] = any(
        (item.get("summary") or {}).get("scrapeDiff", {}).get("hasBaseline") for item in student_results
    )
    for item in student_results:
        diff = (item.get("summary") or {}).get("scrapeDiff") or {}
        combined_diff["newCount"] += int(diff.get("newCount") or 0)
        combined_diff["updatedCount"] += int(diff.get("updatedCount") or 0)
        combined_diff["unchangedCount"] += int(diff.get("unchangedCount") or 0)
        combined_diff["removedCount"] += int(diff.get("removedCount") or 0)
        combined_diff["new"].extend(diff.get("new") or [])
        combined_diff["updated"].extend(diff.get("updated") or [])
        combined_diff["removed"].extend(diff.get("removed") or [])

    payload = {
        "generatedAt": generated_at,
        "student": student_results[0]["student"] if student_results else config.get("student_name", ""),
        "students": student_results,
        "summary": student_results[0]["summary"] if student_results else build_summary([], 21),
        "meta": {
            "leadTime": (student_results[0]["summary"].get("leadTime") if student_results else build_lead_time_analysis([])),
            "scrapeDiff": combined_diff,
            "sightingsPath": str(SIGHTINGS_PATH),
            "overridesPath": str(OVERRIDES_PATH),
        },
    }

    json_dated, json_latest = write_json_snapshot(payload)
    ensure_dirs()
    (META_DIR / "latest-diff.json").write_text(
        json.dumps(combined_diff, indent=2, ensure_ascii=True) + "\n",
        encoding="utf-8",
    )
    note_dated, note_latest = write_markdown_note(student_results)
    dashboard_path = write_dashboard(student_results, generated_at)

    try:
        from storage import get_store

        get_store().save_snapshot(payload, diff=combined_diff, run_id=run_id)
    except Exception as exc:
        print(f"[storage] Warning: failed to persist snapshot to SQLite: {exc}", flush=True)

    try:
        import ai_insights

        if ai_insights.is_configured():
            ai_insights.generate_insights_for_snapshot(payload, run_id=run_id)
    except Exception as exc:
        print(f"[ai] Warning: failed to generate AI insights: {exc}", flush=True)

    total_all = sum(len(item["summary"].get("all", [])) for item in student_results)
    total_upcoming = sum(len(item["summary"].get("upcoming", [])) for item in student_results)
    total_missing = sum(len(item["summary"].get("missing", [])) for item in student_results)

    return {
        "schoologySnapshot": str(schoology_dated) if schoology_dated else "",
        "schoologyLatest": str(schoology_latest) if schoology_latest else "",
        "mergedSnapshot": str(json_dated),
        "mergedLatest": str(json_latest),
        "noteSnapshot": str(note_dated),
        "noteLatest": str(note_latest),
        "dashboard": str(dashboard_path),
        "studentCount": len(student_results),
        "students": [item["student"] for item in student_results],
        "assignmentCount": total_all,
        "upcomingCount": total_upcoming,
        "missingCount": total_missing,
        "newCount": combined_diff["newCount"],
        "updatedCount": combined_diff["updatedCount"],
        "removedCount": combined_diff["removedCount"],
    }
