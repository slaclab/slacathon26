"""
Active task loaded via SLACATHON_ACTIVE_TASK (settings / env / .env, default "flat_beam").

Task modules must provide: Input, Result, TASK_NAME, INPUT_LABELS, BOUNDS, TARGET, MINIMIZE,
FAILURE_SCORE, MAX_VALIDATIONS_PER_USER, validate, info.
See tasks/base.py .
"""

import importlib
import logging
import pkgutil
from datetime import datetime, timedelta, timezone
from types import ModuleType

from . import db as _db
from .settings import settings
from .tasks.base import base_info

logger = logging.getLogger(__name__)

# Expiry used after a failed model fetch, so we retry sooner than the normal TTL.
_RETRY_SECONDS = 30

REQUIRED_ATTRS = [
    "Input", "Result", "TASK_NAME", "INPUT_LABELS", "BOUNDS", "TARGET", "MINIMIZE",
    "FAILURE_SCORE", "MAX_VALIDATIONS_PER_USER", "validate", "info",
]
_NON_TASK_MODULES = {"base"}

_loaded_task: ModuleType | None = None
_modules: dict[str, ModuleType] = {}


def check_task_module(module: ModuleType, task_name: str) -> None:
    """Raise RuntimeError if the module does not implement the task interface."""
    for attr in REQUIRED_ATTRS:
        if not hasattr(module, attr):
            raise RuntimeError(
                f"Task 'slacathon.tasks.{task_name}' missing required '{attr}'. "
                "See slacathon/tasks/base.py for the expected interface."
            )
    for attr in ("validate", "info"):
        if not callable(getattr(module, attr)):
            raise RuntimeError(f"Task 'slacathon.tasks.{task_name}' attribute '{attr}' must be callable.")


def load_active_task() -> ModuleType:
    """Load (and cache) the active task module exactly once to avoid duplicate heavy init (e.g. fort.1)."""
    global _loaded_task
    if _loaded_task is not None:
        return _loaded_task
    task_name = settings.active_task.strip().lower()
    try:
        module = importlib.import_module(f"slacathon.tasks.{task_name}")
    except ImportError as e:
        raise RuntimeError(
            f"Could not load task 'slacathon.tasks.{task_name}'. "
            f"Ensure src/slacathon/tasks/{task_name}.py exists. Error: {e}"
        )

    check_task_module(module, task_name)

    _loaded_task = module
    # Apply task MAX to job_manager so direct use of core (without main) sees the task value
    try:
        from . import job_manager
        if hasattr(module, "MAX_VALIDATIONS_PER_USER"):
            job_manager.set_max_validations_per_user(getattr(module, "MAX_VALIDATIONS_PER_USER"))
    except Exception:
        pass
    return module


def discover_tasks() -> dict[str, ModuleType]:
    """Import every valid task module in slacathon.tasks, keyed by module name."""
    from . import tasks as tasks_pkg

    found: dict[str, ModuleType] = {}
    for mod_info in sorted(pkgutil.iter_modules(tasks_pkg.__path__), key=lambda m: m.name):
        name = mod_info.name
        if mod_info.ispkg or name.startswith("_") or name in _NON_TASK_MODULES:
            continue
        try:
            module = importlib.import_module(f"slacathon.tasks.{name}")
            check_task_module(module, name)
        except Exception:
            logger.exception("Skipping invalid task module '%s'", name)
            continue
        found[name] = module
    return found


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _info_failed(info: dict) -> bool:
    model = info.get("model")
    return isinstance(model, dict) and not model.get("available", False)


def _fetch_info(module: ModuleType) -> dict:
    try:
        return dict(module.info())
    except Exception as e:
        logger.exception("info() failed for task '%s'", module.__name__)
        fallback = base_info(module)
        fallback["model"] = {"available": False, "errors": {"info": str(e)}}
        return fallback


def register_tasks() -> None:
    """Startup: register code tasks in DB (stable numeric id); mark missing ones not available."""
    global _modules
    _modules = discover_tasks()
    expires = _now() + timedelta(seconds=settings.task_info_ttl_seconds)
    entries = []
    for name, module in _modules.items():
        info = _fetch_info(module)
        entries.append({
            "module": name,
            "name": info.get("name"),
            "info": info,
            "info_expires_at": _now() + timedelta(seconds=_RETRY_SECONDS) if _info_failed(info) else expires,
        })
    _db.sync_tasks(entries)
    logger.info("Registered tasks: %s", ", ".join(_modules) or "none")


def get_task_info(row: dict) -> dict:
    """Return task info for a DB task row, refreshing from the module when expired."""
    if row["status"] != _db.TASK_AVAILABLE:
        return row["info"] or {}
    expires = row["info_expires_at"]
    if row["info"] and expires is not None and expires > _now():
        return row["info"]

    module = _modules.get(row["module"])
    if module is None:
        return row["info"] or {}

    info = _fetch_info(module)
    if _info_failed(info) and row["info"]:
        # Model unreachable: keep last good value, retry soon.
        _db.update_task_info(row["module"], None, _now() + timedelta(seconds=_RETRY_SECONDS))
        return row["info"]
    ttl = _RETRY_SECONDS if _info_failed(info) else settings.task_info_ttl_seconds
    _db.update_task_info(row["module"], info, _now() + timedelta(seconds=ttl))
    return info


_INTERNAL_KEYS = ("model", "model_url", "info_expires_at")


def public_task_view(entry: dict) -> dict:
    """Task entry as exposed by GET /task: drop internal model/cache details."""
    return {k: v for k, v in entry.items() if k not in _INTERNAL_KEYS}


def list_public_tasks() -> list[dict]:
    """GET /task payload: one public object per registered task, ordered by id."""
    return [public_task_view(t) for t in list_tasks()]


def list_tasks() -> list[dict]:
    """All registered tasks (including not available ones) with their current info."""
    if not _modules:
        register_tasks()
    active = settings.active_task.strip().lower()
    result = []
    for row in _db.list_tasks_db():
        entry = dict(get_task_info(row))
        fresh = _db.get_task_by_module(row["module"]) or row
        entry.update({
            "id": row["id"],
            "module": row["module"],
            "status": row["status"],
            "active": row["module"] == active,
            "info_expires_at": fresh["info_expires_at"].isoformat() if fresh["info_expires_at"] else None,
        })
        result.append(entry)
    return result
