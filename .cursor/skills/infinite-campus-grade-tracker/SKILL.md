---
name: infinite-campus-grade-tracker
description: Local Infinite Campus + Schoology grade/assignment tracker for parents. Use when the user asks to set up or install the app, get started, check grades, missing work, due dates, refresh school data, open the dashboard, add a Schoology calendar link, explain badges, lead time, scrape diffs, start over, or troubleshoot capture — for Infinite Campus, Schoology, or the grade tracker app.
disable-model-invocation: true
---

# Infinite Campus Grade Tracker

Local Windows app for parents. It captures Infinite Campus (API-first: reuse saved session cookies when possible, Playwright login only when needed), merges each child's Schoology calendar, and shows a dashboard at http://127.0.0.1:5055.

Canonical skill path in this git repo: `.agents/skills/infinite-campus-grade-tracker/`.

Prefer dashboard buttons over CLI unless something is broken. Speak in plain language. Do not ask the user to edit code or JSON unless they want that.

## Paths

- App / repo root: this project folder
- Skill: `.agents/skills/infinite-campus-grade-tracker/`
- Always-on brief: `AGENTS.md`
- Dashboard: http://127.0.0.1:5055
- Settings: http://127.0.0.1:5055/settings
- Help: http://127.0.0.1:5055/help
- Schoology webcal how-to: in Schoology calendar → feed/export → copy webcal/ICS URL

## Help me get this setup (local install)

Use this when the user says “help me get this setup”, “install it”, “first time”, or similar. Walk them through in plain language; run the scripts for them when you can.

### What you need (Windows)

1. **Python 3.11+** from https://www.python.org/downloads/
   - During install, check **Add python.exe to PATH**
2. This project folder on disk (the grade tracker repo)
3. Parent Infinite Campus login (entered only in the browser when capture asks — never saved as a password in files)
4. Optional later: each child’s Schoology calendar webcal/ICS link

### Install (one-time)

From the project folder:

1. Double-click **`setup.bat`** (or run `.\setup.ps1` in PowerShell).
2. Wait while it:
   - creates `.venv`
   - installs Python packages from `requirements.txt`
   - installs Playwright **Chromium**
   - copies `config.example.json` → `config.json` if missing
3. When it says setup is complete, continue.

If Python is missing, stop and help them install it (with PATH checked), then re-run `setup.bat`.

### Point it at your district portal

`config.json` must contain your real Infinite Campus **parent portal** URL (not the placeholder in `config.example.json`).

- Ask the parent for the URL they normally use to open Infinite Campus in a browser.
- Typical shape: `https://…/campus/portal/parents/….jsp` (exact host/path varies by district).
- Put it in `config.json` → `infinite_campus_url` (agents may edit that one field; do not paste passwords or webcal tokens into docs).

### Start the app

1. Double-click **`start.bat`** (or `.\start.ps1`).
2. Open http://127.0.0.1:5055 in a browser.
3. Leave the terminal/window open while using the dashboard.

`start.bat` runs `setup.bat` automatically if `.venv` is missing.

### First-run checklist (after install)

1. Click **Capture Infinite Campus** and sign in if Chromium opens.
2. Confirm each child appears on the dashboard.
3. Open **Settings** and paste a Schoology webcal/ICS link **per child** (never invent URLs).
4. Click **Refresh Calendar + Merge**.
5. Open **Help** anytime for badge/color meanings: http://127.0.0.1:5055/help

### Setup troubleshooting

| Problem | What to do |
|---------|------------|
| `python` not found | Reinstall Python 3.11+ with **Add to PATH**, open a new terminal, re-run `setup.bat` |
| Playwright / Chromium errors | Re-run `setup.bat`, or `.venv\Scripts\python -m playwright install chromium` |
| Dashboard won’t load | Confirm `start.bat` is still running; try http://127.0.0.1:5055 |
| Capture asks to sign in every time | Normal until a good login saves `data/meta/ic-session.json`; complete a headed login once |
| Wrong or empty school site | Fix `infinite_campus_url` in `config.json` to the district parent portal URL |

Keep `config.json`, `data/`, `output/`, and `browser_profile/` local — they are gitignored and may contain PII.

## Non-Dev Requests → What To Do

### "Set it up" / "Help me get this setup" / first time
Follow **Help me get this setup (local install)** above end-to-end. Do the scripts for them when possible, then walk Capture → Settings (per-child webcal) → Refresh.

