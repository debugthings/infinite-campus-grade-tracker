from __future__ import annotations

import argparse
import datetime as dt
import os
import random
import time
from typing import Any
from zoneinfo import ZoneInfo

from storage import get_store
from trackerlib import load_config, run_pipeline


DEFAULT_SCHEDULER_CONFIG: dict[str, Any] = {
    "enabled": True,
    "times_of_day": ["07:30", "16:30"],
    "jitter_minutes": 20,
    "active_weekdays": [0, 1, 2, 3, 4],  # 0=Mon .. 6=Sun
    "school_year_start": "",  # YYYY-MM-DD (optional)
    "school_year_end": "",    # YYYY-MM-DD (optional)
    "holidays": [],           # ["YYYY-MM-DD"] or [{"start": "YYYY-MM-DD", "end": "YYYY-MM-DD", "name": "..."}]
    "headless": True,
}


def load_scheduler_config(config: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = config if isinstance(config, dict) else load_config()
    raw = cfg.get("scheduler") if isinstance(cfg.get("scheduler"), dict) else {}
    merged = dict(DEFAULT_SCHEDULER_CONFIG)
    merged.update(raw)
    merged["timezone"] = str(raw.get("timezone") or cfg.get("timezone") or "America/Denver")
    return merged


def _parse_date(value: Any) -> dt.date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError:
        return None


def check_active_day(day: dt.date, sched_cfg: dict[str, Any]) -> tuple[bool, str]:
    """Return (is_active, reason) for a given local date."""
    start = _parse_date(sched_cfg.get("school_year_start"))
    end = _parse_date(sched_cfg.get("school_year_end"))
    if start and day < start:
        return False, f"before school_year_start ({start.isoformat()})"
    if end and day > end:
        return False, f"after school_year_end ({end.isoformat()})"

    weekdays = sched_cfg.get("active_weekdays")
    if isinstance(weekdays, list) and weekdays:
        allowed = {int(w) for w in weekdays}
        if day.weekday() not in allowed:
            return False, f"inactive weekday ({day.strftime('%A')})"

    for entry in sched_cfg.get("holidays") or []:
        if isinstance(entry, str):
            hday = _parse_date(entry)
            if hday and day == hday:
                return False, f"holiday ({entry})"
        elif isinstance(entry, dict):
            hstart = _parse_date(entry.get("start") or entry.get("date"))
            hend = _parse_date(entry.get("end") or entry.get("start") or entry.get("date"))
            if hstart and hend and hstart <= day <= hend:
                name = str(entry.get("name") or f"{hstart.isoformat()}..{hend.isoformat()}")
                return False, f"holiday ({name})"

    return True, "active"


def compute_next_run(
    now: dt.datetime,
    sched_cfg: dict[str, Any],
    *,
    rng: random.Random | None = None,
) -> tuple[dt.datetime | None, str]:
    """Compute the next jittered run datetime in the configured timezone."""
    tz = ZoneInfo(str(sched_cfg.get("timezone") or "America/Denver"))
    local_now = now.astimezone(tz)
    times = [str(t).strip() for t in (sched_cfg.get("times_of_day") or []) if str(t).strip()]
    if not times:
        return None, "no times_of_day configured"

    jitter_max = max(0, int(sched_cfg.get("jitter_minutes") or 0))
    rng = rng or random.Random()

    for day_offset in range(0, 366):
        candidate_day = local_now.date() + dt.timedelta(days=day_offset)
        active, _ = check_active_day(candidate_day, sched_cfg)
        if not active:
            continue

        slots: list[dt.datetime] = []
        for t_str in times:
            parts = t_str.split(":")
            if len(parts) < 2:
                continue
            hour, minute = int(parts[0]), int(parts[1])
            base_dt = dt.datetime(
                candidate_day.year,
                candidate_day.month,
                candidate_day.day,
                hour,
                minute,
                tzinfo=tz,
            )
            jitter = rng.randint(-jitter_max, jitter_max) if jitter_max > 0 else 0
            jittered = base_dt + dt.timedelta(minutes=jitter)
            if jittered > local_now:
                slots.append(jittered)

        if slots:
            slots.sort()
            return slots[0], "scheduled"

    return None, "no active school days found within 365 days"


def run_scheduled_cycle(*, trigger: str = "scheduler", force: bool = False) -> dict[str, Any]:
    """Run capture + merge and record the run in SQLite."""
    config = load_config()
    sched_cfg = load_scheduler_config(config)
    tz = ZoneInfo(str(sched_cfg.get("timezone") or "America/Denver"))
    now = dt.datetime.now(tz)
    store = get_store()

    if not force:
        active, reason = check_active_day(now.date(), sched_cfg)
        if not active:
            store.set_scheduler_state("last_skip_reason", reason)
            store.set_scheduler_state("last_check_at", now.isoformat())
            return {"skipped": True, "reason": reason}

    run_id = store.start_run(trigger=trigger, metadata={"force": force})
    try:
        from ic_capture import capture_infinite_campus

        headless = bool(sched_cfg.get("headless", True))
        capture_result = capture_infinite_campus(headless=headless, complete_job=False)
        merge_result = run_pipeline(run_id=run_id)
        store.finish_run(
            run_id,
            status="ok",
            capture_method=str(capture_result.get("captureMethod") or ""),
            student_count=int(capture_result.get("studentCount") or 0),
            assignment_count=int(merge_result.get("assignmentCount") or 0),
            new_count=int(merge_result.get("newCount") or 0),
            updated_count=int(merge_result.get("updatedCount") or 0),
        )
        store.set_scheduler_state("last_run_at", now.isoformat())
        store.set_scheduler_state("last_status", "ok")
        store.set_scheduler_state("last_error", "")
        return {"ok": True, "runId": run_id, "capture": capture_result, "merge": merge_result}
    except Exception as exc:
        store.finish_run(run_id, status="error", error=str(exc))
        store.set_scheduler_state("last_run_at", now.isoformat())
        store.set_scheduler_state("last_status", "error")
        store.set_scheduler_state("last_error", str(exc))
        raise


def run_daemon() -> None:
    store = get_store()
    print("[scheduler] Starting auto-refresh daemon…", flush=True)
    while True:
        config = load_config()
        sched_cfg = load_scheduler_config(config)
        tz = ZoneInfo(str(sched_cfg.get("timezone") or "America/Denver"))
        now = dt.datetime.now(tz)

        if not sched_cfg.get("enabled", True):
            store.set_scheduler_state("next_run_at", "")
            store.set_scheduler_state("last_skip_reason", "scheduler disabled")
            time.sleep(60)
            continue

        next_dt, reason = compute_next_run(now, sched_cfg)
        if next_dt is None:
            store.set_scheduler_state("next_run_at", "")
            store.set_scheduler_state("last_skip_reason", reason)
            print(f"[scheduler] {reason}; re-checking in 1 hour.", flush=True)
            time.sleep(3600)
            continue

        store.set_scheduler_state("next_run_at", next_dt.isoformat())
        store.set_scheduler_state("last_skip_reason", "")
        sleep_seconds = max(1.0, (next_dt - dt.datetime.now(tz)).total_seconds())
        print(f"[scheduler] Next run at {next_dt.isoformat()} (in {int(sleep_seconds // 60)}m)", flush=True)

        # Sleep in chunks so config changes are picked up reasonably fast.
        deadline = time.time() + sleep_seconds
        while time.time() < deadline:
            remaining = deadline - time.time()
            time.sleep(min(remaining, 300.0))

        try:
            result = run_scheduled_cycle(trigger="scheduler")
            print(f"[scheduler] Cycle finished: {result.get('ok', False)}", flush=True)
        except Exception as exc:
            print(f"[scheduler] Cycle failed: {exc}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Grade Tracker auto-refresh scheduler")
    parser.add_argument("--once", action="store_true", help="Run a single check/cycle and exit")
    parser.add_argument("--force", action="store_true", help="Bypass school-year/holiday checks (with --once)")
    args = parser.parse_args()

    if args.once:
        result = run_scheduled_cycle(trigger="scheduler-once", force=args.force)
        print(result, flush=True)
    else:
        run_daemon()


if __name__ == "__main__":
    main()
