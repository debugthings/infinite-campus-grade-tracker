from __future__ import annotations

import datetime as dt
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Protocol

from job_progress import begin_job, end_job, set_progress
from trackerlib import (
    DATA_DIR,
    META_DIR,
    ROOT,
    RAW_IC_DIR,
    ensure_dirs,
    is_hosted_mode,
    load_config,
    names_match,
    normalize_text,
    save_config,
    timestamp_slug,
)

BROWSER_PROFILE_DIR = DATA_DIR / "browser_profile" if is_hosted_mode() else ROOT / "browser_profile"
SELECTORS_PATH = ROOT / "ic_selectors.json"
DEBUG_DIR = RAW_IC_DIR / "debug"
SESSION_PATH = META_DIR / "ic-session.json"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

SCORE_RE = re.compile(r"^(?P<earned>\d+(?:\.\d+)?)\s*/\s*(?P<possible>\d+(?:\.\d+)?)(?:\s*\((?P<pct>\d+(?:\.\d+)?)%\))?$")
PCT_ONLY_RE = re.compile(r"^\(?\d+(?:\.\d+)?%\)?$")
LETTER_GRADE_RE = re.compile(r"^([A-F][+-]?|P|I|NG)$")
WEEKDAY_DATE_RE = re.compile(
    r"^(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\s+(\d{1,2}/\d{1,2}/\d{4})$",
    re.I,
)
NOISE_LINES = {
    "grades",
    "assignments",
    "activating this element will cause content on the page to be updated.",
    "activating these elements will cause content on the page to change.",
    "all terms",
    "settings",
    "quarter",
    "in-progress",
    "missing",
    "current term",
    "today",
    "score",
    "comments",
    "assignment",
    "no assignments.",
    "skip navigation",
}


def load_selectors() -> dict[str, Any]:
    if SELECTORS_PATH.exists():
        return json.loads(SELECTORS_PATH.read_text(encoding="utf-8"))
    return {}


def normalize_cell(text: str) -> str:
    return normalize_text(text)


def looks_like_login(url: str, page_text: str, selectors: dict[str, Any]) -> bool:
    url_l = url.lower()
    text_l = page_text.lower()
    loginish_url = any(token in url_l for token in ("login", "signin", "saml", "sso", "auth", "parents.jsp"))
    if loginish_url and ("username" in text_l or "password" in text_l or "single sign-on" in text_l):
        return True
    hits = sum(1 for hint in selectors.get("login_page_text_hints", []) if hint.lower() in text_l)
    return hits >= 2 and "grades" not in text_l


def looks_like_portal(url: str, page_text: str, selectors: dict[str, Any]) -> bool:
    url_l = url.lower()
    if "nav-wrapper" in url_l or "apps/portal/parent" in url_l:
        return True
    text_hits = sum(1 for hint in selectors.get("portal_ready_text_hints", []) if hint.lower() in page_text.lower())
    return text_hits >= 2


def save_debug_artifacts(page, stamp: str, workspace=None) -> None:
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        (DEBUG_DIR / f"page-{stamp}-shell.html").write_text(page.content(), encoding="utf-8")
    except Exception:
        pass
    try:
        page.screenshot(path=str(DEBUG_DIR / f"page-{stamp}.png"), full_page=True)
    except Exception:
        pass
    if workspace is not None:
        try:
            (DEBUG_DIR / f"page-{stamp}-iframe.html").write_text(workspace.content(), encoding="utf-8")
            (DEBUG_DIR / f"page-{stamp}-iframe-url.txt").write_text(workspace.url or "", encoding="utf-8")
            (DEBUG_DIR / f"page-{stamp}-iframe-text.txt").write_text(
                workspace.locator("body").inner_text(timeout=5000),
                encoding="utf-8",
            )
        except Exception as exc:
            (DEBUG_DIR / f"page-{stamp}-iframe-error.txt").write_text(str(exc), encoding="utf-8")


def get_workspace_frame(page):
    selectors = load_selectors()
    for selector in selectors.get("workspace_frame_selectors", ["#main-workspace"]):
        try:
            handle = page.query_selector(selector)
            if handle is None:
                continue
            frame = handle.content_frame()
            if frame is not None:
                return frame
        except Exception:
            continue
    for frame in page.frames:
        url = (frame.url or "").lower()
        if "apps/portal/parent" in url or "portal/parent" in url:
            return frame
    for frame in page.frames:
        if frame != page.main_frame:
            return frame
    return None


def wait_for_workspace(page, timeout_ms: int = 45000):
    selectors = load_selectors()
    deadline = dt.datetime.now() + dt.timedelta(milliseconds=timeout_ms)
    last_error = None
    while dt.datetime.now() < deadline:
        for selector in selectors.get("workspace_frame_selectors", ["#main-workspace"]):
            try:
                page.wait_for_selector(selector, timeout=2000)
            except Exception as exc:
                last_error = exc
                continue
            frame = get_workspace_frame(page)
            if frame is None:
                continue
            try:
                text = normalize_cell(frame.locator("body").inner_text(timeout=2000))
            except Exception as exc:
                last_error = exc
                page.wait_for_timeout(1000)
                continue
            if text:
                return frame
        page.wait_for_timeout(1000)
    if last_error:
        raise RuntimeError(f"Timed out waiting for Infinite Campus workspace iframe: {last_error}")
    raise RuntimeError("Timed out waiting for Infinite Campus workspace iframe.")


def try_auto_login(page, selectors: dict[str, Any], credentials: dict[str, str]) -> bool:
    """Fill Infinite Campus login form using credentials retrieved from OpenBao."""
    username_selectors = selectors.get(
        "login_username_selectors",
        ["input#username", "input[name='username']", "input[type='text']", "input[type='email']"],
    )
    password_selectors = selectors.get(
        "login_password_selectors",
        ["input#password", "input[name='password']", "input[type='password']"],
    )
    submit_selectors = selectors.get(
        "login_submit_selectors",
        ["#signinbtn", "button[type='submit']", "input[type='submit']", "button:has-text('Log In')"],
    )

    user_input = None
    for sel in username_selectors:
        loc = page.locator(sel)
        if loc.count() > 0 and loc.first.is_visible():
            user_input = loc.first
            break

    pass_input = None
    for sel in password_selectors:
        loc = page.locator(sel)
        if loc.count() > 0 and loc.first.is_visible():
            pass_input = loc.first
            break

    if user_input is None or pass_input is None:
        return False

    user_input.fill(credentials["username"])
    pass_input.fill(credentials["password"])

    for sel in submit_selectors:
        loc = page.locator(sel)
        if loc.count() > 0 and loc.first.is_visible():
            loc.first.click()
            return True

    pass_input.press("Enter")
    return True


