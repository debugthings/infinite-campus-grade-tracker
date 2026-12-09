# Examples (Non-Dev Prompts)

## First-time setup / install

```text
Help me get this setup.
```

```text
Can you set up the grade tracker for me?
```

Agent: follow the skill’s **Help me get this setup** section — confirm Python 3.11+ on PATH, run `setup.bat`, ensure `config.json` has their Infinite Campus parent portal URL (ask; don’t invent), run `start.bat`, open http://127.0.0.1:5055, then Capture → per-child Schoology webcal → Refresh.

## Open / check grades

```text
Open the grade tracker and tell me if anything is missing.
```

Agent: start app if needed, open http://127.0.0.1:5055, summarize missing/upcoming work, new/updated items, and low grades in plain language.

## Refresh Infinite Campus

```text
Pull the latest grades from Infinite Campus.
```

Agent: trigger Capture, mention progress bar + possible Chromium login, summarize afterward (method api/dom, counts, changes).

## Why was that so fast?

```text
Capture finished instantly — did it actually get the assignments?
```

Agent: explain API-first bulk `listView` (one call per child returns the full list). Verify latest `debug/api-*-listView.json` and assignment counts. Not hundreds of per-assignment requests.

## Schoology calendar

```text
I need to add my child's Schoology calendar.
```

Agent: confirm the child exists from IC scrape; if not, capture first. Ask them to copy the Schoology calendar feed/export URL, save it, then refresh.

## Both kids

```text
Update both kids and make sure each has their own calendar linked.
```

Agent: capture all students, note any child with portal grades disabled, list who still needs a webcal, ask for each link separately, save per child, merge.

## Badges / colors / lead time

```text
What do the green badges mean, and how far ahead is work posted?
```

Agent: link http://127.0.0.1:5055/help; summarize grade colors, new/updated badges, and lead-time medians (IC assigned→due).

## Start over

```text
Clear everything so I can start fresh.
```

Agent: wipe runtime data/meta, reset students/webcals in config, keep portal URL and browser profile unless asked otherwise, confirm first-launch page is back.

## Broken / empty

```text
Capture finished but I don't see any classes for one kid.
```

Agent: inspect latest `debug/api-*-grades.json` / listView for that personID. If `gradesEnabled`/`assignmentsEnabled` are false, explain portal limitation. Otherwise fix API/DOM capture — do not ask the parent to edit selectors.
