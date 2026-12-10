# AGENTS.md — Infinite Campus Grade Tracker

Portable instructions for AI coding agents (Cursor, Copilot, Codex/ChatGPT, Gemini, Claude, etc.).

## What this project is

A local Windows parent app that:
1. Captures Infinite Campus via saved session HTTP reuse when possible, otherwise Playwright login + bulk portal APIs (`listView`, `grades`)
2. Merges each child's Schoology webcal/ICS feed
3. Serves a dashboard at http://127.0.0.1:5055 with progress, diffs, and lead-time meta

## Before changing code

Read:

- `.agents/skills/infinite-campus-grade-tracker/SKILL.md`
- Optional: `reference.md` and `examples.md` in that folder
- Parent help page: `templates/help.html` / http://127.0.0.1:5055/help

## Parent-first behavior

- Prefer dashboard buttons (`Capture Infinite Campus`, `Refresh Calendar + Merge`, per-child **Save calendar**) over CLI.
- The automatic refresh schedule (times, weekdays, school-year dates, holidays) is edited on Settings, not by hand-editing `config.json`.
- Speak in plain language; do not ask parents to edit JSON/selectors unless they want that.
- Never store passwords/usernames in the repo.
- Never invent Schoology webcal URLs; ask per child after the first IC scrape.
- Capture is intentionally a few bulk API calls (reuse saved session first; Playwright only if needed) — not one request per assignment.
- Item overrides (`data/meta/item-overrides.json`): informational classifiers, title aliases, pair links, teacher/subject assignments.
- Webcal how-to: in Schoology, open the calendar and copy the feed/export (webcal/ICS) URL
- Badge / date / lead-time meanings: http://127.0.0.1:5055/help

## Common commands (Windows)

```bat
setup.bat
start.bat
```

Dashboard: http://127.0.0.1:5055

For “help me get this setup” / first install, follow the skill section **Help me get this setup (local install)** in `.agents/skills/infinite-campus-grade-tracker/SKILL.md`.

## Do not commit

Anything with PII or session material: `config.json`, `data/`, `output/`, `browser_profile/`, `*.har` (see `.gitignore`). Use placeholder URLs in examples — never real student names, personIDs, district portals, or calendar feed tokens.
