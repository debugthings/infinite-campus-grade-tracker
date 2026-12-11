from __future__ import annotations

import datetime as dt
import json
import os
import urllib.error
import urllib.request
from typing import Any

from storage import get_store
from trackerlib import load_config, student_slug


class LiteLLMError(RuntimeError):
    """Raised when LiteLLM chat completion fails."""


def get_ai_config() -> dict[str, Any]:
    """Resolve LiteLLM config from env vars, OpenBao (optional), and config.json."""
    cfg = load_config()
    ai_cfg = cfg.get("ai") if isinstance(cfg.get("ai"), dict) else {}

    base_url = (
        os.environ.get("LITELLM_BASE_URL")
        or os.environ.get("OPENAI_BASE_URL")
        or str(ai_cfg.get("base_url") or "")
    ).strip().rstrip("/")
    api_key = (
        os.environ.get("LITELLM_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or str(ai_cfg.get("api_key") or "")
    ).strip()
    model = (
        os.environ.get("LITELLM_MODEL")
        or str(ai_cfg.get("model") or "")
    ).strip()
    insights_model = (
        os.environ.get("LITELLM_MODEL_INSIGHTS")
        or str(ai_cfg.get("model_insights") or "")
        or model
    ).strip()
    matching_model = (
        os.environ.get("LITELLM_MODEL_MATCHING")
        or str(ai_cfg.get("model_matching") or "")
        or model
    ).strip()
    qa_model = (
        os.environ.get("LITELLM_MODEL_QA")
        or str(ai_cfg.get("model_qa") or "")
        or model
    ).strip()
    timeout = int(os.environ.get("LITELLM_TIMEOUT") or ai_cfg.get("timeout_seconds") or 90)
    enabled = bool(ai_cfg.get("enabled", True))

    # Optional fallback to OpenBao secret if env vars aren't set.
    if not (base_url and (model or insights_model)):
        try:
            from secrets_store import get_openbao_client

            client = get_openbao_client()
            if client.is_configured():
                secret = client.read_secret()
                base_url = base_url or str(secret.get("litellm_base_url") or "").strip().rstrip("/")
                api_key = api_key or str(secret.get("litellm_api_key") or "").strip()
                model = model or str(secret.get("litellm_model") or "").strip()
                insights_model = insights_model or str(secret.get("litellm_model_insights") or model).strip()
                matching_model = matching_model or str(secret.get("litellm_model_matching") or model).strip()
                qa_model = qa_model or str(secret.get("litellm_model_qa") or model).strip()
        except Exception:
            pass

    return {
        "enabled": enabled,
        "base_url": base_url,
        "api_key": api_key,
        "model": model or insights_model,
        "model_insights": insights_model or model,
        "model_matching": matching_model or model or insights_model,
        "model_qa": qa_model or model or insights_model,
        "timeout": timeout,
    }


def is_configured() -> bool:
    cfg = get_ai_config()
    return bool(cfg["enabled"] and cfg["base_url"] and cfg["model"])


def chat_completion(
    messages: list[dict[str, str]],
    *,
    model: str | None = None,
    json_mode: bool = False,
    temperature: float = 0.2,
    max_tokens: int = 1400,
) -> str:
    cfg = get_ai_config()
    target_model = (model or cfg["model"]).strip()
    if not cfg["base_url"] or not target_model:
        raise LiteLLMError("LiteLLM is not configured (set LITELLM_BASE_URL and LITELLM_MODEL).")

    url = f"{cfg['base_url']}/v1/chat/completions"
    if cfg["base_url"].endswith("/v1"):
        url = f"{cfg['base_url']}/chat/completions"

    body: dict[str, Any] = {
        "model": target_model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    # Qwen3 otherwise spends the completion budget on reasoning and returns
    # truncated or empty content.
    body["think"] = False

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"

    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=cfg["timeout"]) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        raise LiteLLMError(f"LiteLLM HTTP {exc.code}: {detail}") from exc
    except Exception as exc:
        raise LiteLLMError(f"LiteLLM request failed: {exc}") from exc

    choices = payload.get("choices") or []
    if not choices:
        raise LiteLLMError("LiteLLM returned no choices.")
    message = choices[0].get("message") or {}
    content = (message.get("content") or "").strip()
    if not content:
        # Qwen3 puts the answer in reasoning_content when the visible content is empty.
        content = (message.get("reasoning_content") or "").strip()
    if not content:
        raise LiteLLMError("LiteLLM returned empty content.")
    return content


def _extract_json(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def _compact_item(item: dict[str, Any], *, include_description: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "title": item.get("title") or "",
        "course": item.get("course") or "",
        "teacher": item.get("teacher") or "",
        "status": item.get("status") or "",
        "source": item.get("source") or "",
        "due": item.get("bestDueDate") or item.get("dueDateFromCalendar") or item.get("dueDateFromIC") or "",
        "score": item.get("score") or "",
        "pct": item.get("scorePercent"),
        "change": item.get("scrapeChange") or "",
        "informational": bool(item.get("informational")),
    }
    if include_description:
        desc_parts = [
            str(item.get("assignmentDescription") or "").strip(),
            str(item.get("calendarDescription") or "").strip(),
            str(item.get("notes") or "").strip(),
        ]
        desc = "\n".join(p for p in desc_parts if p)
        if desc:
            out["description"] = desc[:1200]
    return out


_QA_STOPWORDS = {
    "what", "whats", "when", "where", "which", "who", "why", "how", "the", "this", "that",
    "these", "those", "with", "from", "about", "into", "over", "after", "before", "latest",
    "summary", "summarize", "tell", "show", "give", "find", "week", "today", "tomorrow",
    "grade", "grades", "class", "classes", "assignment", "assignments", "have", "does",
    "did", "are", "was", "were", "been", "being", "can", "could", "should", "would",
}


def _find_relevant_items(all_items: list[dict[str, Any]], question: str, *, limit: int = 15) -> list[dict[str, Any]]:
    import re

    tokens = [
        t for t in re.findall(r"[a-z0-9]+", question.lower())
        if len(t) >= 3 and t not in _QA_STOPWORDS
    ]
    scored: list[tuple[int, str, dict[str, Any]]] = []
    for item in all_items:
        if not isinstance(item, dict):
            continue
        haystack = " ".join(
            str(item.get(k) or "")
            for k in ("title", "course", "teacher", "calendarDescription", "assignmentDescription", "notes")
        ).lower()
        score = sum(2 if t in str(item.get("title") or "").lower() else 1 for t in tokens if t in haystack)
        # Boost informational/agenda items if the user mentions agenda/notes/summary
        if "agenda" in question.lower() and (item.get("informational") or "agenda" in haystack):
            score += 2
        if score > 0:
            due = str(item.get("bestDueDate") or item.get("dueDateFromCalendar") or item.get("dueDateFromIC") or "")
            scored.append((score, due, item))

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [_compact_item(item, include_description=True) for _, _, item in scored[:limit]]


def _build_student_context(
    student_block: dict[str, Any],
    recent_snapshots: list[dict[str, Any]],
) -> dict[str, Any]:
    name = str(student_block.get("student") or "Student")
    summary = student_block.get("summary") or {}
    all_items = summary.get("all") or []
    missing = [_compact_item(i) for i in (summary.get("missing") or [])[:20]]
    upcoming = [_compact_item(i) for i in (summary.get("upcoming") or [])[:25]]
    courses = summary.get("courses") or []
    scrape_diff = summary.get("scrapeDiff") or {}
    lead_time = summary.get("leadTime") or {}

    ic_only = [_compact_item(i) for i in all_items if i.get("source") == "ic"][:25]
    cal_only = [_compact_item(i) for i in all_items if i.get("source") == "calendar"][:25]

    # Compact historical course averages from prior snapshots for trend alerts
    history: list[dict[str, Any]] = []
    for snap in recent_snapshots[:5]:
        snap_date = str(snap.get("generatedAt") or "")[:10]
        for sb in snap.get("students") or []:
            if str(sb.get("student") or "").lower() == name.lower():
                sb_sum = sb.get("summary") or {}
                history.append(
                    {
                        "date": snap_date,
                        "missingCount": len(sb_sum.get("missing") or []),
                        "courses": [
                            {
                                "course": c.get("course"),
                                "grade": c.get("grade") or c.get("letterGrade"),
                                "pct": c.get("percent") or c.get("scorePercent"),
                            }
                            for c in (sb_sum.get("courses") or [])
                        ],
                    }
                )
                break

    return {
        "student": name,
        "today": dt.date.today().isoformat(),
        "courses": courses[:15],
        "missing": missing,
        "upcoming": upcoming,
        "recentChanges": {
            "newCount": scrape_diff.get("newCount", 0),
            "updatedCount": scrape_diff.get("updatedCount", 0),
            "new": [_compact_item(i) for i in (scrape_diff.get("new") or [])[:10]],
            "updated": [_compact_item(i) for i in (scrape_diff.get("updated") or [])[:10]],
        },
        "leadTimeSummary": {
            "medianAssignToDueDays": lead_time.get("medianAssignToDueDays"),
            "medianDueToGradedDays": lead_time.get("medianDueToGradedDays"),
        },
        "unmergedIC": ic_only,
        "unmergedCalendar": cal_only,
        "snapshotHistory": history,
    }


def generate_insights_for_snapshot(
    payload: dict[str, Any] | None = None,
    *,
    run_id: int | None = None,
) -> list[dict[str, Any]]:
    """Generate and cache structured AI insights for every student in the latest snapshot."""
    if not is_configured():
        return []

    store = get_store()
    snapshot = payload or store.get_latest_snapshot()
    if not snapshot:
        return []

    recent_snapshots = store.get_recent_snapshots(limit=5)
    cfg = get_ai_config()
    results: list[dict[str, Any]] = []

    system_prompt = (
        "You are a helpful, concise parent-focused school assistant. "
        "Analyze the student's Infinite Campus + Schoology data and return ONLY valid JSON with this exact schema:\n"
        "{\n"
        '  "digest": ["3 to 5 short plain-English bullets summarizing what matters most today"],\n'
        '  "actionPlan": [{"priority": "high|medium|low", "title": "...", "course": "...", "dueDate": "...", "reason": "..."}],\n'
        '  "trendAlerts": [{"severity": "warning|info|positive", "course": "...", "message": "..."}],\n'
        '  "matchingSuggestions": [{"icTitle": "...", "calendarTitle": "...", "course": "...", "reason": "..."}],\n'
        '  "informationalSuggestions": [{"title": "...", "reason": "..."}]\n'
        "}\n"
        "CRITICAL DOMAIN RULES:\n"
        "- Infinite Campus is the ONLY source of grades and scores. Schoology is ONLY a calendar feed of upcoming assignments and class agendas; Schoology NEVER stores grades.\n"
        "- Graded items having due dates in the past is 100% NORMAL (assignments are graded after they are due). "
        "NEVER flag graded items as past-due, overdue, or synchronization issues.\n"
        "- NEVER output generic housekeeping advice like 'Review Schoology calendar', 'Update Infinite Campus', "
        "'Verify course assignments', or 'Check calendar for upcoming events'.\n"
        "- Only include concrete, specific assignments/courses from the input. If a list has nothing specific to report, return [].\n"
        "- In `actionPlan`, only include ungraded missing work or upcoming work that actually needs student action.\n"
        "- In `matchingSuggestions`, only list exact `icTitle` and `calendarTitle` pairs from `unmergedIC` and `unmergedCalendar` that look like the same assignment.\n"
        "- In `informationalSuggestions`, only list exact titles of non-graded informational/agenda rows (e.g., 'Class Agenda').\n"
        "- Keep each list concise (max 5 items)."
    )

    insights_model = cfg["model_insights"]
    matching_model = cfg["model_matching"]

    for student_block in snapshot.get("students") or []:
        name = str(student_block.get("student") or "Student")
        slug = student_slug(name)
        context = _build_student_context(student_block, recent_snapshots)
        try:
            # Pass 1: Digest + Action Plan + Trend Alerts (sequential)
            raw = chat_completion(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(context, ensure_ascii=True)},
                ],
                model=insights_model,
                json_mode=True,
                temperature=0.2,
                max_tokens=1400,
            )
            parsed = _extract_json(raw)
            matching_suggestions = parsed.get("matchingSuggestions") or []
            informational_suggestions = parsed.get("informationalSuggestions") or []

            # Pass 2 (optional sequential): Dedicated coder/matching model if configured separately
            if matching_model and matching_model != insights_model and (context["unmergedIC"] or context["unmergedCalendar"]):
                match_prompt = (
                    "You are a precise data-matching assistant. Given unmerged Infinite Campus items and Schoology calendar items, "
                    "return ONLY valid JSON:\n"
                    '{"matchingSuggestions": [{"icTitle": "...", "calendarTitle": "...", "course": "...", "reason": "..."}], '
                    '"informationalSuggestions": [{"title": "...", "reason": "..."}]}\n'
                    "RULES:\n"
                    "- Infinite Campus is the ONLY source of grades; Schoology is ONLY a calendar feed of upcoming items/agendas and never stores grades.\n"
                    "- Graded items being due in the past is normal; NEVER mention past-due graded items or sync issues.\n"
                    "- NEVER output generic advice like 'Review calendar' or 'Update Infinite Campus'.\n"
                    "- `matchingSuggestions` must ONLY contain exact `icTitle` from unmergedIC and exact `calendarTitle` from unmergedCalendar that refer to the same assignment.\n"
                    "- `informationalSuggestions` must ONLY contain exact titles of non-graded informational/agenda rows.\n"
                    "- If there are no concrete matches or informational rows, return empty arrays []."
                )
                match_raw = chat_completion(
                    [
                        {"role": "system", "content": match_prompt},
                        {
                            "role": "user",
                            "content": json.dumps(
                                {
                                    "unmergedIC": context["unmergedIC"],
                                    "unmergedCalendar": context["unmergedCalendar"],
                                },
                                ensure_ascii=True,
                            ),
                        },
                    ],
                    model=matching_model,
                    json_mode=True,
                    temperature=0.1,
                    max_tokens=900,
                )
                match_parsed = _extract_json(match_raw)
                matching_suggestions = match_parsed.get("matchingSuggestions") or matching_suggestions
                informational_suggestions = match_parsed.get("informationalSuggestions") or informational_suggestions

            models_used = insights_model if matching_model == insights_model else f"{insights_model} + {matching_model}"
            insights = {
                "student": name,
                "digest": parsed.get("digest") or [],
                "actionPlan": parsed.get("actionPlan") or [],
                "trendAlerts": parsed.get("trendAlerts") or [],
                "matchingSuggestions": matching_suggestions,
                "informationalSuggestions": informational_suggestions,
            }
            store.save_ai_insight(
                student_slug=slug,
                model=models_used,
                insights=insights,
                run_id=run_id,
            )
            results.append({"student": name, "slug": slug, "ok": True, "insights": insights})
        except Exception as exc:
            store.save_ai_insight(
                student_slug=slug,
                model=insights_model,
                insights={"student": name},
                run_id=run_id,
                error=str(exc),
            )
            results.append({"student": name, "slug": slug, "ok": False, "error": str(exc)})

    return results