def wait_for_login_or_portal(
    page,
    selectors: dict[str, Any],
    timeout_seconds: int = 300,
    credentials: dict[str, str] | None = None,
) -> str:
    deadline = dt.datetime.now() + dt.timedelta(seconds=timeout_seconds)
    auto_login_attempted = False
    while dt.datetime.now() < deadline:
        try:
            url = page.url
            text = page.locator("body").inner_text(timeout=2000)
        except Exception:
            page.wait_for_timeout(1000)
            continue
        if looks_like_portal(url, text, selectors):
            try:
                wait_for_workspace(page, timeout_ms=15000)
                return "portal"
            except Exception:
                if "nav-wrapper" in url.lower():
                    return "portal"
        if looks_like_login(url, text, selectors):
            if credentials and not auto_login_attempted:
                auto_login_attempted = True
                set_progress("Submitting Infinite Campus login via OpenBao credentials…", phase="login", step=3, total=6)
                try_auto_login(page, selectors, credentials)
                page.wait_for_timeout(3000)
                continue
            page.wait_for_timeout(1500)
            continue
        page.wait_for_timeout(1000)
    return "timeout"


def click_nav_by_labels(page, labels: list[str]) -> bool:
    for label in labels:
        candidates = [
            page.get_by_role("link", name=re.compile(rf"^\s*{re.escape(label)}\s*$", re.I)),
            page.locator(f"[data-cy='nav-wrapper-tool-list-item']:has-text('{label}')"),
            page.get_by_text(re.compile(rf"^\s*{re.escape(label)}\s*$", re.I)),
        ]
        for locator in candidates:
            try:
                if locator.count() == 0:
                    continue
                locator.first.click(timeout=3000)
                page.wait_for_timeout(2000)
                return True
            except Exception:
                continue
    return False


def frame_text(frame) -> str:
    try:
        return frame.locator("body").inner_text(timeout=8000)
    except Exception:
        return ""


def extract_student_name(text: str) -> str | None:
    for line in text.splitlines():
        cleaned = normalize_cell(line)
        if cleaned.lower() in NOISE_LINES:
            continue
        if re.fullmatch(r"[A-Z][a-z]+(?:\s+[A-Z]\.)?\s+[A-Z][a-z]+", cleaned):
            return cleaned
    return None


def parse_due_date(text: str) -> str | None:
    text = normalize_cell(text)
    if not text:
        return None
    match = re.search(r"(\d{1,2}/\d{1,2}/\d{4})", text)
    if not match:
        return None
    raw = match.group(1)
    try:
        return dt.datetime.strptime(raw, "%m/%d/%Y").date().isoformat()
    except ValueError:
        return None


def parse_grades_text(text: str) -> list[dict[str, Any]]:
    lines = [normalize_cell(line) for line in text.splitlines() if normalize_cell(line)]
    courses: list[dict[str, Any]] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.lower() in NOISE_LINES or line.startswith("Term ") or line.startswith("26-"):
            index += 1
            continue
        if LETTER_GRADE_RE.fullmatch(line) or WEEKDAY_DATE_RE.match(line):
            index += 1
            continue

        # Expected block:
        # Course
        # Quarter
        # A
        # In-progress
        if index + 2 < len(lines) and lines[index + 1].lower() == "quarter" and LETTER_GRADE_RE.fullmatch(lines[index + 2]):
            subject = line
            grade = lines[index + 2]
            courses.append(
                {
                    "subject": subject,
                    "teacher": "",
                    "overallGrade": grade,
                    "assignments": [],
                }
            )
            index += 3
            if index < len(lines) and lines[index].lower() == "in-progress":
                index += 1
            continue
        index += 1
    return courses


def parse_assignments_text(text: str) -> list[dict[str, Any]]:
    lines = [normalize_cell(line) for line in text.splitlines() if normalize_cell(line)]
    assignments: list[dict[str, Any]] = []
    current_due: str | None = None
    index = 0

    while index < len(lines):
        line = lines[index]
        date_match = WEEKDAY_DATE_RE.match(line)
        if date_match:
            current_due = parse_due_date(date_match.group(2))
            index += 1
            continue

        if line.lower() != "assignment":
            index += 1
            continue

        if index + 2 >= len(lines):
            break

        title = lines[index + 1]
        subject = lines[index + 2]
        index += 3

        if title.lower() in NOISE_LINES or subject.lower() in NOISE_LINES:
            continue
        if LETTER_GRADE_RE.fullmatch(title) or SCORE_RE.fullmatch(title) or PCT_ONLY_RE.fullmatch(title):
            continue

        comments: list[str] = []
        grade = ""
        missing = False
        status = "assigned"

        while index < len(lines):
            token = lines[index]
            lower = token.lower()
            if lower == "assignment" or WEEKDAY_DATE_RE.match(token):
                break
            if lower == "missing":
                missing = True
                status = "missing"
                index += 1
                continue
            if lower == "comments":
                index += 1
                while index < len(lines):
                    nxt = lines[index]
                    nxt_l = nxt.lower()
                    if nxt_l in {"score", "assignment", "missing", "comments"} or WEEKDAY_DATE_RE.match(nxt):
                        break
                    comments.append(nxt)
                    index += 1
                continue
            if lower == "score":
                index += 1
                if index < len(lines):
                    score_line = lines[index]
                    if SCORE_RE.fullmatch(score_line) or PCT_ONLY_RE.fullmatch(score_line):
                        grade = score_line
                        status = "graded"
                        index += 1
                continue
            # Unknown marker; stop this assignment block.
            break

        assignments.append(
            {
                "title": title,
                "subject": subject,
                "description": "\n".join(comments),
                "grade": grade,
                "status": status,
                "missing": missing,
                "dueDate": current_due,
                "notes": "",
            }
        )

    return assignments


