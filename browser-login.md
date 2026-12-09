# Infinite Campus Playwright Login Flow

This project does **not** store Infinite Campus usernames or passwords.

## How login works

1. Capture first tries a saved portal session at `data/meta/ic-session.json` (includes `JSESSIONID`) over plain HTTP — **no Chromium**.
2. Only if that session is missing or rejected does Playwright open Chromium with `browser_profile/`.
3. It navigates to the Infinite Campus URL from `config.json`.
4. If the portal is already logged in, capture continues.
5. If login is required, the browser stays open so the user can sign in / complete MFA.
6. After a successful authenticated API capture, cookies (including `JSESSIONID`) are exported to `data/meta/ic-session.json`, and the Chromium profile stays in `browser_profile/` for the next browser fallback.

## Agent behavior

When capturing Infinite Campus, the agent should:

1. Prefer `python scripts/capture_ic.py` or the dashboard **Capture Infinite Campus** button.
2. Tell the user a browser window will open and they may need to sign in once.
3. Wait for capture to finish.
4. If selectors fail, inspect `data/raw/infinite-campus/debug/` HTML/screenshots.
5. Update `ic_selectors.json` and/or `ic_capture.py`, then retry.

## Session persistence

- Exported session: `data/meta/ic-session.json` (gitignored via `data/meta/`)
- Browser profile: `browser_profile/` (gitignored)
- Keep both local and private; do not commit them
- If the exported session expires, capture falls back to Playwright; if that also needs login, sign in again in the opened window

## Capture checklist

For each course, capture when available:
- subject
- teacher
- assignment title
- description
- grade
- status
- missing flag
- due date
- notes

Never invent due dates. If Infinite Campus has no due date, leave it empty so Schoology can fill `bestDueDate`.
