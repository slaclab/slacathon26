from datetime import datetime, timedelta, timezone

import pytest

from slacathon import db, task_loader
from slacathon.tasks import base, cuinj


@pytest.fixture
def registered(app):
    """Fresh registration of code tasks against the session DB."""
    task_loader.register_tasks()
    return {r["module"]: r for r in db.list_tasks_db()}


def _past() -> datetime:
    return datetime.now(timezone.utc) - timedelta(seconds=1)


def test_ids_stable_across_restarts(registered):
    task_loader.register_tasks()
    again = {r["module"]: r["id"] for r in db.list_tasks_db()}
    assert again == {m: r["id"] for m, r in registered.items()}


def test_missing_task_marked_not_available_and_revived(registered):
    entries = [{"module": m, "name": r["name"], "info": r["info"], "info_expires_at": None}
               for m, r in registered.items()]
    db.sync_tasks(entries + [{"module": "old_task", "name": "Old", "info": {"name": "Old"}, "info_expires_at": None}])
    old_id = db.get_task_by_module("old_task")["id"]

    task_loader.register_tasks()  # old_task no longer in code
    old = db.get_task_by_module("old_task")
    assert old["status"] == db.TASK_NOT_AVAILABLE and old["id"] == old_id
    assert all(db.get_task_by_module(m)["status"] == db.TASK_AVAILABLE for m in registered)

    db.sync_tasks([{"module": "old_task", "name": "Old", "info": {"name": "Old"}, "info_expires_at": None}])
    revived = db.get_task_by_module("old_task")
    assert revived["status"] == db.TASK_AVAILABLE and revived["id"] == old_id
    task_loader.register_tasks()


def test_registry_expiry_is_datetime(registered):
    row = registered["cuinj"]
    assert isinstance(row["info_expires_at"], datetime)
    assert row["info_expires_at"] > datetime.now(timezone.utc)
    assert db.get_task_by_id(row["id"])["module"] == "cuinj"


def test_valid_info_served_from_db(registered, monkeypatch):
    calls = []
    monkeypatch.setattr(cuinj, "info", lambda: calls.append(1) or {"name": "x"})
    info = task_loader.get_task_info(db.get_task_by_module("cuinj"))
    assert calls == []
    assert info["model"]["available"] is True


def test_expired_info_refetched_and_stored(registered, monkeypatch):
    db.update_task_info("cuinj", None, _past())
    fresh = {**registered["cuinj"]["info"], "marker": "refetched"}
    monkeypatch.setattr(cuinj, "info", lambda: fresh)

    info = task_loader.get_task_info(db.get_task_by_module("cuinj"))
    assert info["marker"] == "refetched"
    row = db.get_task_by_module("cuinj")
    assert row["info"]["marker"] == "refetched"
    assert row["info_expires_at"] > datetime.now(timezone.utc) + timedelta(seconds=30)


def test_expired_and_model_down_keeps_old_value(registered, monkeypatch):
    db.update_task_info("cuinj", None, _past())
    down = base.fetch_model_info(cuinj.session, "http://127.0.0.1:1/cuinj", timeout=0.5)
    assert down["available"] is False and down["errors"]
    monkeypatch.setattr(cuinj, "info", lambda: {**registered["cuinj"]["info"], "model": down, "marker": "bad"})

    info = task_loader.get_task_info(db.get_task_by_module("cuinj"))
    assert "marker" not in info
    row = db.get_task_by_module("cuinj")
    assert "marker" not in row["info"]
    assert row["info_expires_at"] > datetime.now(timezone.utc)
