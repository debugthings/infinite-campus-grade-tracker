# Reference (Agent / Technical)

## Project layout

- App / repo root: this project folder
- Canonical skill: `.agents/skills/infinite-campus-grade-tracker/`
- Always-on brief: `AGENTS.md`
- Dashboard: `app.py` + `templates/dashboard.html` + `templates/help.html`
- Capture: `ic_capture.py`, selectors in `ic_selectors.json`
- Progress: `job_progress.py`
- Merge/ICS/meta: `trackerlib.py`
- Windows: `setup.bat`, `start.bat`
- Config: `config.json` (from `config.example.json`)
- Exported session cookies: `data/meta/ic-session.json` (tried first; no Playwright)
- Persistent browser login fallback: `browser_profile/`

## Parent-facing URLs

- Dashboard: http://127.0.0.1:5055
- Help: http://127.0.0.1:5055/help
- Find Schoology webcal: Schoology calendar → feed/export → copy webcal/ICS URL

## End-to-end flow

1. `setup.bat` once.
2. `start.bat` → open dashboard.
3. **Capture Infinite Campus** (progress bar via `/api/progress`).
4. Save Schoology webcal/ICS URL per child.
5. **Refresh Calendar + Merge**.
6. Re-capture when grades change; refresh for calendar-only updates.

## Webcal rules

- Not stored in the skill.
- After IC scrape: `config.json` → `students[].schoology_webcal_url`.
- Single-child only may use global `schoology_webcal_url`.
- API: `POST /api/config/webcal` with `{"student":"...","webcal_url":"..."}`.
- List gaps: `GET /api/students`.

## HTTP API

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/` | Dashboard |
| GET | `/help` | Help / badge legend |
| GET | `/api/status` | Summary + `missingWebcal` |
| GET | `/api/students` | Students + calendar status |
| GET | `/api/progress` | Live capture/refresh progress |
| GET | `/api/meta` | Lead-time analysis |
| POST | `/api/config/webcal` | Save/clear one child's calendar |
| GET/POST | `/api/config/scheduler` | Read or save the automatic refresh schedule |
| GET | `/api/scheduler/status` | Schedule plus next/last run |
| POST | `/api/refresh` | Fetch ICS + merge |
| POST | `/api/capture` | Playwright IC capture + merge |

Bind: `127.0.0.1:5055` (Flask `threaded=True` so progress can poll during capture)

## Capture notes (API-first)

Order of operations:

1. Load `data/meta/ic-session.json` (must include `JSESSIONID`) and call the portal APIs over HTTP.
2. If that works → `captureMethod: api-session` (Chromium never starts).
3. Otherwise open Playwright + `browser_profile/`, wait for portal login, then the same APIs (`captureMethod: api`) and re-export cookies.
4. DOM scrape inside `iframe#main-workspace` only if APIs fail after browser login (`captureMethod: dom`).

API calls once authenticated:

1. `GET /campus/api/portal/students`
2. Per child: `GET /campus/api/portal/assignment/listView?personID=`
3. Per child: `GET /campus/resources/portal/grades?personID=`

That is typically a handful of bulk calls (for two children ≈ 5), **not** one call per assignment. `listView` can return 200+ assignments in a single JSON payload.

Useful fields from listView:
- `assignedDate` → created/start (`icAssignedAt`)
- `dueDate` → due/end
- `scoreModifiedDate` → graded (`icGradedAt`)
- score / missing / late / courseName / sectionID

Artifacts:
- `data/raw/infinite-campus/ic-*.json`
- `data/raw/infinite-campus/debug/api-*.json`
- optional DOM HTML/PNG on fallback

Preserves existing per-child webcal URLs when rewriting `config.json` students.
Ignores `ic-demo-sample.json` when loading latest capture (sanitized sample lives in `samples/`).
Do not commit `config.json`, `data/`, `output/`, `browser_profile/`, or `*.har` (PII / cookies / feed tokens).

If a child returns empty courses: check grades payload for `gradesEnabled` / `assignmentsEnabled` false (common for some elementary portals).

## Merge / subjects

- Match IC ↔ Schoology primarily by normalized title, then dates/subject.
- Calendar-only rows with empty CATEGORIES are inferred from IC course context.
- Scorecards omit blank/Unknown subjects.

## Lead-time meta analysis