def answer_question(question: str, *, student: str | None = None) -> dict[str, Any]:
    """Answer a parent's natural-language question grounded in the latest SQLite snapshot."""
    if not is_configured():
        raise LiteLLMError("LiteLLM is not configured (set LITELLM_BASE_URL and LITELLM_MODEL).")

    store = get_store()
    snapshot = store.get_latest_snapshot()
    if not snapshot:
        raise LiteLLMError("No grade snapshot available yet. Run a capture or refresh first.")

    recent_snapshots = store.get_recent_snapshots(limit=3)
    students_data = snapshot.get("students") or []
    if student:
        filtered = [s for s in students_data if str(s.get("student") or "").lower() == student.strip().lower()]
        if filtered:
            students_data = filtered

    contexts = []
    for sb in students_data:
        ctx = _build_student_context(sb, recent_snapshots)
        all_items = (sb.get("summary") or {}).get("all") or []
        ctx["matchingItems"] = _find_relevant_items(all_items, question, limit=15)
        contexts.append(ctx)
    cfg = get_ai_config()

    system_prompt = (
        "You are a helpful parent assistant for Infinite Campus and Schoology grade tracking. "
        "Note: Infinite Campus is the ONLY source of grades/scores; Schoology is ONLY a calendar feed of upcoming assignments and agendas. "
        "Answer the parent's question clearly and concisely using ONLY the provided student data, "
        "paying special attention to `matchingItems` (which include full assignment/calendar/agenda descriptions). "
        "If the data doesn't contain the answer, say so plainly."
    )
    qa_model = cfg["model_qa"]
    answer = chat_completion(
        [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": f"Student data:\n{json.dumps(contexts, ensure_ascii=True)}\n\nQuestion: {question}",
            },
        ],
        model=qa_model,
        json_mode=False,
        temperature=0.2,
        max_tokens=800,
    )
    return {
        "answer": answer,
        "model": qa_model,
        "generatedAt": dt.datetime.now().astimezone().isoformat(),
    }
