# Infinite Campus Grade Tracker

Local Windows-friendly app that combines:
- Infinite Campus parent portal data captured with **Python + Playwright**
- Schoology calendar events from per-child webcal/ICS feeds

Schoology webcal/ICS URLs are **not** baked into the skill. Capture Infinite Campus first, then add a calendar link **per child** in Settings (or via the API). Links are stored in local `config.json` under `students[].schoology_webcal_url`. Display prefs (hide Patterns, etc.) live under `config.json` → `ui`.

It stores local snapshots/notes and serves an interactive dashboard with a lightweight Flask web app.

## For non-developers (Windows)

1. Install Python 3.11+ from https://www.python.org/downloads/
   - Check **Add python.exe to PATH**
2. Double-click `setup.bat`
3. Double-click `start.bat`
4. Open http://127.0.0.1:5055
5. Click **Capture Infinite Campus** and sign in when the browser opens
6. After students appear, open **Settings** and paste each child's Schoology webcal/ICS link
   - In Schoology: open the calendar → feed/export → copy the webcal or ICS URL
7. Click **Refresh Calendar + Merge** anytime you only need Schoology updates
8. Open **Help** (http://127.0.0.1:5055/help) anytime you want badge/color meanings

No passwords are stored. After a successful login, session cookies (`JSESSIONID`, etc.) are saved under `data/meta/` and reused without opening a browser when still valid. Playwright/`browser_profile/` is only used when that session cannot be reused.

**Privacy:** `config.json`, `data/`, `output/`, and `browser_profile/` are gitignored. They can contain student names, grades, calendar feed tokens, and session cookies — never commit them.

## What the app does

- Reuses a saved Infinite Campus session over HTTP when possible
- Opens Chromium (Playwright) only when the saved session is missing or expired
- Auto-discovers every student in the Infinite Campus selector and captures each one
- Captures course/assignment data into JSON notes
- Lets you attach a Schoology ICS feed per child after the first scrape
- Merges both sources
- Shows one dashboard tab per student with class scorecards, colored status badges, and filters by subject/teacher/missing/graded

## Important files

| File | Purpose |
|------|---------|
| `setup.bat` / `setup.ps1` | Create `.venv`, install packages, install Chromium |
| `start.bat` / `start.ps1` | Start the local web app |
| `app.py` | Flask web UI + API |
| `ic_capture.py` | Playwright Infinite Campus capture |
| `ic_selectors.json` | Editable page selectors for agents |
| `trackerlib.py` | ICS parse, merge, notes, static HTML |
| `config.example.json` | Placeholder settings (copy to `config.json`; set your portal URL) |
| `samples/ic-demo-sample.json` | Sanitized demo capture (no real student data) |

## Agent instructions (Cursor, Copilot, ChatGPT/Codex, Gemini, Claude, …)

Open this folder as the project/workspace. Agents should read:

| File | Purpose |
|------|---------|
| `AGENTS.md` | Always-on brief for most tools |
| `.agents/skills/infinite-campus-grade-tracker/` | Canonical skill (`SKILL.md`, examples, reference) |
| `.cursor/skills/infinite-campus-grade-tracker/` | Cursor copy of the same skill |
| `.github/copilot-instructions.md` | Copilot pointer |
| `GEMINI.md` / `CLAUDE.md` | Tool-specific pointers back to `AGENTS.md` |

## Agent-friendly customization

This project is meant to be modified by an AI agent:
- Update Infinite Campus selectors in `ic_selectors.json`
- Improve capture logic in `ic_capture.py`
- Extend the web UI in `templates/dashboard.html` and `app.py`
- Keep credentials out of files; use the interactive Playwright login only

## CLI commands

From the project folder, with the virtual environment activated:

```bat
python scripts\capture_ic.py
python scripts\run_tracker.py
python app.py
```

Per-child calendar (after IC scrape):

```bat
curl -X POST http://127.0.0.1:5055/api/config/webcal -H "Content-Type: application/json" -d "{\"student\":\"Child Name\",\"webcal_url\":\"WEBCAL_OR_ICS_URL\"}"
```

## Merge rule

If Schoology has an assignment and Infinite Campus has no due date, the assignment is still kept and the calendar due date is used.