def parse_schedule_teachers(text: str, known_subjects: list[str] | None = None) -> dict[str, str]:
    """Map course/subject names to teachers from the Schedule page text."""
    lines = [normalize_cell(line) for line in text.splitlines() if normalize_cell(line)]
    known = {normalize_cell(subject).lower(): subject for subject in (known_subjects or []) if subject}
    teachers: dict[str, str] = {}

    teacher_label_re = re.compile(r"^(teacher|instructor)\s*[:\-]\s*(.+)$", re.I)
    for index, line in enumerate(lines):
        lower = line.lower()
        if lower in NOISE_LINES or lower in {"schedule", "period", "room", "day"}:
            continue

        subject = None
        if lower in known:
            subject = known[lower]
        elif re.search(r"\b(ms|grade|band|math|science|language|social|exploration|win)\b", lower):
            subject = line

        if not subject:
            continue

        # Look ahead a few lines for a teacher-looking value.
        for offset in range(1, 5):
            if index + offset >= len(lines):
                break
            candidate = lines[index + offset]
            label_match = teacher_label_re.match(candidate)
            if label_match:
                teachers[normalize_cell(subject).lower()] = label_match.group(2).strip()
                break
            cand_l = candidate.lower()
            if cand_l in NOISE_LINES or cand_l.startswith("period") or cand_l.startswith("room"):
                continue
            if LETTER_GRADE_RE.fullmatch(candidate) or SCORE_RE.fullmatch(candidate):
                continue
            if WEEKDAY_DATE_RE.match(candidate):
                continue
            if re.fullmatch(r"[A-Z][a-z]+(?:\s+[A-Z]\.)?(?:\s+[A-Z][a-z'-]+)+", candidate):
                teachers[normalize_cell(subject).lower()] = candidate
                break
            if re.fullmatch(r"(mr|mrs|ms|miss|dr)\.?\s+.+", cand_l):
                teachers[normalize_cell(subject).lower()] = candidate
                break
    return teachers


def apply_teachers_to_courses(courses: list[dict[str, Any]], teacher_map: dict[str, str]) -> list[dict[str, Any]]:
    for course in courses:
        key = normalize_cell(course.get("subject", "")).lower()
        if key in teacher_map and not course.get("teacher"):
            course["teacher"] = teacher_map[key]
    return courses


def enrich_courses_from_grade_details(page, courses: list[dict[str, Any]], stamp: str) -> list[dict[str, Any]]:
    """Click into each Grades course card for deeper notes/curriculum text."""
    selectors = load_selectors()
    click_nav_by_labels(page, selectors.get("grades_nav_labels", ["Grades"]))
    page.wait_for_timeout(2000)
    workspace = wait_for_workspace(page)

    for index, course in enumerate(courses[:12]):
        subject = course.get("subject", "")
        if not subject:
            continue
        opened = False
        for locator in [
            workspace.get_by_role("link", name=re.compile(re.escape(subject), re.I)),
            workspace.get_by_role("button", name=re.compile(re.escape(subject), re.I)),
            workspace.get_by_text(re.compile(rf"^\s*{re.escape(subject)}\s*$", re.I)),
        ]:
            try:
                if locator.count() == 0:
                    continue
                locator.first.click(timeout=2500)
                page.wait_for_timeout(1800)
                opened = True
                break
            except Exception:
                continue
        if not opened:
            continue

        workspace = get_workspace_frame(page) or workspace
        detail_text = frame_text(workspace)
        save_debug_artifacts(page, f"{stamp}-grade-detail-{index + 1}", workspace)
        # Keep a compact curriculum/notes excerpt.
        lines = [normalize_cell(line) for line in detail_text.splitlines() if normalize_cell(line)]
        useful = [
            line
            for line in lines
            if line.lower() not in NOISE_LINES
            and not LETTER_GRADE_RE.fullmatch(line)
            and line.lower() != subject.lower()
        ]
        course["details"] = "\n".join(useful[:40])
        click_nav_by_labels(page, selectors.get("grades_nav_labels", ["Grades"]))
        page.wait_for_timeout(1200)
        workspace = wait_for_workspace(page)
    return courses


