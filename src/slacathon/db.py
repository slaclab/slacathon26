"""SQLite-backed storage for jobs, quota charges, users (API keys + display names), and leaderboard.

Example:
    from slacathon.db import init_db, load_users, get_valid_api_keys
    init_db()
    users = load_users()
"""

import json
import logging
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .settings import settings

logger = logging.getLogger(__name__)

DB_PATH: str = settings.db_file
_lock = threading.RLock()


def _ensure_parent_dir() -> None:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)


def _connect() -> sqlite3.Connection:
    _ensure_parent_dir()
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """Initialize the database: pragmas + tables. Idempotent. Seeds minimal users if empty."""
    with _lock:
        conn = _connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")

            # A pre-registry `tasks` table (task_id/public_task_id) may exist in older
            # DBs. Keep its data aside as `tasks_legacy` so the registry table below
            # can be created with the current schema (rebuilt from code at startup).
            cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            if cols and "module" not in cols:
                logger.warning(
                    "Renaming legacy 'tasks' table (columns: %s) to 'tasks_legacy'", sorted(cols)
                )
                conn.execute("DROP TABLE IF EXISTS tasks_legacy")
                conn.execute("ALTER TABLE tasks RENAME TO tasks_legacy")

            conn.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    api_key TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    created_at REAL DEFAULT (strftime('%s','now')),
                    email TEXT UNIQUE,
                    verified INTEGER DEFAULT 0,
                    verify_token TEXT UNIQUE,
                    expires_at REAL
                );

                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    input_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('processing', 'completed')),
                    result_json TEXT,
                    created_at REAL,
                    completed_at REAL
                );

                CREATE TABLE IF NOT EXISTS quota_charges (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    charged_at REAL NOT NULL,
                    job_id TEXT,
                    kind TEXT DEFAULT 'validate'
                );

                CREATE TABLE IF NOT EXISTS leaderboard (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    task_name TEXT NOT NULL DEFAULT '',
                    input_json TEXT NOT NULL,
                    score REAL NOT NULL,
                    solved INTEGER NOT NULL DEFAULT 0,
                    timestamp REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    module TEXT NOT NULL UNIQUE,
                    name TEXT,
                    status TEXT NOT NULL DEFAULT 'available'
                        CHECK(status IN ('available', 'not available')),
                    info_json TEXT,
                    info_expires_at TEXT,
                    registered_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    task_name TEXT NOT NULL,
                    label TEXT,
                    status TEXT NOT NULL DEFAULT 'open'
                        CHECK(status IN ('open', 'closed')),
                    close_reason TEXT,
                    max_validations INTEGER NOT NULL,
                    validations_used INTEGER NOT NULL DEFAULT 0,
                    timeout_seconds INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    closed_at REAL
                );

                CREATE INDEX IF NOT EXISTS idx_runs_user ON runs(user_id, task_name, status);
                CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status, created_at);
                CREATE INDEX IF NOT EXISTS idx_users_display ON users(display_name);
                CREATE INDEX IF NOT EXISTS idx_jobs_user ON jobs(user_id);
                CREATE INDEX IF NOT EXISTS idx_quota_user ON quota_charges(user_id);
                CREATE INDEX IF NOT EXISTS idx_leaderboard_score ON leaderboard(score);
            """)

            # Idempotent column additions for existing DBs
            for alter in [
                "ALTER TABLE users ADD COLUMN email TEXT UNIQUE",
                "ALTER TABLE users ADD COLUMN verified INTEGER DEFAULT 0",
                "ALTER TABLE users ADD COLUMN verify_token TEXT UNIQUE",
                "ALTER TABLE users ADD COLUMN expires_at REAL",
                "ALTER TABLE leaderboard ADD COLUMN task_name TEXT NOT NULL DEFAULT ''",
            ]:
                try:
                    conn.execute(alter)
                except Exception:
                    pass  # column already exists

            # Index on task_name created after the ALTER so it works on existing DBs too
            try:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_leaderboard_task ON leaderboard(task_name)")
            except Exception:
                pass

            conn.commit()
            logger.info(f"Database initialized at {DB_PATH}")
        except Exception as e:
            logger.error(f"Failed to initialize database: {e}")
            raise
        finally:
            conn.close()


def _json_dumps(obj: Any) -> str:
    if obj is None:
        return "null"
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _json_loads(s: str | None) -> Any:
    if not s or s == "null":
        return None
    try:
        return json.loads(s)
    except Exception:
        return s


# -----------------------
# Users / API Keys
# -----------------------

def load_users() -> dict[str, str]:
    """Return {api_key: display_name} for verified users."""
    with _lock:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT api_key, display_name FROM users WHERE verified = 1"
            ).fetchall()
            return {r["api_key"]: r["display_name"] for r in rows}
        finally:
            conn.close()


def get_valid_api_keys() -> set[str]:
    """Return verified API keys only."""
    with _lock:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT api_key FROM users WHERE verified = 1"
            ).fetchall()
            return {r["api_key"] for r in rows}
        finally:
            conn.close()


def upsert_user(api_key: str, display_name: str) -> None:
    """Insert or update a user (for admin tools or migration). Skips verified users."""
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO users (api_key, display_name, verified) VALUES (?, ?, 1)
                ON CONFLICT(api_key) DO UPDATE SET display_name=excluded.display_name
                WHERE verified = 0 OR verified IS NULL
                """,
                (api_key, display_name)
            )
            conn.commit()
        finally:
            conn.close()


