from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from trackerlib import DATA_DIR, ROOT, ensure_dirs, load_config, student_slug


def get_db_path() -> Path:
    env_path = os.environ.get("TRACKER_DB_PATH", "").strip()
    if env_path:
        return Path(env_path)
    config = load_config()
    hosted = config.get("hosted") if isinstance(config.get("hosted"), dict) else {}
    cfg_path = str(hosted.get("db_path") or "").strip()
    if cfg_path:
        path = Path(cfg_path)
        return path if path.is_absolute() else ROOT / path
    return DATA_DIR / "tracker.db"


class TrackerStore:
    """SQLite backing store for hosted and local grade-tracker runs."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path else get_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trigger TEXT NOT NULL,
                    status TEXT NOT NULL,
                    capture_method TEXT DEFAULT '',
                    started_at TEXT NOT NULL,
                    finished_at TEXT DEFAULT '',
                    student_count INTEGER DEFAULT 0,
                    assignment_count INTEGER DEFAULT 0,
                    new_count INTEGER DEFAULT 0,
                    updated_count INTEGER DEFAULT 0,
                    error TEXT DEFAULT '',
                    metadata_json TEXT DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
                    captured_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    diff_json TEXT DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS students (
                    slug TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    person_id TEXT DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS assignments (
                    student_slug TEXT NOT NULL,
                    assignment_key TEXT NOT NULL,
                    title TEXT NOT NULL,
                    course TEXT DEFAULT '',
                    status TEXT DEFAULT '',
                    source TEXT DEFAULT '',
                    due_date TEXT DEFAULT '',
                    score TEXT DEFAULT '',
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (student_slug, assignment_key)
                );

                CREATE TABLE IF NOT EXISTS scheduler_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ai_insights (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
                    student_slug TEXT NOT NULL,
                    model TEXT DEFAULT '',
                    generated_at TEXT NOT NULL,
                    insights_json TEXT NOT NULL,
                    error TEXT DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_runs_started_at ON runs(started_at DESC);
                CREATE INDEX IF NOT EXISTS idx_snapshots_captured_at ON snapshots(captured_at DESC);
                CREATE INDEX IF NOT EXISTS idx_assignments_student ON assignments(student_slug);
                CREATE INDEX IF NOT EXISTS idx_ai_insights_student ON ai_insights(student_slug, id DESC);
                """
            )

    def start_run(self, trigger: str, metadata: dict[str, Any] | None = None) -> int:
        now = dt.datetime.now().astimezone().isoformat()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO runs (trigger, status, started_at, metadata_json)
                VALUES (?, 'running', ?, ?)
                """,
                (trigger, now, json.dumps(metadata or {}, ensure_ascii=True)),
            )
            return int(cursor.lastrowid)

    def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        capture_method: str = "",
        student_count: int = 0,
        assignment_count: int = 0,
        new_count: int = 0,
        updated_count: int = 0,
        error: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        now = dt.datetime.now().astimezone().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE runs
                SET status = ?,
                    capture_method = ?,
                    finished_at = ?,
                    student_count = ?,
                    assignment_count = ?,
                    new_count = ?,
                    updated_count = ?,
                    error = ?,
                    metadata_json = ?
                WHERE id = ?
                """,
                (
                    status,
                    capture_method,
                    now,
                    int(student_count),
                    int(assignment_count),
                    int(new_count),
                    int(updated_count),
                    error,
                    json.dumps(metadata or {}, ensure_ascii=True),
                    run_id,
                ),
            )

    def save_snapshot(
        self,
        payload: dict[str, Any],
        diff: dict[str, Any] | None = None,
        run_id: int | None = None,
    ) -> int:
        now = dt.datetime.now().astimezone().isoformat()
        captured_at = str(payload.get("generatedAt") or now)
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO snapshots (run_id, captured_at, payload_json, diff_json)
                VALUES (?, ?, ?, ?)
                """,
                (
                    run_id,
                    captured_at,
                    json.dumps(payload, ensure_ascii=True),
                    json.dumps(diff or {}, ensure_ascii=True),
                ),
            )
            snapshot_id = int(cursor.lastrowid)

            for student in payload.get("students") or []:
                if not isinstance(student, dict):
                    continue
                name = str(student.get("student") or student.get("name") or "").strip()
                slug = str(student.get("slug") or student_slug(name)).strip().lower()
                person_id = str(student.get("personID") or "").strip()
                if slug:
                    conn.execute(
                        """
                        INSERT INTO students (slug, name, person_id, updated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(slug) DO UPDATE SET
                            name = excluded.name,
                            person_id = CASE WHEN excluded.person_id != '' THEN excluded.person_id ELSE students.person_id END,
                            updated_at = excluded.updated_at
                        """,
                        (slug, name or slug, person_id, now),
                    )
                summary = student.get("summary") if isinstance(student.get("summary"), dict) else {}
                for item in summary.get("all") or []:
                    if not isinstance(item, dict):
                        continue
                    key = str(
                        item.get("id")
                        or item.get("key")
                        or f"{item.get('course', '')}::{item.get('title', '')}::{item.get('bestDueDate', '')}"
                    ).strip()
                    conn.execute(
                        """
                        INSERT INTO assignments (
                            student_slug, assignment_key, title, course, status,
                            source, due_date, score, payload_json, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(student_slug, assignment_key) DO UPDATE SET
                            title = excluded.title,
                            course = excluded.course,
                            status = excluded.status,
                            source = excluded.source,
                            due_date = excluded.due_date,
                            score = excluded.score,
                            payload_json = excluded.payload_json,
                            updated_at = excluded.updated_at
                        """,
                        (
                            slug or "default",
                            key,
                            str(item.get("title") or ""),
                            str(item.get("course") or ""),
                            str(item.get("status") or ""),
                            str(item.get("source") or ""),
                            str(item.get("bestDueDate") or ""),
                            str(item.get("score") or ""),
                            json.dumps(item, ensure_ascii=True),
                            now,
                        ),
                    )
            return snapshot_id

    def get_latest_snapshot(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM snapshots ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if not row:
                return None
            return json.loads(row["payload_json"])

    def get_recent_snapshots(self, limit: int = 5) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM snapshots ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 20)),),
            ).fetchall()
            return [json.loads(r["payload_json"]) for r in rows]

    def save_ai_insight(
        self,
        *,
        student_slug: str,
        model: str,
        insights: dict[str, Any],
        run_id: int | None = None,
        error: str = "",
    ) -> int:
        now = dt.datetime.now().astimezone().isoformat()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO ai_insights (run_id, student_slug, model, generated_at, insights_json, error)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    student_slug,
                    model,
                    now,
                    json.dumps(insights, ensure_ascii=True),
                    error,
                ),
            )
            return int(cursor.lastrowid)

    def get_latest_ai_insights(self) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT a.student_slug, a.model, a.generated_at, a.insights_json, a.error
                FROM ai_insights a
                INNER JOIN (
                    SELECT student_slug, MAX(id) AS max_id
                    FROM ai_insights
                    GROUP BY student_slug
                ) latest ON a.id = latest.max_id
                """
            ).fetchall()
            result: dict[str, dict[str, Any]] = {}
            for row in rows:
                try:
                    parsed = json.loads(row["insights_json"] or "{}")
                except Exception:
                    parsed = {}
                result[row["student_slug"]] = {
                    "studentSlug": row["student_slug"],
                    "model": row["model"],
                    "generatedAt": row["generated_at"],
                    "insights": parsed,
                    "error": row["error"] or "",
                }
            return result

    def list_runs(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, trigger, status, capture_method, started_at, finished_at,
                       student_count, assignment_count, new_count, updated_count, error, metadata_json
                FROM runs
                ORDER BY id DESC
                LIMIT ?
                """,
                (max(1, min(int(limit), 200)),),
            ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                try:
                    item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
                except Exception:
                    item["metadata"] = {}
                result.append(item)
            return result

    def set_scheduler_state(self, key: str, value: Any) -> None:
        now = dt.datetime.now().astimezone().isoformat()
        encoded = json.dumps(value, ensure_ascii=True)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO scheduler_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, encoded, now),
            )

    def get_scheduler_state(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value, updated_at FROM scheduler_state").fetchall()
            state: dict[str, Any] = {}
            for row in rows:
                try:
                    state[row["key"]] = json.loads(row["value"])
                except Exception:
                    state[row["key"]] = row["value"]
            return state


def get_store() -> TrackerStore:
    ensure_dirs()
    return TrackerStore()