def group_assignments_by_course(
    courses: list[dict[str, Any]],
    assignments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_subject: dict[str, dict[str, Any]] = {}
    for course in courses:
        key = normalize_cell(course["subject"]).lower()
        by_subject[key] = {
            "subject": course["subject"],
            "teacher": course.get("teacher", ""),
            "overallGrade": course.get("overallGrade", ""),
            "assignments": [],
        }

    for assignment in assignments:
        subject = normalize_cell(assignment.get("subject", ""))
        key = subject.lower()
        if key not in by_subject:
            by_subject[key] = {
                "subject": subject or "Unknown Course",
                "teacher": "",
                "overallGrade": "",
                "assignments": [],
            }
        by_subject[key]["assignments"].append(
            {
                "title": assignment.get("title", ""),
                "description": assignment.get("description", ""),
                "grade": assignment.get("grade", ""),
                "status": assignment.get("status", "assigned"),
                "missing": bool(assignment.get("missing")),
                "dueDate": assignment.get("dueDate"),
                "notes": assignment.get("notes", ""),
            }
        )

    return list(by_subject.values())


def build_capture_payload(students: list[dict[str, Any]], source_url: str) -> dict[str, Any]:
    primary = students[0]["student"] if students else "Student Name"
    return {
        "capturedAt": dt.datetime.now().astimezone().isoformat(),
        "sourceUrl": source_url,
        "student": primary,
        "students": students,
    }


def save_capture(payload: dict[str, Any]) -> Path:
    ensure_dirs()
    stamp = timestamp_slug()
    path = RAW_IC_DIR / f"ic-{stamp}.json"
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    return path


def current_selected_student(frame) -> dict[str, str]:
    name = ""
    person_id = ""
    try:
        label = normalize_cell(frame.locator("[data-cy='student-selector-dropdown-value']").inner_text(timeout=2000))
        name = label
    except Exception:
        pass
    try:
        src = frame.locator(".student-selector__image").first.get_attribute("src") or ""
        match = re.search(r"personID=(\d+)", src)
        if match:
            person_id = match.group(1)
    except Exception:
        pass
    if not name:
        name = extract_student_name(frame_text(frame)) or "Student Name"
    return {"student": name, "personID": person_id}


def discover_students(frame) -> list[dict[str, str]]:
    """Open the Infinite Campus student dropdown and collect every student option."""
    selectors = load_selectors()
    students: list[dict[str, str]] = []
    seen: set[str] = set()

    try:
        toggle_selector = selectors.get("student_selector_toggle", "[data-cy='student-selector-dropdown-value']")
        toggle = frame.locator(toggle_selector).first
        toggle.click(timeout=3000)
        frame.wait_for_timeout(1000)
    except Exception:
        current = current_selected_student(frame)
        return [current] if current.get("student") else []

    option_selectors = selectors.get(
        "student_option_selectors",
        [
            "#student-dropdown-container button",
            "#student-dropdown-container [role='option']",
            "[data-cy*='student-selector'] button",
            ".student-selector__list button",
            ".student-selector__list [role='option']",
            "tl-student-selector-dropdown button",
        ],
    )
    for selector in option_selectors:
        try:
            nodes = frame.locator(selector)
            count = min(nodes.count(), 20)
        except Exception:
            continue
        for index in range(count):
            try:
                node = nodes.nth(index)
                label = normalize_cell(node.inner_text(timeout=1000))
            except Exception:
                continue
            if not label or label.lower() in NOISE_LINES:
                continue
            if "selector dropdown" in label.lower():
                continue
            key = label.lower()
            if key in seen:
                continue
            seen.add(key)
            person_id = ""
            try:
                html_snippet = node.inner_html(timeout=500)
                match = re.search(r"personID=(\d+)", html_snippet or "")
                if match:
                    person_id = match.group(1)
            except Exception:
                pass
            students.append({"student": label, "personID": person_id})

    try:
        frame.locator("[data-cy='student-selector-dropdown-value']").first.click(timeout=1500)
    except Exception:
        try:
            frame.page.keyboard.press("Escape")
        except Exception:
            pass

    if not students:
        current = current_selected_student(frame)
        if current.get("student"):
            students = [current]
    return students


def select_student(frame, student_name: str) -> bool:
    current = current_selected_student(frame)
    if normalize_cell(current.get("student", "")).lower() == normalize_cell(student_name).lower():
        return True
    try:
        frame.locator("[data-cy='student-selector-dropdown-value']").first.click(timeout=3000)
        frame.wait_for_timeout(800)
    except Exception:
        return False

    candidates = [
        frame.get_by_role("button", name=re.compile(re.escape(student_name), re.I)),
        frame.get_by_role("option", name=re.compile(re.escape(student_name), re.I)),
        frame.get_by_text(re.compile(rf"^\s*{re.escape(student_name)}\s*$", re.I)),
        frame.locator(f"text={student_name}"),
    ]
    parts = [part for part in re.split(r"\s+", student_name) if len(part) > 1]
    if len(parts) >= 2:
        short = f"{parts[0]} {parts[-1]}"
        candidates.append(frame.get_by_text(re.compile(re.escape(short), re.I)))

    for locator in candidates:
        try:
            if locator.count() == 0:
                continue
            locator.first.click(timeout=2500)
            frame.wait_for_timeout(2500)
            return True
        except Exception:
            continue
    return False


def campus_origin(portal_url: str) -> str:
    match = re.match(r"^(https?://[^/]+)", portal_url.strip())
    return match.group(1) if match else ""


class ApiClient(Protocol):
    def get_json(self, url: str) -> Any: ...


def _api_headers(url: str, cookie_header: str = "") -> dict[str, str]:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Referer": f"{campus_origin(url)}/campus/apps/portal/parent/home",
        "User-Agent": DEFAULT_USER_AGENT,
    }
    if cookie_header:
        headers["Cookie"] = cookie_header
    xsrf = ""
    for part in cookie_header.split(";"):
        part = part.strip()
        if part.lower().startswith("xsrf-token="):
            xsrf = part.split("=", 1)[1]
            break
    if xsrf:
        headers["X-XSRF-TOKEN"] = xsrf
    return headers


def _parse_api_response(url: str, status: int, text: str, content_type: str = "") -> Any:
    if status in {401, 403}:
        raise RuntimeError(f"IC session unauthorized ({status}) for {url}")
    if status >= 400:
        raise RuntimeError(f"IC API {status} for {url}")
    stripped = (text or "").strip()
    if not stripped:
        return None
    lower = stripped[:200].lower()
    ctype = (content_type or "").lower()
    if "text/html" in ctype or lower.startswith("<!doctype") or "<html" in lower:
        raise RuntimeError(f"IC session expired or redirected to login for {url}")
    try:
        return json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"IC API returned non-JSON for {url}") from exc


def cookie_applies(cookie: dict[str, Any], host: str, path: str) -> bool:
    domain = str(cookie.get("domain") or "").lstrip(".").lower()
    host_l = host.lower()
    if domain and not (host_l == domain or host_l.endswith("." + domain)):
        return False
    cookie_path = str(cookie.get("path") or "/")
    if cookie_path and not path.startswith(cookie_path):
        return False
    expires = cookie.get("expires")
    if isinstance(expires, (int, float)) and expires > 0:
        if expires < dt.datetime.now(tz=dt.timezone.utc).timestamp():
            return False
    return bool(cookie.get("name"))