# -----------------------
# Registration helpers
# -----------------------

def create_unverified_user(
    email: str,
    display_name: str,
    verify_token: str,
    expires_at: float,
) -> str:
    """Create a new unverified user row. Returns the row id (display_name used as placeholder api_key)."""
    import secrets as _secrets
    row_id = _secrets.token_urlsafe(16)
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO users (api_key, display_name, email, verified, verify_token, expires_at)
                VALUES (?, ?, ?, 0, ?, ?)
                """,
                (row_id, display_name.strip()[:40], email.lower(), verify_token, expires_at),
            )
            conn.commit()
            return row_id
        finally:
            conn.close()


def get_user_by_email(email: str) -> dict | None:
    with _lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT * FROM users WHERE email = ?", (email.lower(),)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def get_user_by_token(token: str) -> dict | None:
    with _lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT * FROM users WHERE verify_token = ?", (token,)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def mark_user_verified(row_id: str, api_key: str) -> None:
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                """
                UPDATE users
                SET api_key = ?, verified = 1, expires_at = NULL, verify_token = NULL
                WHERE api_key = ?
                """,
                (api_key, row_id),
            )
            conn.commit()
        finally:
            conn.close()


def delete_user_by_id(row_id: str) -> None:
    with _lock:
        conn = _connect()
        try:
            conn.execute("DELETE FROM users WHERE api_key = ?", (row_id,))
            conn.commit()
        finally:
            conn.close()


def delete_expired_unverified_users() -> int:
    """Delete unverified users whose token has expired. Returns count deleted."""
    import time as _time
    now = _time.time()
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "DELETE FROM users WHERE verified = 0 AND expires_at IS NOT NULL AND expires_at < ?",
                (now,),
            )
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()


# -----------------------
# Jobs
# -----------------------

def load_jobs() -> dict[str, dict]:
    """Load all jobs into a dict keyed by job_id."""
    with _lock:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT job_id, user_id, input_json, status, result_json, created_at, completed_at FROM jobs"
            ).fetchall()
            jobs: dict[str, dict] = {}
            for r in rows:
                jobs[r["job_id"]] = {
                    "job_id": r["job_id"],
                    "user_id": r["user_id"],
                    "input": _json_loads(r["input_json"]),
                    "status": r["status"],
                    "result": _json_loads(r["result_json"]),
                    "created_at": r["created_at"],
                    "completed_at": r["completed_at"],
                }
            return jobs
        finally:
            conn.close()


def insert_job(job: dict) -> None:
    """Insert a job record (expects keys: job_id, user_id, input, status, ...)."""
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO jobs
                (job_id, user_id, input_json, status, result_json, created_at, completed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job["job_id"],
                    job["user_id"],
                    _json_dumps(job.get("input")),
                    job.get("status", "processing"),
                    _json_dumps(job.get("result")),
                    job.get("created_at"),
                    job.get("completed_at"),
                ),
            )
            conn.commit()
        finally:
            conn.close()


def update_job(job_id: str, **fields) -> None:
    """Partial update for a job (e.g. status, result, completed_at)."""
    if not fields:
        return
    allowed = {"status", "result", "completed_at", "result_json"}
    set_parts = []
    values = []
    for k, v in fields.items():
        if k in allowed:
            if k == "result":
                set_parts.append("result_json = ?")
                values.append(_json_dumps(v))
            else:
                set_parts.append(f"{k} = ?")
                values.append(v)
    if not set_parts:
        return
    values.append(job_id)
    sql = f"UPDATE jobs SET {', '.join(set_parts)} WHERE job_id = ?"
    with _lock:
        conn = _connect()
        try:
            conn.execute(sql, values)
            conn.commit()
        finally:
            conn.close()


# -----------------------
# Quota charges
# -----------------------

def get_user_charge_count(user_id: str) -> int:
    """Return how many charges this user has (source of truth for quota after restart)."""
    with _lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) as c FROM quota_charges WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            return int(row["c"]) if row else 0
        finally:
            conn.close()


def charge_quota(
    user_id: str,
    limit: int,
    charged_at: float,
    job_id: str | None = None,
    kind: str = "validate",
) -> int:
    """Atomically check quota limit and insert a charge record if under the limit.

    This is the atomic primitive that prevents TOCTOU races on quota enforcement.
    The check + insert happens inside a single SQLite transaction with BEGIN IMMEDIATE.

    Returns the new charge count on success.
    Raises RuntimeError if the user is already at or over the limit.
    """
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")

            row = conn.execute(
                "SELECT COUNT(*) as c FROM quota_charges WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            current = int(row["c"]) if row else 0

            if current >= limit:
                conn.execute("ROLLBACK")
                raise RuntimeError(
                    f"Validation limit of {limit} reached for this API key"
                )

            conn.execute(
                "INSERT INTO quota_charges (user_id, charged_at, job_id, kind) VALUES (?, ?, ?, ?)",
                (user_id, charged_at, job_id, kind),
            )
            conn.execute("COMMIT")
            return current + 1

        except RuntimeError:
            # Re-raise the quota limit error cleanly
            raise
        except Exception as e:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            logger.error(f"Failed atomic quota charge for user {user_id}: {e}")
            raise
        finally:
            conn.close()





# -----------------------
# Tasks registry
# -----------------------

TASK_AVAILABLE = "available"
TASK_NOT_AVAILABLE = "not available"


def _task_row_to_dict(row: sqlite3.Row) -> dict:
    expires = row["info_expires_at"]
    return {
        "id": int(row["id"]),
        "module": row["module"],
        "name": row["name"],
        "status": row["status"],
        "info": _json_loads(row["info_json"]),
        "info_expires_at": datetime.fromisoformat(expires) if expires else None,
        "registered_at": row["registered_at"],
        "updated_at": row["updated_at"],
    }


def sync_tasks(entries: list[dict]) -> None:
    """Register tasks found in code; mark DB tasks missing from code as not available.

    Each entry: {"module", "name", "info", "info_expires_at": datetime | None}.
    Existing rows keep their id.
    """
    now = time.time()
    with _lock:
        conn = _connect()
        try:
            for e in entries:
                expires = e.get("info_expires_at")
                conn.execute(
                    """
                    INSERT INTO tasks (module, name, status, info_json, info_expires_at, registered_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(module) DO UPDATE SET
                        name = excluded.name,
                        status = excluded.status,
                        info_json = excluded.info_json,
                        info_expires_at = excluded.info_expires_at,
                        updated_at = excluded.updated_at
                    """,
                    (
                        e["module"], e.get("name"), TASK_AVAILABLE, _json_dumps(e.get("info")),
                        expires.isoformat() if expires else None, now, now,
                    ),
                )
            modules = [e["module"] for e in entries]
            placeholders = ",".join("?" for _ in modules)
            where = f"module NOT IN ({placeholders})" if modules else "1=1"
            conn.execute(
                f"UPDATE tasks SET status = ?, updated_at = ? WHERE status != ? AND {where}",
                (TASK_NOT_AVAILABLE, now, TASK_NOT_AVAILABLE, *modules),
            )
            conn.commit()
        finally:
            conn.close()


def list_tasks_db() -> list[dict]:
    with _lock:
        conn = _connect()
        try:
            rows = conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()
            return [_task_row_to_dict(r) for r in rows]
        finally:
            conn.close()


def get_task_by_id(task_id: int) -> dict | None:
    with _lock:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return _task_row_to_dict(row) if row else None
        finally:
            conn.close()


def get_task_by_module(module: str) -> dict | None:
    with _lock:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM tasks WHERE module = ?", (module,)).fetchone()
            return _task_row_to_dict(row) if row else None
        finally:
            conn.close()


def update_task_info(module: str, info: dict | None, expires_at: datetime) -> None:
    """Store task info and its expiry datetime. info=None keeps the stored info (expiry only)."""
    with _lock:
        conn = _connect()
        try:
            if info is None:
                conn.execute(
                    "UPDATE tasks SET info_expires_at = ?, updated_at = ? WHERE module = ?",
                    (expires_at.isoformat(), time.time(), module),
                )
            else:
                conn.execute(
                    "UPDATE tasks SET info_json = ?, name = ?, info_expires_at = ?, updated_at = ? WHERE module = ?",
                    (_json_dumps(info), info.get("name"), expires_at.isoformat(), time.time(), module),
                )
            conn.commit()
        finally:
            conn.close()


# -----------------------
# Leaderboard
# -----------------------

def get_all_leaderboard_entries(task_name: str) -> list[dict]:
    """Return leaderboard rows for the given task, ordered by score ascending (caller re-sorts as needed)."""
    with _lock:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT id, user_id, input_json, score, solved, timestamp FROM leaderboard "
                "WHERE task_name = ? ORDER BY score ASC",
                (task_name,),
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "user_id": r["user_id"],
                    "input": _json_loads(r["input_json"]),
                    "score": r["score"],
                    "solved": bool(r["solved"]),
                    "timestamp": r["timestamp"],
                }
                for r in rows
            ]
        finally:
            conn.close()


def insert_leaderboard_entry(user_id: str, task_name: str, input: dict, score: float, solved: bool, timestamp: float) -> int:
    """Insert a leaderboard row. Returns the new row id."""
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "INSERT INTO leaderboard (user_id, task_name, input_json, score, solved, timestamp) VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, task_name, _json_dumps(input), score, int(solved), timestamp),
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()


def input_exists_in_leaderboard(task_name: str, input: dict) -> bool:
    """Return True if an entry with exactly this input already exists for the given task."""
    input_str = _json_dumps(input)
    with _lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT 1 FROM leaderboard WHERE task_name = ? AND input_json = ? LIMIT 1",
                (task_name, input_str),
            ).fetchone()
            return row is not None
        finally:
            conn.close()


def trim_leaderboard(task_name: str, max_size: int, minimize: bool) -> None:
    """Keep only the top `max_size` entries for the given task; remove the rest."""
    order = "ASC" if minimize else "DESC"
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                f"""
                DELETE FROM leaderboard WHERE task_name = ? AND id NOT IN (
                    SELECT id FROM leaderboard WHERE task_name = ? ORDER BY score {order} LIMIT ?
                )
                """,
                (task_name, task_name, max_size),
            )
            conn.commit()
        finally:
            conn.close()


def get_job(job_id: str) -> dict | None:
    """Fetch a single job by ID directly from DB."""
    with _lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT job_id, user_id, input_json, status, result_json, created_at, completed_at "
                "FROM jobs WHERE job_id = ?",
                (job_id,)
            ).fetchone()
            if not row:
                return None
            return {
                "job_id": row["job_id"],
                "user_id": row["user_id"],
                "input": _json_loads(row["input_json"]),
                "status": row["status"],
                "result": _json_loads(row["result_json"]),
                "created_at": row["created_at"],
                "completed_at": row["completed_at"],
            }
        finally:
            conn.close()







# -----------------------
# Runs
# -----------------------

RUN_OPEN = "open"
RUN_CLOSED = "closed"
CLOSE_MAX_VALIDATIONS = "max_validations"
CLOSE_TIMEOUT = "timeout"
CLOSE_USER = "user"


class RunLimitError(RuntimeError):
    """Raised when a user reached the open or total run cap for a task."""


def _run_row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "run_id": row["run_id"],
        "user_id": row["user_id"],
        "task_name": row["task_name"],
        "label": row["label"],
        "status": row["status"],
        "close_reason": row["close_reason"],
        "max_validations": int(row["max_validations"]),
        "validations_used": int(row["validations_used"]),
        "timeout_seconds": int(row["timeout_seconds"]),
        "created_at": float(row["created_at"]),
        "closed_at": row["closed_at"],
    }


def create_run(
    run_id: str,
    user_id: str,
    task_name: str,
    label: str | None,
    max_validations: int,
    timeout_seconds: int,
    now: float,
    max_open: int = 0,
    max_total: int = 0,
) -> dict:
    """Atomically check the per user+task run caps (0 = unlimited) and insert an open run.

    Raises RunLimitError when a cap is reached.
    """
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT COUNT(*) AS total, "
                "COALESCE(SUM(CASE WHEN status = ? AND created_at + timeout_seconds > ? THEN 1 ELSE 0 END), 0) AS open "
                "FROM runs WHERE user_id = ? AND task_name = ?",
                (RUN_OPEN, now, user_id, task_name),
            ).fetchone()
            if max_total and int(row["total"]) >= max_total:
                conn.execute("ROLLBACK")
                raise RunLimitError(f"Run limit of {max_total} reached for task '{task_name}'")
            if max_open and int(row["open"]) >= max_open:
                conn.execute("ROLLBACK")
                raise RunLimitError(
                    f"Open run limit of {max_open} reached for task '{task_name}'; close a run first"
                )
            conn.execute(
                "INSERT INTO runs (run_id, user_id, task_name, label, status, max_validations, "
                "validations_used, timeout_seconds, created_at) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (run_id, user_id, task_name, label, RUN_OPEN, max_validations, timeout_seconds, now),
            )
            created = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            conn.execute("COMMIT")
            return _run_row_to_dict(created)
        except RunLimitError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()


def get_run(run_id: str) -> dict | None:
    with _lock:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            return _run_row_to_dict(row) if row else None
        finally:
            conn.close()


def list_runs(user_id: str, task_name: str | None = None, status: str | None = None) -> list[dict]:
    """Runs of a user, newest first, optionally filtered by task and status."""
    sql = "SELECT * FROM runs WHERE user_id = ?"
    params: list[Any] = [user_id]
    if task_name is not None:
        sql += " AND task_name = ?"
        params.append(task_name)
    if status is not None:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY created_at DESC, rowid DESC"
    with _lock:
        conn = _connect()
        try:
            return [_run_row_to_dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()


def close_run(run_id: str, reason: str, now: float) -> bool:
    """Close an open run. Returns True only for the call that actually closed it."""
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "UPDATE runs SET status = ?, close_reason = ?, closed_at = ? WHERE run_id = ? AND status = ?",
                (RUN_CLOSED, reason, now, run_id, RUN_OPEN),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()


def close_expired_runs(now: float) -> int:
    """Close every open run whose created_at + timeout_seconds is reached. Returns count."""
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "UPDATE runs SET status = ?, close_reason = ?, closed_at = created_at + timeout_seconds "
                "WHERE status = ? AND created_at + timeout_seconds <= ?",
                (RUN_CLOSED, CLOSE_TIMEOUT, RUN_OPEN, now),
            )
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()


def try_consume_run_validation(run_id: str, now: float) -> int | None:
    """Atomically take one validation slot of an open, not expired run.

    Returns the new validations_used (the call's sequence number in the run), or
    None if the run is closed, expired or full. Using the last slot closes the run
    with reason 'max_validations'.
    """
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE runs SET validations_used = validations_used + 1 "
                "WHERE run_id = ? AND status = ? AND validations_used < max_validations "
                "AND created_at + timeout_seconds > ?",
                (run_id, RUN_OPEN, now),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                return None
            row = conn.execute(
                "SELECT validations_used, max_validations FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            used = int(row["validations_used"])
            if used >= int(row["max_validations"]):
                conn.execute(
                    "UPDATE runs SET status = ?, close_reason = ?, closed_at = ? WHERE run_id = ?",
                    (RUN_CLOSED, CLOSE_MAX_VALIDATIONS, now, run_id),
                )
            conn.execute("COMMIT")
            return used
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()


def release_run_validation(run_id: str) -> None:
    """Give back one slot (e.g. platform error). Reopens a run closed only because it was full."""
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE runs SET validations_used = validations_used - 1, "
                "status = CASE WHEN close_reason = ? THEN ? ELSE status END, "
                "closed_at = CASE WHEN close_reason = ? THEN NULL ELSE closed_at END, "
                "close_reason = CASE WHEN close_reason = ? THEN NULL ELSE close_reason END "
                "WHERE run_id = ? AND validations_used > 0",
                (CLOSE_MAX_VALIDATIONS, RUN_OPEN, CLOSE_MAX_VALIDATIONS, CLOSE_MAX_VALIDATIONS, run_id),
            )
            conn.commit()
        finally:
            conn.close()