- History: `data/meta/assignment-sightings.json`
- IC: prefer `assignedDate` for first appearance; graded time is `scoreModifiedDate`
- WebCal ICS fields seen locally: SUMMARY, DESCRIPTION, DTSTART, DTEND, UID, URL, feed-wide DTSTAMP — typically no CREATED/LAST-MODIFIED. Event profile URLs require SSO.
- `calendarImportedAt` / Imported · WebCal = download history only; never used for lead/notice.
- Lead days = due − authentic appearance. IC uses assignedDate. WebCal contributes only when CREATED is present.

## Display prefs (`config.json` → `ui`)

- `hidePatterns`: hide Patterns & grading process charts on the dashboard.
- `showInformationalByDefault`: check “Show info / agendas” on load.
- Settings page + `GET/POST /api/config/ui`.

## Refresh schedule (`config.json` → `scheduler`)

- Edited on Settings → Automatic refresh (`GET/POST /api/config/scheduler`).
- Fields: `enabled`, `times_of_day` (`HH:MM`), `jitter_minutes` (0–180), `active_weekdays` (0=Mon … 6=Sun), `school_year_start`, `school_year_end`, `holidays` (a date string or `{start, end, name}`).
- The hosted daemon re-reads the file about every 20 seconds. A changed schedule gets a new jittered next run; an unchanged schedule keeps the run it already picked.
- Status: `GET /api/scheduler/status`.

## Item overrides (`data/meta/item-overrides.json`)

- `classifiers.informationalTitles` (+ optional regex patterns) and per-row `rows[key].kind` (`informational` / `graded_work`). Seed includes `Class Agenda`. Dashboard hides informational by default (`Show info / agendas`) unless `ui.showInformationalByDefault`.
- `titleAliases`: lasting title groups for merge (`candidate_score` uses `titles_match`); edit/delete on Settings.
- `pairLinks`: forced IC key ↔ calendar UID merges; dashboard multiselect merge (one IC + one calendar) writes these and can also save an alias.
- `courseAssignments` + per-row teacher/subject for calendar clarity between IC refreshes.
- APIs: `GET/PUT /api/overrides`, `POST /api/overrides/row|alias|pair|classifiers|batch`, `DELETE /api/overrides/alias|pair` (each remeshes).
- Dashboard lead-time section; API `GET /api/meta`

## Scrape diff badges

- Compare against previous `data/normalized/latest-merged.json`
- Badges: `new`, `updated`
- Each badge stays for 24 hours (`CHANGE_VISIBLE_HOURS`), recorded in `data/meta/change-marks.json`, so a morning change is still filterable after the afternoon scrape. While the new mark is inside that window the row stays `new` even if fields also changed; update details are still listed.
- The first run after this shipped rebuilds marks from dated `merged-*.json` snapshots that are still inside the window. A snapshot that flags more than half its rows as new is skipped (that is the first filled catalog, not a day's work).
- Summary + removed list: `data/meta/latest-diff.json`. Removed rows are still this-scrape-only.
- First snapshot is baseline (no change badges yet)

## Progress reporting

- `job_progress.py` + `GET /api/progress`
- Capture/refresh update phase/message/percent
- Dashboard polls while jobs run; console prints `[progress] ...`

## Reset / start over

Clear:

- `data/raw/infinite-campus/` captures + `debug/`
- `data/raw/schoology/`
- `data/normalized/`
- `data/notes/`
- `data/meta/`
- `output/`

Reset `config.json` `student_name`, `students`, and webcal fields. Keep `infinite_campus_url`. Keep `browser_profile/` unless full login reset requested.

## Troubleshooting

| Symptom | Action |
|---------|--------|
| App won't open | `setup.bat`, then `start.bat` |
| Playwright/browser missing | `setup.bat` or `.venv\Scripts\python -m playwright install chromium` |
| Capture looks “too fast” | Confirm `captureMethod: api` and listView artifact size/count |
| Child discovered but no classes | Check API grades flags (`gradesEnabled` / `assignmentsEnabled`) |
| API failed / empty capture | Read `debug/api-fallback-error.json` and newest iframe debug HTML |
| Child missing calendar work | Save that child's webcal, then refresh |
| Login / browser every time | Confirm `data/meta/ic-session.json` has `JSESSIONID` after a good capture; else capture headed so Playwright can refresh it |
