# Notes, API, And Dashboard Outputs

All paths under `data/` and `output/` are runtime storage (often PII) and are gitignored.

## Raw Inputs

- `data/raw/infinite-campus/ic-YYYYMMDD-HHMMSS.json`
- `data/raw/infinite-campus/debug/page-*.html`
- `data/raw/infinite-campus/debug/page-*.png`
- `data/raw/schoology/schoology-YYYYMMDD-HHMMSS.ics`
- `data/raw/schoology/latest.ics`

## Normalized Output

- `data/normalized/merged-YYYYMMDD-HHMMSS.json`
- `data/normalized/latest-merged.json`

Fields include Infinite Campus values, Schoology description/due date, `bestDueDate`, and source classification (`ic`, `calendar`, `merged`).

## Markdown Notes

- `data/notes/note-YYYYMMDD-HHMMSS.md`
- `data/notes/latest.md`

## Static HTML

- `output/index.html` regenerated on every merge for offline viewing

## Interactive Web App

`python app.py` or `start.bat` serves:
- live dashboard with refresh/capture buttons
- JSON status/API endpoints for agent or future UI expansion
- `GET /api/students` to list discovered children and who still needs a calendar
- `POST /api/config/webcal` with `{"student":"...","webcal_url":"..."}` to save/clear a per-child Schoology URL

Default URL: http://127.0.0.1:5055

Schoology webcal/ICS URLs are requested per child after the first Infinite Campus scrape. They are not part of the skill definition.
