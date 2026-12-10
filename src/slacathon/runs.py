"""Run lifecycle: a run is a sequence of validations of one task by one user.

Each run gets a fixed validation budget and a timeout, copied from the task
module (MAX_VALIDATIONS_PER_RUN / RUN_TIMEOUT_SECONDS) or settings at creation.
Expiry is derived from the stored creation time: created_at + timeout_seconds.
"""

import time
import uuid
from types import ModuleType

from . import db as _db
from . import task_loader
from .settings import settings


class RunNotFound(LookupError):
    pass


class RunForbidden(PermissionError):
    pass


class TaskNotFound(LookupError):
    pass


class TaskUnavailable(ValueError):
    pass


def resolve_task(task_name: str) -> ModuleType:
    """Task module for a registered, available task (by module name)."""
    row = _db.get_task_by_module(task_name)
    if row is None:
        raise TaskNotFound(f"Unknown task '{task_name}'")
    module = task_loader.discover_tasks().get(task_name)
    if row["status"] != _db.TASK_AVAILABLE or module is None:
        raise TaskUnavailable(f"Task '{task_name}' is not available")
    return module


def run_limits(module: ModuleType) -> tuple[int, int]:
    """(max_validations, timeout_seconds) for a new run of this task."""
    max_validations = int(getattr(module, "MAX_VALIDATIONS_PER_RUN", settings.max_validations_per_run))
    timeout_seconds = int(getattr(module, "RUN_TIMEOUT_SECONDS", settings.run_timeout_seconds))
    return max_validations, timeout_seconds


def expires_at(run: dict) -> float:
    return run["created_at"] + run["timeout_seconds"]


def open_run(user_id: str, task_name: str, label: str | None = None) -> dict:
    module = resolve_task(task_name)
    max_validations, timeout_seconds = run_limits(module)
    return _db.create_run(
        run_id=str(uuid.uuid4()),
        user_id=user_id,
        task_name=task_name,
        label=label,
        max_validations=max_validations,
        timeout_seconds=timeout_seconds,
        now=time.time(),
        max_open=settings.max_open_runs_per_user,
        max_total=settings.max_runs_per_user,
    )


def _expire_if_due(run: dict, now: float) -> dict:
    """Lazy expiry: close an open run whose timeout has passed."""
    if run["status"] == _db.RUN_OPEN and now >= expires_at(run):
        _db.close_run(run["run_id"], _db.CLOSE_TIMEOUT, expires_at(run))
        run = _db.get_run(run["run_id"]) or run
    return run


def load_run(run_id: str, user_id: str) -> dict:
    run = _db.get_run(run_id)
    if run is None:
        raise RunNotFound("Run not found")
    if run["user_id"] != user_id:
        raise RunForbidden("This run belongs to another user")
    return _expire_if_due(run, time.time())


def list_user_runs(user_id: str, task_name: str | None = None, status: str | None = None) -> list[dict]:
    now = time.time()
    runs = [_expire_if_due(r, now) for r in _db.list_runs(user_id, task_name)]
    return [r for r in runs if status is None or r["status"] == status]


def close_user_run(run_id: str, user_id: str) -> dict:
    run = load_run(run_id, user_id)
    if run["status"] == _db.RUN_OPEN:
        _db.close_run(run_id, _db.CLOSE_USER, time.time())
        run = _db.get_run(run_id) or run
    return run


def run_view(run: dict, now: float | None = None) -> dict:
    """Public representation of a run."""
    now = time.time() if now is None else now
    exp = expires_at(run)
    is_open = run["status"] == _db.RUN_OPEN
    return {
        "run_id": run["run_id"],
        "task": run["task_name"],
        "label": run["label"],
        "status": run["status"],
        "close_reason": run["close_reason"],
        "max_validations": run["max_validations"],
        "validations_used": run["validations_used"],
        "remaining": max(0, run["max_validations"] - run["validations_used"]) if is_open else 0,
        "timeout_seconds": run["timeout_seconds"],
        "created_at": run["created_at"],
        "expires_at": exp,
        "time_left_seconds": max(0.0, exp - now) if is_open else 0.0,
        "closed_at": run["closed_at"],
    }
