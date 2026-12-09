from __future__ import annotations

import datetime as dt
import json
import threading
from pathlib import Path
from typing import Any

from trackerlib import META_DIR, ensure_dirs

PROGRESS_PATH = META_DIR / "job-progress.json"
_lock = threading.Lock()
_state: dict[str, Any] = {
    "running": False,
    "job": "",
    "phase": "",
    "message": "Idle",
    "step": 0,
    "total": 0,
    "percent": 0,
    "updatedAt": "",
    "error": "",
}


def _persist(state: dict[str, Any]) -> None:
    ensure_dirs()
    PROGRESS_PATH.write_text(json.dumps(state, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")


def get_progress() -> dict[str, Any]:
    with _lock:
        return dict(_state)


def set_progress(
    message: str,
    *,
    job: str | None = None,
    phase: str | None = None,
    step: int | None = None,
    total: int | None = None,
    running: bool | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    with _lock:
        if job is not None:
            _state["job"] = job
        if phase is not None:
            _state["phase"] = phase
        if step is not None:
            _state["step"] = max(0, int(step))
        if total is not None:
            _state["total"] = max(0, int(total))
        if running is not None:
            _state["running"] = bool(running)
        if error is not None:
            _state["error"] = error
        _state["message"] = message
        total_value = int(_state.get("total") or 0)
        step_value = int(_state.get("step") or 0)
        if total_value > 0:
            _state["percent"] = min(100, int(round((step_value / total_value) * 100)))
        elif _state.get("running"):
            _state["percent"] = max(5, int(_state.get("percent") or 5))
        else:
            _state["percent"] = 100 if message.lower().startswith("done") else int(_state.get("percent") or 0)
        _state["updatedAt"] = dt.datetime.now().astimezone().isoformat()
        snapshot = dict(_state)
    try:
        _persist(snapshot)
    except Exception:
        pass
    print(f"[progress] {snapshot.get('job') or 'job'}: {message}", flush=True)
    return snapshot


def begin_job(job: str, message: str, *, total: int = 0) -> dict[str, Any]:
    return set_progress(
        message,
        job=job,
        phase="starting",
        step=0,
        total=total,
        running=True,
        error="",
    )


def end_job(message: str = "Done.", *, error: str = "") -> dict[str, Any]:
    with _lock:
        total = int(_state.get("total") or 0)
        step = total if total else int(_state.get("step") or 0)
    return set_progress(
        message if not error else f"Failed: {error}",
        phase="error" if error else "done",
        step=step,
        running=False,
        error=error,
    )
