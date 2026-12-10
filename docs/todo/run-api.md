# Plan: Run API only (#22, PLAT-2)

## Context
`/validate` (#23) and submissions (#24) need runs; runs not in code yet. This step adds
**only the run API**. Submissions (suite of 5 runs, scoring, leaderboard) deferred.
From slides: run = sequence of model calls with **fixed budget** (500), **total cap on runs**
per team; user adds a **timeout**. Expiry is **computed from stored `created_at` +
`timeout_seconds`** (no `expires_at` column).

## 1. Settings — `src/slacathon/settings.py` (`SLACATHON_` prefix)
- `max_validations_per_run: int = 500`
- `run_timeout_seconds: int = 3600`
- `max_open_runs_per_user: int = 4` (0 = unlimited)
- `max_runs_per_user: int = 500` (total per user per task, TBD; 0 = unlimited)
Optional task overrides via `getattr(module, "MAX_VALIDATIONS_PER_RUN"/"RUN_TIMEOUT_SECONDS",
settings.x)` (documented in `tasks/base.py`, not required attrs). Add vars to
`kubernetes/base` configmap.

## 2. DB — `src/slacathon/db.py` (`init_db` executescript, style of `charge_quota`)
```sql
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  task_name TEXT NOT NULL,               -- task module (matches /task "module")
  label TEXT,
  status TEXT NOT NULL DEFAULT 'open',   -- open | closed
  close_reason TEXT,                     -- max_validations | timeout | user
  max_validations INTEGER NOT NULL,      -- copied at creation
  validations_used INTEGER NOT NULL DEFAULT 0,
  timeout_seconds INTEGER NOT NULL,      -- copied at creation
  created_at REAL NOT NULL,              -- expiry = created_at + timeout_seconds
  closed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_runs_user ON runs(user_id, task_name, status);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status, created_at);
```
Helpers:
- `create_run(user_id, task_name, label, max_validations, timeout_seconds, now, max_open, max_total)`
  — `BEGIN IMMEDIATE`, count open / total for user+task, `RuntimeError` on cap, insert.
- `get_run(run_id)`, `list_runs(user_id, task_name=None, status=None)` newest first.
- `close_run(run_id, reason, now) -> bool` — `WHERE status='open'` (closes exactly once).
- `close_expired_runs(now) -> int` — `WHERE status='open' AND created_at + timeout_seconds <= ?`.
- `try_consume_run_validation(run_id, now) -> int | None` — atomic UPDATE guarded by
  `status='open' AND validations_used < max_validations AND created_at + timeout_seconds > now`;
  auto-close `max_validations` when last slot used. `release_run_validation(run_id)`.
  Built + unit-tested now, wired into `/validate` in #23.

## 3. Service — new `src/slacathon/runs.py`
- `resolve_task(task_name)`: `task_loader.discover_tasks()` + `db.get_task_by_module`;
  unknown → `LookupError`, not available → `ValueError`.
- `open_run(user_id, task_name, label)`: limits task override → settings; `db.create_run`.
- `load_run(run_id, user_id)`: 404/403; if open and `now >= created_at + timeout_seconds`
  → `close_run(timeout)` (lazy expiry).
- `run_view(run, now)`: adds `remaining`, `expires_at` (computed), `time_left_seconds`.

## 4. API — `APIRouter` in `src/slacathon/runs_api.py`, `include_router` in `main.py`
All need `verify_api_key` (401). DB calls via `run_in_executor` like `/task`.
| Method | Path | Body/query | OK | Errors |
|---|---|---|---|---|
| POST | `/tasks/{task_name}/runs` | `{label?: str≤64}` (`extra="forbid"`) | 201 run | 404 unknown task, 409 unavailable, 429 open/total cap, 422 body |
| GET | `/runs` | `?task=&status=open\|closed` | 200 `{runs:[...]}` | 422 |
| GET | `/runs/{run_id}` | – | 200 run | 403, 404 |
| POST | `/runs/{run_id}/close` | – | 200 run (`user`); already closed → 200 unchanged | 403, 404 |

Run object:
```json
{"run_id":"uuid","task":"fel","label":"try-1","status":"open","close_reason":null,
 "max_validations":500,"validations_used":0,"remaining":500,"timeout_seconds":3600,
 "created_at":0.0,"expires_at":3600.0,"time_left_seconds":3600,"closed_at":null}
```

## 5. Timeout sweep — `main.py` `_cleanup_loop` (L42)
Call `close_expired_runs(time.time())` each tick; lazy close covers between ticks.

## 6. Docs
`docs/api/endpoints.md` (endpoints, object, lifecycle open → closed by
max_validations|timeout|user), `docs/getting-started/configuration.md` (new vars),
`docs/issues/platform-runs.md` (tick Issue 1, resolve open question 1).

## 7. Tests — `tests/test_runs.py` (reuse `client` + registration helper)
401 every endpoint; create 201 uuid + settings limits; unknown task 404; bad body 422;
limits copied (change settings after create); task override; own 200 / foreign 403 /
missing 404; list filters; close + idempotent; timeout via monkeypatched `time.time`
(lazy + sweep, `expires_at = created_at + timeout`); open cap and total cap 429;
DB: consume stops at max + auto-close, release, consume on expired → None, threaded
consume never exceeds max; persistence after re-`init_db()`.

## 8. Delivery
Branch `feature/run-management`. Commits: `feat(db): add runs table and helpers`,
`feat(api): add run endpoints (#22)`, `test(runs): cover run lifecycle and limits`,
`docs(api): document run endpoints`. Then summary comment on #22.

## Verification
```bash
pip install -e '.[dev]' && pytest
kubectl kustomize kubernetes/overlays/dev
SLACATHON_RUN_TIMEOUT_SECONDS=20 PYTHONPATH=src uvicorn slacathon.main:app --reload
curl -XPOST -H "X-API-Key: $K" localhost:8000/tasks/fel/runs -d '{"label":"t"}'
curl -H "X-API-Key: $K" localhost:8000/runs/<id>   # after 20s → closed/timeout
```
