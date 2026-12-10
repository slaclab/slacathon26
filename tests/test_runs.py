"""Run API (PLAT-2): create / get / list / close runs, limits, timeout, slot accounting."""

import threading
import time
import uuid

import pytest

from slacathon import db, runs, task_loader
from slacathon.settings import settings

TASK = "fel"


@pytest.fixture
def make_key(app):
    """Create a verified user directly in DB and return its API key."""
    def _make(name: str = "team") -> str:
        key = f"key-{uuid.uuid4()}"
        db.upsert_user(key, f"{name}-{key[-6:]}")
        return key
    return _make


@pytest.fixture
def key(make_key):
    return make_key()


@pytest.fixture(autouse=True)
def registered_tasks(app):
    task_loader.register_tasks()


def _h(k):
    return {"X-API-Key": k}


def _create(client, k, task=TASK, **body):
    return client.post(f"/tasks/{task}/runs", headers=_h(k), json=body or None)


# --- auth -----------------------------------------------------------------

@pytest.mark.parametrize("method,path", [
    ("post", f"/tasks/{TASK}/runs"),
    ("get", "/runs"),
    ("get", "/runs/x"),
    ("post", "/runs/x/close"),
])
def test_requires_api_key(client, method, path):
    assert getattr(client, method)(path).status_code in (401, 422)
    assert getattr(client, method)(path, headers=_h("bad-key")).status_code == 401


# --- create ---------------------------------------------------------------

def test_create_run_defaults(client, key):
    r = _create(client, key, label="try-1")
    assert r.status_code == 201
    run = r.json()
    uuid.UUID(run["run_id"])
    assert run["task"] == TASK and run["label"] == "try-1"
    assert run["status"] == "open" and run["close_reason"] is None
    assert run["max_validations"] == settings.max_validations_per_run
    assert run["validations_used"] == 0 and run["remaining"] == run["max_validations"]
    assert run["timeout_seconds"] == settings.run_timeout_seconds
    assert run["expires_at"] == pytest.approx(run["created_at"] + run["timeout_seconds"])


def test_create_without_body(client, key):
    assert client.post(f"/tasks/{TASK}/runs", headers=_h(key)).status_code == 201


def test_unknown_task_404(client, key):
    assert _create(client, key, task="nope").status_code == 404


def test_unavailable_task_409(client, key):
    db.sync_tasks([{"module": "gone", "name": "Gone", "info": {}, "info_expires_at": None}])
    task_loader.register_tasks()  # "gone" not in code -> not available
    try:
        assert _create(client, key, task="gone").status_code == 409
    finally:
        conn = db._connect()
        conn.execute("DELETE FROM tasks WHERE module = 'gone'")
        conn.commit()
        conn.close()


def test_bad_body_422(client, key):
    assert _create(client, key, extra=1).status_code == 422
    assert _create(client, key, label="x" * 65).status_code == 422


def test_limits_copied_at_creation(client, key, monkeypatch):
    run = _create(client, key).json()
    monkeypatch.setattr(settings, "max_validations_per_run", 3)
    monkeypatch.setattr(settings, "run_timeout_seconds", 5)
    again = client.get(f"/runs/{run['run_id']}", headers=_h(key)).json()
    assert again["max_validations"] == run["max_validations"]
    assert again["timeout_seconds"] == run["timeout_seconds"]
    new = _create(client, key).json()
    assert new["max_validations"] == 3 and new["timeout_seconds"] == 5


def test_task_override(client, key, monkeypatch):
    module = runs.resolve_task(TASK)
    monkeypatch.setattr(module, "MAX_VALIDATIONS_PER_RUN", 7, raising=False)
    monkeypatch.setattr(module, "RUN_TIMEOUT_SECONDS", 42, raising=False)
    run = _create(client, key).json()
    assert run["max_validations"] == 7 and run["timeout_seconds"] == 42


def test_open_run_cap(client, key, monkeypatch):
    monkeypatch.setattr(settings, "max_open_runs_per_user", 2)
    ids = [_create(client, key).json()["run_id"] for _ in range(2)]
    assert _create(client, key).status_code == 429
    client.post(f"/runs/{ids[0]}/close", headers=_h(key))
    assert _create(client, key).status_code == 201


def test_total_run_cap(client, key, monkeypatch):
    monkeypatch.setattr(settings, "max_runs_per_user", 2)
    for _ in range(2):
        run = _create(client, key).json()
        client.post(f"/runs/{run['run_id']}/close", headers=_h(key))
    assert _create(client, key).status_code == 429


# --- read / list / close ----------------------------------------------------

def test_get_own_foreign_missing(client, key, make_key):
    run_id = _create(client, key).json()["run_id"]
    assert client.get(f"/runs/{run_id}", headers=_h(key)).status_code == 200
    assert client.get(f"/runs/{run_id}", headers=_h(make_key("other"))).status_code == 403
    assert client.get("/runs/does-not-exist", headers=_h(key)).status_code == 404