### "Open the tracker" / "Show grades"
1. Start `start.bat` if needed.
2. Open the dashboard.
3. Summarize students, missing calendars, missing work, upcoming due dates, and new/updated badges in plain language.

### "Update Infinite Campus" / "Re-scrape"
1. Use **Capture Infinite Campus** (or `POST /api/capture`).
2. Watch the live progress bar (`GET /api/progress`). Chromium opens only if the saved session at `data/meta/ic-session.json` is missing/expired.
3. Capture is API-first and usually fast: a few bulk calls (students + per-child listView + grades), not one request per assignment. Successful browser logins re-export the session for next time (`captureMethod` may be `api-session` when no browser was needed).
4. Summarize results afterward (students, assignment counts, new/updated).

### "Refresh the calendar" / "Merge again"
1. Use **Refresh Calendar + Merge**.
2. Requires a saved webcal per child; tell missing kids to copy the Schoology calendar feed/export URL.

### "Add / fix Schoology calendar"
1. Never invent a URL.
2. Capture IC first if no students exist.
3. Ask for each child's link separately.
4. Save on **Settings** (`/settings`) or `POST /api/config/webcal` with `student` + `webcal_url`.
5. Refresh/merge.

### "What's missing / due / how is [child] doing?"
Answer from the dashboard / latest merge: missing, upcoming, low class grades, assigned/graded dates, lead-time medians, and since-last-scrape changes.

### "What do the badges / colors mean?"
Link http://127.0.0.1:5055/help.
Short version:
- Grades: A/B green, C/D yellow, F red; EC green for extra credit `n/0`
- Source: ic / calendar / merged
- Status: assigned / graded / missing
- Change: new / updated, kept for 24 hours so a later scrape the same day does not clear them
- Info / agenda: non-graded informational rows (e.g. Class Agenda); hidden unless “Show info / agendas”

### "Hide patterns" / "Hide Class Agenda" / "Merge differently named assignments" / "Assign calendar to a teacher"
Use **Settings** (`/settings`): Display toggles (hide Patterns charts, show info/agendas by default), informational titles, and editable multi-rule title aliases. Dashboard multiselect handles mark info, assign teacher/class, merge one IC + one calendar. Overrides persist in `data/meta/item-overrides.json`; display prefs in `config.json` → `ui`.

### "Change when it refreshes" / "Set the scrape schedule"
Use **Settings** → **Automatic refresh**. That saves times, weekdays, jitter, the school-year range, and days off. Do not ask the parent to edit `config.json` for the schedule. The hosted refresh service picks up a save within about 20 seconds.

### "Why was capture so fast?" / "Did it really pull everything?"
Yes if `captureMethod` is `api`. Infinite Campus `listView` returns the full assignment list in one response per child. Check `data/raw/infinite-campus/debug/api-*-listView.json` sizes/counts. Do not claim hundreds of per-assignment API calls.

### "Lead time" / "How far ahead are assignments posted?"
Use dashboard lead-time section / `GET /api/meta`.
IC prefers `assignedDate` → due date; graded time is `scoreModifiedDate`. Calendar-only items use first scrape sighting when CREATED is missing.

### "Start over"
Clear runtime `data/` outputs, reset students/webcals in `config.json`, keep portal URL and usually `browser_profile/`. Confirm first-launch page returns. Never commit `data/`, `output/`, `config.json`, or `browser_profile/`.

### "It's broken" / empty child / login
1. Confirm app + dashboard load.
2. `setup.bat` if Playwright/Chromium missing.
3. Re-capture and sign in if login expired.
4. If a child has no courses: check API artifacts — some portals set `gradesEnabled` / `assignmentsEnabled` false.
5. If API failed entirely: inspect `debug/api-fallback-error.json` and DOM debug HTML; fix capture code yourself.

## Hard Rules

- Never store usernames or passwords in project files.
- Never bake Schoology webcal URLs into the skill.
- Do not assume one webcal covers every child.
- Do not commit `*.har`, `browser_profile/`, `data/meta/ic-session.json`, or personal `config.json` webcals.
- Keep data local. Prefer dashboard UX for parents.

## Agent Workflow (Happy Path)

1. Ensure `.venv` + app running.
2. Capture Infinite Campus (watch progress).
3. Ask for each missing per-child webcal.
4. Refresh/merge.
5. Review dashboard; use `/help` for badge questions.

## Extra Docs

- Technical detail: [reference.md](reference.md)
- Example prompts: [examples.md](examples.md)