def cookie_header_for_url(cookies: list[dict[str, Any]], url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    path = parsed.path or "/"
    parts: list[str] = []
    for cookie in cookies:
        if not cookie_applies(cookie, host, path):
            continue
        parts.append(f"{cookie['name']}={cookie.get('value', '')}")
    return "; ".join(parts)


def load_saved_session() -> dict[str, Any] | None:
    if not SESSION_PATH.exists():
        return None
    try:
        data = json.loads(SESSION_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    cookies = data.get("cookies")
    if not isinstance(cookies, list) or not cookies:
        return None
    return data


def save_session_cookies(cookies: list[dict[str, Any]], origin: str) -> Path:
    ensure_dirs()
    SESSION_PATH.parent.mkdir(parents=True, exist_ok=True)
    slim: list[dict[str, Any]] = []
    for cookie in cookies:
        if not isinstance(cookie, dict) or not cookie.get("name"):
            continue
        slim.append(
            {
                "name": cookie.get("name"),
                "value": cookie.get("value", ""),
                "domain": cookie.get("domain", ""),
                "path": cookie.get("path", "/"),
                "expires": cookie.get("expires", -1),
                "httpOnly": bool(cookie.get("httpOnly")),
                "secure": bool(cookie.get("secure")),
                "sameSite": cookie.get("sameSite", "Lax"),
            }
        )
    payload = {
        "savedAt": dt.datetime.now().astimezone().isoformat(),
        "origin": origin,
        "cookies": slim,
        "sessionIds": {
            item["name"]: item["value"]
            for item in slim
            if item["name"] in {"JSESSIONID", "tomcat-cookie", "XSRF-TOKEN"}
        },
    }
    SESSION_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    return SESSION_PATH


def save_session_from_context(context, origin: str) -> Path | None:
    try:
        cookies = context.cookies()
    except Exception:
        return None
    host = urllib.parse.urlparse(origin).hostname or ""
    relevant = [
        cookie
        for cookie in cookies
        if cookie_applies(cookie, host, "/campus") or cookie_applies(cookie, host, "/")
    ]
    if not relevant:
        relevant = list(cookies)
    names = {str(cookie.get("name") or "") for cookie in relevant}
    # Require the Tomcat session id; otherwise later HTTP reuse will just 403.
    if "JSESSIONID" not in names or not relevant:
        return None
    return save_session_cookies(relevant, origin)


def clear_saved_session() -> None:
    try:
        if SESSION_PATH.exists():
            SESSION_PATH.unlink()
    except OSError:
        pass


class SessionHttpClient:
    """Call Infinite Campus APIs with previously saved browser cookies (no Playwright)."""

    def __init__(self, cookies: list[dict[str, Any]], origin: str):
        self.cookies = cookies
        self.origin = origin

    def get_json(self, url: str) -> Any:
        cookie_header = cookie_header_for_url(self.cookies, url)
        if not cookie_header:
            raise RuntimeError("Saved IC session has no cookies for this request")
        request = urllib.request.Request(url, headers=_api_headers(url, cookie_header), method="GET")
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                raw = response.read()
                encoding = response.headers.get_content_charset() or "utf-8"
                text = raw.decode(encoding, errors="replace")
                content_type = response.headers.get("Content-Type", "")
                return _parse_api_response(url, response.status, text, content_type)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            text = raw.decode("utf-8", errors="replace") if raw else ""
            content_type = exc.headers.get("Content-Type", "") if exc.headers else ""
            return _parse_api_response(url, exc.code, text, content_type)


class PlaywrightApiClient:
    def __init__(self, context, origin: str):
        self.context = context
        self.origin = origin

    def get_json(self, url: str) -> Any:
        response = self.context.request.get(
            url,
            headers=_api_headers(url),
            timeout=60000,
        )
        return _parse_api_response(
            url,
            response.status,
            response.text(),
            response.headers.get("content-type", ""),
        )


def save_api_artifact(stamp: str, name: str, payload: Any) -> Path:
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    path = DEBUG_DIR / f"api-{stamp}-{name}.json"
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    return path


def format_student_display_name(item: dict[str, Any]) -> str:
    first = normalize_cell(item.get("firstName", ""))
    middle = normalize_cell(item.get("middleName", ""))
    last = normalize_cell(item.get("lastName", ""))
    parts = [first]
    if middle:
        parts.append(f"{middle[0]}." if len(middle) > 1 else middle)
    if last:
        parts.append(last)
    return " ".join(p for p in parts if p) or "Student Name"


def fetch_portal_students(client: ApiClient, origin: str) -> list[dict[str, str]]:
    data = client.get_json(f"{origin}/campus/api/portal/students")
    students: list[dict[str, str]] = []
    if not isinstance(data, list):
        return students
    for item in data:
        if not isinstance(item, dict):
            continue
        person_id = str(item.get("personID") or "").strip()
        if not person_id:
            continue
        students.append(
            {
                "student": format_student_display_name(item),
                "personID": person_id,
            }
        )
    return students


def format_assignment_grade(item: dict[str, Any]) -> str:
    score_points = item.get("scorePoints")
    total_points = item.get("totalPoints")
    percentage = item.get("scorePercentage")
    score = item.get("score")
    if score_points not in (None, "") and total_points not in (None, ""):
        try:
            earned = float(score_points)
            possible = float(total_points)
            if possible > 0:
                pct = float(percentage) if percentage not in (None, "") else (earned / possible) * 100.0
                return f"{earned:g}/{possible:g}({pct:g}%)"
            # Infinite Campus extra credit often uses totalPoints=0 with a positive score (e.g. 5/0).
            if earned > 0:
                return f"{earned:g}/0"
            if earned == 0:
                return "0/0"
        except (TypeError, ValueError):
            pass
    if score not in (None, ""):
        return normalize_cell(str(score))
    if percentage not in (None, ""):
        return f"{percentage}%"
    return ""


def assignment_status_from_api(item: dict[str, Any]) -> str:
    if item.get("missing"):
        return "missing"
    if item.get("notGraded"):
        return "assigned"
    if item.get("score") not in (None, "") or item.get("scorePoints") not in (None, "") or item.get("scoreModifiedDate"):
        return "graded"
    if item.get("turnedIn"):
        return "turned-in"
    if item.get("late"):
        return "late"
    return "assigned"


def course_teacher_map_from_grades(grades_payload: Any) -> dict[str, str]:
    teachers: dict[str, str] = {}
    if not isinstance(grades_payload, list):
        return teachers
    for enrollment in grades_payload:
        for term in enrollment.get("terms") or []:
            for course in term.get("courses") or []:
                subject = normalize_cell(course.get("courseName", ""))
                teacher = normalize_cell(course.get("teacherDisplay", ""))
                if subject and teacher:
                    teachers[subject.lower()] = teacher
                    section_id = str(course.get("sectionID") or "")
                    if section_id:
                        teachers[f"section:{section_id}"] = teacher
    return teachers


def course_overall_grades_from_grades(grades_payload: Any) -> dict[str, str]:
    """Prefer the latest term's progress/score for each course/section."""
    overall: dict[str, tuple[int, str]] = {}
    if not isinstance(grades_payload, list):
        return {}
    for enrollment in grades_payload:
        for term in enrollment.get("terms") or []:
            term_seq = int(term.get("termSeq") or 0)
            for course in term.get("courses") or []:
                subject = normalize_cell(course.get("courseName", ""))
                section_id = str(course.get("sectionID") or "")
                grade = ""
                for task in course.get("gradingTasks") or []:
                    grade = normalize_cell(task.get("progressScore") or task.get("score") or "")
                    if grade:
                        break
                if not grade:
                    continue
                for key in filter(None, [subject.lower(), f"section:{section_id}" if section_id else ""]):
                    prior = overall.get(key)
                    if prior is None or term_seq >= prior[0]:
                        overall[key] = (term_seq, grade)
    return {key: value[1] for key, value in overall.items()}


def build_courses_from_assignment_api(
    assignments: list[dict[str, Any]],
    grades_payload: Any,
) -> list[dict[str, Any]]:
    teachers = course_teacher_map_from_grades(grades_payload)
    overall = course_overall_grades_from_grades(grades_payload)
    courses: dict[str, dict[str, Any]] = {}

    for item in assignments:
        if not isinstance(item, dict):
            continue
        subject = normalize_cell(item.get("courseName", "")) or "Unknown"
        section_id = str(item.get("sectionID") or "")
        key = f"section:{section_id}" if section_id else subject.lower()
        course = courses.setdefault(
            key,
            {
                "subject": subject,
                "teacher": teachers.get(f"section:{section_id}") or teachers.get(subject.lower(), ""),
                "overallGrade": overall.get(f"section:{section_id}") or overall.get(subject.lower(), ""),
                "sectionID": section_id,
                "assignments": [],
            },
        )
        if not course.get("teacher"):
            course["teacher"] = teachers.get(f"section:{section_id}") or teachers.get(subject.lower(), "")
        if not course.get("overallGrade"):
            course["overallGrade"] = overall.get(f"section:{section_id}") or overall.get(subject.lower(), "")

        title = normalize_cell(item.get("assignmentName", ""))
        if not title:
            continue
        assigned = item.get("assignedDate")
        due = item.get("dueDate")
        graded_at = item.get("scoreModifiedDate")
        released_at = item.get("releaseScoresTimeStamp")
        course["assignments"].append(
            {
                "title": title,
                "description": normalize_cell(item.get("comments") or item.get("feedback") or ""),
                "grade": format_assignment_grade(item),
                "status": assignment_status_from_api(item),
                "missing": bool(item.get("missing")),
                "late": bool(item.get("late")),
                "dueDate": due,
                "assignedDate": assigned,
                "startDate": assigned,
                "endDate": due,
                "createdAt": assigned,
                "modifiedAt": graded_at or released_at,
                "gradedAt": graded_at,
                "releasedAt": released_at,
                "objectSectionID": item.get("objectSectionID"),
                "sectionID": section_id,
                "taskID": item.get("taskID"),
                "scorePercentage": item.get("scorePercentage"),
                "totalPoints": item.get("totalPoints"),
                "scorePoints": item.get("scorePoints"),
                "turnedIn": bool(item.get("turnedIn")),
                "notGraded": bool(item.get("notGraded")),
                "notes": "",
                "raw": {
                    "assignedDate": assigned,
                    "dueDate": due,
                    "scoreModifiedDate": graded_at,
                    "releaseScoresTimeStamp": released_at,
                },
            }
        )

    # Include courses that have grades but no assignments in listView.
    if isinstance(grades_payload, list):
        for enrollment in grades_payload:
            for term in enrollment.get("terms") or []:
                for course in term.get("courses") or []:
                    subject = normalize_cell(course.get("courseName", ""))
                    section_id = str(course.get("sectionID") or "")
                    key = f"section:{section_id}" if section_id else subject.lower()
                    if key in courses or not subject:
                        continue
                    courses[key] = {
                        "subject": subject,
                        "teacher": normalize_cell(course.get("teacherDisplay", "")),
                        "overallGrade": overall.get(key) or overall.get(subject.lower(), ""),
                        "sectionID": section_id,
                        "assignments": [],
                    }

    result = sorted(courses.values(), key=lambda item: item.get("subject", "").lower())
    for course in result:
        course["assignments"].sort(key=lambda row: str(row.get("dueDate") or ""), reverse=True)
    return result


def scrape_student_via_api(
    client: ApiClient,
    origin: str,
    student_meta: dict[str, str],
    stamp: str,
    *,
    index: int = 1,
    total: int = 1,
) -> dict[str, Any]:
    person_id = str(student_meta.get("personID") or "").strip()
    student_name = student_meta.get("student") or "Student Name"
    if not person_id:
        raise RuntimeError(f"Missing personID for {student_name}")

    set_progress(
        f"Fetching assignments for {student_name} ({index}/{total})…",
        phase="api-assignments",
        step=index,
        total=total,
    )
    assignments = client.get_json(
        f"{origin}/campus/api/portal/assignment/listView?personID={person_id}",
    )
    set_progress(
        f"Fetching grades for {student_name} ({index}/{total})…",
        phase="api-grades",
        step=index,
        total=total,
    )
    grades = client.get_json(
        f"{origin}/campus/resources/portal/grades?personID={person_id}",
    )
    save_api_artifact(stamp, f"student{person_id}-listView", assignments)
    save_api_artifact(stamp, f"student{person_id}-grades", grades)

    if not isinstance(assignments, list):
        assignments = []
    courses = build_courses_from_assignment_api(assignments, grades)
    set_progress(
        f"Parsed {len(assignments)} assignments for {student_name}",
        phase="api-parse",
        step=index,
        total=total,
    )
    return {
        "student": student_name,
        "personID": person_id,
        "captureMethod": "api",
        "courses": courses,
        "api": {
            "assignmentCount": len(assignments),
            "listViewPath": f"/campus/api/portal/assignment/listView?personID={person_id}",
            "gradesPath": f"/campus/resources/portal/grades?personID={person_id}",
        },
    }


def capture_students_via_api(
    client: ApiClient,
    origin: str,
    stamp: str,
) -> list[dict[str, Any]]:
    set_progress("Discovering students via Infinite Campus API…", phase="students", step=4, total=6)
    student_options = fetch_portal_students(client, origin)
    save_api_artifact(stamp, "students", student_options)
    if not student_options:
        raise RuntimeError("portal/students returned no children")
    total_students = len(student_options)
    set_progress(
        f"Found {total_students} student(s). Pulling assignment details…",
        phase="api",
        step=4,
        total=max(6, 4 + total_students),
    )
    captured_students: list[dict[str, Any]] = []
    for index, option in enumerate(student_options):
        student_stamp = f"{stamp}-student{index + 1}"
        captured = scrape_student_via_api(
            client,
            origin,
            option,
            student_stamp,
            index=index + 1,
            total=total_students,
        )
        if captured.get("courses"):
            captured_students.append(captured)
    if not captured_students:
        raise RuntimeError("API capture returned no courses")
    return captured_students


def try_capture_with_saved_session(origin: str, stamp: str) -> list[dict[str, Any]] | None:
    session = load_saved_session()
    if not session:
        set_progress("No saved Infinite Campus session yet — browser login required.", phase="session", step=1, total=6)
        return None
    cookies = session.get("cookies") or []
    if not isinstance(cookies, list) or not cookies:
        clear_saved_session()
        return None
    names = {str(cookie.get("name") or "") for cookie in cookies}
    if "JSESSIONID" not in names:
        clear_saved_session()
        set_progress("Saved session incomplete — browser login required.", phase="session", step=1, total=6)
        return None
    set_progress("Reusing saved Infinite Campus session (no browser)…", phase="session", step=1, total=6)
    client = SessionHttpClient(cookies, origin)
    try:
        captured = capture_students_via_api(client, origin, stamp)
    except Exception as exc:
        save_api_artifact(stamp, "session-reuse-error", {"error": str(exc)})
        clear_saved_session()
        set_progress(
            f"Saved session unusable ({exc}). Opening browser…",
            phase="session-expired",
            step=1,
            total=6,
        )
        return None
    return captured


def _prior_student_config(
    existing_items: list[dict[str, Any]],
    student: dict[str, Any],
) -> dict[str, Any]:
    """Match a captured student to prior config by personID, then fuzzy name."""
    person_id = normalize_cell(student.get("personID") or "")
    if person_id:
        for item in existing_items:
            if normalize_cell(item.get("personID") or "") == person_id:
                return item
    name = student.get("student") or ""
    for item in existing_items:
        if names_match(str(item.get("name") or ""), name):
            return item
    key = normalize_cell(name).lower()
    for item in existing_items:
        if normalize_cell(item.get("name") or "").lower() == key:
            return item
    return {}


def update_config_students(config: dict[str, Any], captured_students: list[dict[str, Any]]) -> None:
    config_students = []
    existing_items = [item for item in config.get("students", []) if isinstance(item, dict)]
    for student in captured_students:
        prior = _prior_student_config(existing_items, student)
        config_students.append(
            {
                "name": student["student"],
                "personID": student.get("personID") or prior.get("personID", ""),
                "schoology_webcal_url": prior.get("schoology_webcal_url", ""),
            }
        )
    save_config(
        {
            "student_name": captured_students[0]["student"],
            "students": config_students,
        }
    )


def finalize_capture_result(
    payload: dict[str, Any],
    capture_path: Path,
    capture_method: str,
    *,
    complete_job: bool = True,
) -> dict[str, Any]:
    result = {
        "capturePath": str(capture_path),
        "captureMethod": payload.get("captureMethod", capture_method),
        "studentCount": len(payload["students"]),
        "students": [item["student"] for item in payload["students"]],
        "courseCount": sum(len(item.get("courses", [])) for item in payload["students"]),
        "assignmentCount": sum(
            len(course.get("assignments", []))
            for item in payload["students"]
            for course in item.get("courses", [])
        ),
    }
    message = (
        f"Capture complete via {result['captureMethod']}: "
        f"{result['studentCount']} student(s), {result['assignmentCount']} assignments."
    )
    if complete_job:
        end_job(message)
    else:
        # Caller still has merge work; keep the job marked running.
        set_progress(message + " Merging calendars next…", phase="merge", step=5, total=6, running=True)
    return result


def scrape_selected_student(page, stamp: str, student_meta: dict[str, str] | None = None) -> dict[str, Any]:
    selectors = load_selectors()
    click_nav_by_labels(page, selectors.get("grades_nav_labels", ["Grades"]))
    page.wait_for_timeout(2500)
    workspace = wait_for_workspace(page)
    save_debug_artifacts(page, f"{stamp}-grades", workspace)
    grades_text = frame_text(workspace)
    courses = parse_grades_text(grades_text)
    selected = student_meta or current_selected_student(workspace)
    student = selected.get("student") or extract_student_name(grades_text) or "Student Name"
    person_id = selected.get("personID", "")

    click_nav_by_labels(page, selectors.get("schedule_nav_labels", ["Schedule"]))
    page.wait_for_timeout(2500)
    workspace = wait_for_workspace(page)
    save_debug_artifacts(page, f"{stamp}-schedule", workspace)
    schedule_text = frame_text(workspace)
    teacher_map = parse_schedule_teachers(schedule_text, [course.get("subject", "") for course in courses])
    courses = apply_teachers_to_courses(courses, teacher_map)

    try:
        courses = enrich_courses_from_grade_details(page, courses, stamp)
    except Exception:
        pass

    click_nav_by_labels(page, selectors.get("assignments_nav_labels", ["Assignments"]))
    page.wait_for_timeout(3000)
    workspace = wait_for_workspace(page)
    save_debug_artifacts(page, f"{stamp}-assignments", workspace)
    assignments_text = frame_text(workspace)
    if student in {"Student Name", ""}:
        student = extract_student_name(assignments_text) or student
    assignments = parse_assignments_text(assignments_text)
    merged_courses = group_assignments_by_course(courses, assignments)
    if not merged_courses and courses:
        merged_courses = courses
    if not merged_courses and assignments:
        merged_courses = group_assignments_by_course([], assignments)
    merged_courses = apply_teachers_to_courses(merged_courses, teacher_map)

    details_by_subject = {
        normalize_cell(course.get("subject", "")).lower(): course.get("details", "")
        for course in courses
        if course.get("details")
    }
    for course in merged_courses:
        key = normalize_cell(course.get("subject", "")).lower()
        if key in details_by_subject and not course.get("details"):
            course["details"] = details_by_subject[key]

    return {
        "student": student,
        "personID": person_id,
        "courses": merged_courses,
    }


def capture_infinite_campus(
    headless: bool | None = None,
    login_timeout_seconds: int | None = None,
    *,
    complete_job: bool = True,
) -> dict[str, Any]:
    ensure_dirs()
    config = load_config()
    selectors = load_selectors()
    credentials = None
    try:
        from secrets_store import get_ic_credentials

        credentials = get_ic_credentials()
    except Exception as exc:
        if is_hosted_mode(config):
            raise RuntimeError(f"OpenBao credential lookup failed: {exc}") from exc
    portal_url = (credentials or {}).get("portal_url") or config.get("infinite_campus_url", "")
    origin = campus_origin(portal_url)
    if headless is None:
        headless = bool(config.get("playwright_headless", is_hosted_mode(config)))
    if login_timeout_seconds is None:
        login_timeout_seconds = int(config.get("login_timeout_seconds", 300))
    stamp = timestamp_slug()
    begin_job("capture", "Starting Infinite Campus capture…", total=6)

    try:
        # Prefer a previously exported session (JSESSIONID etc.) so Chromium stays closed.
        reused = try_capture_with_saved_session(origin, stamp)
        if reused is not None:
            set_progress("Saving capture snapshot…", phase="save", step=5, total=6)
            payload = build_capture_payload(reused, source_url=f"{origin}/campus/apps/portal/parent/home")
            payload["captureMethod"] = "api-session"
            capture_path = save_capture(payload)
            update_config_students(config, reused)
            return finalize_capture_result(
                payload, capture_path, "api-session", complete_job=complete_job
            )

        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError(
                "Playwright is not installed. Run setup.bat (or: pip install -r requirements.txt && playwright install chromium)."
            ) from exc

        BROWSER_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as playwright:
            set_progress("Opening Chromium with saved login profile…", phase="browser", step=1, total=6)
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(BROWSER_PROFILE_DIR),
                headless=headless,
                viewport={"width": 1400, "height": 900},
                args=["--disable-blink-features=AutomationControlled"],
            )
            page = context.pages[0] if context.pages else context.new_page()
            set_progress("Loading Infinite Campus portal…", phase="navigate", step=2, total=6)
            page.goto(portal_url, wait_until="domcontentloaded", timeout=60000)

            set_progress(
                "Waiting for login or portal (sign in if the browser asks)…",
                phase="login",
                step=3,
                total=6,
            )
            state = wait_for_login_or_portal(
                page,
                selectors,
                timeout_seconds=login_timeout_seconds,
                credentials=credentials,
            )
            if state != "portal":
                save_debug_artifacts(page, f"{stamp}-login-timeout")
                context.close()
                raise RuntimeError(
                    "Infinite Campus login did not complete in time. "
                    "Sign in in the opened browser window, then run capture again."
                )

            workspace = wait_for_workspace(page)
            save_debug_artifacts(page, f"{stamp}-portal", workspace)
            origin = campus_origin(portal_url or page.url)

            captured_students: list[dict[str, Any]] = []
            capture_method = "api"
            try:
                client = PlaywrightApiClient(context, origin)
                captured_students = capture_students_via_api(client, origin, stamp)
                # Persist JSESSIONID (+ related cookies) only after APIs accept them.
                save_session_from_context(context, origin)
            except Exception as api_exc:
                capture_method = "dom"
                save_api_artifact(stamp, "api-fallback-error", {"error": str(api_exc)})
                set_progress(
                    f"API capture unavailable ({api_exc}). Falling back to page scrape…",
                    phase="dom-fallback",
                    step=4,
                    total=6,
                )
                click_nav_by_labels(page, selectors.get("grades_nav_labels", ["Grades"]))
                page.wait_for_timeout(2000)
                workspace = wait_for_workspace(page)
                student_options = discover_students(workspace)
                if not student_options:
                    student_options = [current_selected_student(workspace)]

                total_students = max(1, len(student_options))
                for index, option in enumerate(student_options):
                    set_progress(
                        f"Scraping portal pages for {option.get('student') or 'student'} ({index + 1}/{total_students})…",
                        phase="dom-scrape",
                        step=4 + index,
                        total=max(6, 4 + total_students),
                    )
                    click_nav_by_labels(page, selectors.get("grades_nav_labels", ["Grades"]))
                    page.wait_for_timeout(1500)
                    workspace = wait_for_workspace(page)
                    selected = select_student(workspace, option["student"])
                    if not selected and index > 0:
                        continue
                    page.wait_for_timeout(1500)
                    student_stamp = f"{stamp}-student{index + 1}"
                    captured = scrape_selected_student(page, student_stamp, option)
                    if captured.get("courses"):
                        captured_students.append(captured)

                if not captured_students:
                    captured_students.append(scrape_selected_student(page, stamp))
                # DOM fallback still refreshes cookies when the portal is authenticated.
                save_session_from_context(context, origin)

            set_progress("Saving capture snapshot…", phase="save", step=5, total=6)
            payload = build_capture_payload(captured_students, source_url=page.url)
            payload["captureMethod"] = capture_method
            capture_path = save_capture(payload)
            update_config_students(config, captured_students)
            context.close()

        return finalize_capture_result(
            payload, capture_path, capture_method, complete_job=complete_job
        )
    except Exception as exc:
        end_job("Capture failed.", error=str(exc))
        raise


if __name__ == "__main__":
    result = capture_infinite_campus(headless=False)
    print(json.dumps(result, indent=2, ensure_ascii=True))