def test_list_filters(client, key):
    a = _create(client, key).json()["run_id"]
    b = _create(client, key, task="cuinj").json()["run_id"]
    client.post(f"/runs/{a}/close", headers=_h(key))

    ids = lambda q="": [r["run_id"] for r in client.get(f"/runs{q}", headers=_h(key)).json()["runs"]]
    assert ids() == [b, a]  # newest first
    assert ids(f"?task={TASK}") == [a]
    assert ids("?status=open") == [b]
    assert ids("?status=closed") == [a]
    assert client.get("/runs?status=weird", headers=_h(key)).status_code == 422


def test_close_idempotent(client, key, make_key):
    run_id = _create(client, key).json()["run_id"]
    assert client.post(f"/runs/{run_id}/close", headers=_h(make_key("x"))).status_code == 403
    first = client.post(f"/runs/{run_id}/close", headers=_h(key)).json()
    assert first["status"] == "closed" and first["close_reason"] == "user"
    assert first["remaining"] == 0 and first["time_left_seconds"] == 0
    second = client.post(f"/runs/{run_id}/close", headers=_h(key)).json()
    assert second == first


# --- timeout ------------------------------------------------------------------

def test_lazy_timeout(client, key, monkeypatch):
    run = _create(client, key).json()
    later = run["expires_at"] + 1
    monkeypatch.setattr(runs.time, "time", lambda: later)
    got = client.get(f"/runs/{run['run_id']}", headers=_h(key)).json()
    assert got["status"] == "closed" and got["close_reason"] == "timeout"
    assert got["closed_at"] == pytest.approx(run["expires_at"])
    # a timed-out run no longer counts as open
    listed = client.get("/runs?status=open", headers=_h(key)).json()["runs"]
    assert run["run_id"] not in [r["run_id"] for r in listed]


def test_sweep_closes_expired(client, key):
    run = _create(client, key).json()
    db.close_expired_runs(run["expires_at"] - 1)
    assert db.get_run(run["run_id"])["status"] == "open"
    assert db.close_expired_runs(run["expires_at"]) >= 1
    stored = db.get_run(run["run_id"])
    assert stored["status"] == "closed" and stored["close_reason"] == "timeout"


def test_expired_runs_do_not_block_open_cap(key, monkeypatch):
    monkeypatch.setattr(settings, "max_open_runs_per_user", 1)
    run = runs.open_run(key, TASK)
    with pytest.raises(db.RunLimitError):
        runs.open_run(key, TASK)
    monkeypatch.setattr(runs.time, "time", lambda: run["created_at"] + run["timeout_seconds"] + 1)
    assert runs.open_run(key, TASK)["status"] == "open"


# --- slot accounting (used by /validate in #23) ---------------------------------

def _db_run(user, max_validations=3, timeout=60, now=None):
    return db.create_run(str(uuid.uuid4()), user, TASK, None, max_validations, timeout,
                         now if now is not None else time.time())


def test_consume_until_full_then_closes(key):
    run = _db_run(key, max_validations=2)
    now = time.time()
    assert db.try_consume_run_validation(run["run_id"], now) == 1
    assert db.try_consume_run_validation(run["run_id"], now) == 2
    stored = db.get_run(run["run_id"])
    assert stored["status"] == "closed" and stored["close_reason"] == "max_validations"
    assert db.try_consume_run_validation(run["run_id"], now) is None


def test_release_reopens_full_run(key):
    run = _db_run(key, max_validations=1)
    db.try_consume_run_validation(run["run_id"], time.time())
    db.release_run_validation(run["run_id"])
    stored = db.get_run(run["run_id"])
    assert stored["validations_used"] == 0 and stored["status"] == "open"
    assert stored["close_reason"] is None and stored["closed_at"] is None


def test_release_keeps_user_closed_run_closed(key):
    run = _db_run(key)
    db.try_consume_run_validation(run["run_id"], time.time())
    db.close_run(run["run_id"], db.CLOSE_USER, time.time())
    db.release_run_validation(run["run_id"])
    stored = db.get_run(run["run_id"])
    assert stored["validations_used"] == 0 and stored["status"] == "closed"


def test_consume_rejects_expired_or_closed(key):
    run = _db_run(key, timeout=10, now=1000.0)
    assert db.try_consume_run_validation(run["run_id"], 1010.0) is None
    other = _db_run(key)
    db.close_run(other["run_id"], db.CLOSE_USER, time.time())
    assert db.try_consume_run_validation(other["run_id"], time.time()) is None


def test_concurrent_consume_never_exceeds_max(key):
    run = _db_run(key, max_validations=10)
    results = []
    def worker():
        for _ in range(5):
            results.append(db.try_consume_run_validation(run["run_id"], time.time()))
    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    granted = sorted(r for r in results if r is not None)
    assert granted == list(range(1, 11))
    assert db.get_run(run["run_id"])["validations_used"] == 10


def test_runs_persist_across_init(key):
    run = _db_run(key)
    db.init_db()
    assert db.get_run(run["run_id"]) == run
