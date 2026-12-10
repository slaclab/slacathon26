# Plan: Runs + run-scoped `/validate` + run-level submission (#22, #23, #24)

## Context
#25 (`GET /task`) done. Next: `/validate` must work inside a **run** (#23) and submission
must go through runs (#24). Runs (#22) not implemented yet, so included here.
New requirement from user: each run has **fixed max iterations** and a **timeout**; run
**closes** when either hit. Comments on #23/#24 (pluflou) add: per-task setting for whether
out-of-bounds (422) consumes a slot, per-team cap on concurrent `/validate` (default 4),
per-team-per-task submission cap (default 500), per-call response with objective value, mean
of last N, calls used, score so far, leaderboard row = team, submission id, final intensity,
calls used, score.
Decision: **submit flag set at run open** (`POST /tasks/{task}/runs {submit:true}`); run is
scored from its recorded calls **when it closes**; leaderboard row written at close. Drops
per-call `submit` on `/validate`.
Note: PDF/screenshot from Desktop were unreadable (macOS permission) — plan built from issues.

## Data model (`src/slacathon/db.py`, in `init_db` + ALTER migrations)
- New `runs` table: `run_id TEXT PK, user_id, task_name, label, submit INT, status TEXT
  ('open'|'closed'), close_reason ('max_validations'|'timeout'|'user'), max_validations INT,
  validations_used INT DEFAULT 0, timeout_seconds INT, created_at REAL, expires_at REAL,
  closed_at REAL, score REAL, best_value REAL, calls_to_best INT, leaderboard_id INT`.
- `jobs`: add `run_id TEXT`, `seq INT` (call index in run), `status` gets `'failed'`.
- `leaderboard`: add `run_id`, `evaluations_used`, `final_value` (ALTER if missing).
- Helpers: `create_run`, `get_run`, `list_runs`, `try_consume_run_validation` (atomic
  `UPDATE ... SET validations_used=validations_used+1 WHERE run_id=? AND status='open' AND
  validations_used<max_validations AND expires_at>?` returning new count = seq),
  `release_run_validation`, `close_run(run_id, reason, score fields)` (conditional on
  `status='open'` so close happens once), `list_expired_open_runs(now)`,
  `count_running_jobs(user_id)`, `count_submit_runs(user_id, task)`,
  `refund_quota(job_id)` (delete `quota_charges` row), `list_run_results(run_id)`.

## Settings (`settings.py`, `SLACATHON_` prefix)
`max_validations_per_run=100`, `run_timeout_seconds=3600`, `max_concurrent_validations=4`,
`max_submissions_per_task=500`, `run_score_last_n=10`. Task module may override
`MAX_VALIDATIONS_PER_RUN`, `RUN_TIMEOUT_SECONDS`, `SCORE_LAST_N`,
`OUT_OF_BOUNDS_CONSUMES_SLOT=False` (read via `getattr` fallback to settings; add to
`Task` protocol in `tasks/base.py` as optional). Limits **copied into run at creation**.

## Run API (new `src/slacathon/runs.py` router, include in `main.py`; all `verify_api_key`)
- `POST /tasks/{task}/runs` body `{label?, submit?: false}` → 201 run object. 404 unknown/
  unavailable task (use `task_loader` registry / `get_task_by_module`). Submit run: 429 if
  `count_submit_runs >= max_submissions_per_task`.
- `GET /runs?task=&status=`, `GET /runs/{id}` (403/404), `POST /runs/{id}/close` (user
  close; triggers scoring). Run object: `run_id, task, label, submit, status, close_reason,
  max_validations, validations_used, remaining, timeout_seconds, expires_at, created_at,
  closed_at, score, quota`.
- Lazy close: any read/validate of a run with `expires_at<=now` closes it (`timeout`).
  Plus sweep in existing `_cleanup_loop` (`main.py:42`) via `list_expired_open_runs`.

## `/validate` (`main.py:342`) — new order
1. API key. 2. body `{run_id (required→422), input}`; `submit` in body → ignored/422
   (document). 3. `get_run` → 404/403; lazy-timeout; closed → 409 `{status, close_reason}`.
4. Task from `run.task_name` via `task_loader` (replaces global `TASK`).
5. Concurrency cap: `count_running_jobs(user) >= max_concurrent_validations` → 429.
6. Schema + bounds check: new helper `check_bounds(task, data)` in `tasks/base.py` iterating
   `INPUT_LABELS`/`BOUNDS`, also rejects unknown/missing keys; collect all → 422
   `[{name, value, min, max}]`. If task `OUT_OF_BOUNDS_CONSUMES_SLOT`: consume slot + record
   job as `failed/out_of_bounds` before returning 422 (no model call, no global quota).
7. `try_consume_run_validation` → 429 `{max_validations, validations_used}` if full.
8. Charge global quota (`charge_validation_quota`, `job_manager.py`); on 429 release slot.
9. `create_job(..., run_id, seq)`; spawn `run_validation_job`. Response: `job_id, run_id,
   seq, status, validations_used, remaining, expires_at, quota`.
- `run_validation_job` (`main.py:320`): evaluate with run's task. On exception **or** task
  service error → job `failed` + message, `refund_quota`, `release_run_validation`; no fake
  `FAILURE_SCORE`. Fix `fel.py`/`cuinj.py` to **raise** on service error (not return 1e10)
  so platform errors are distinguishable. On success: result enriched with run stats
  (`seq, validations_used, value` (objective output = -score for fel), `mean_last_n`,
  `best_so_far`, `score_so_far`) computed from `list_run_results`. If
  `validations_used == max_validations` and no jobs pending → `close_run('max_validations')`.
- `GET /jobs/{id}` (`main.py:379`): add `run_id`, `seq`, `failed` status + `error`.
- Remove `/submit` (`main.py:274`) — return 410 pointing to runs; update `/history` if
  relies on it.

## Scoring at close (new `score_run(task, results)` in `tasks/base.py`, task may override `score_run`)
Default: over completed jobs ordered by `seq`: `final_value = mean(last N scores)`,
`best = min/max per MINIMIZE`, `calls_to_best = first seq reaching within tolerance of best`.
Run `score = final_value` (score frame), stored on run. If `run.submit` and ≥1 completed
job → `insert_leaderboard_entry(..., run_id, evaluations_used=validations_used,
final_value, score)`; store `leaderboard_id` on run. `/leaderboard` (`main.py:264`,
`get_leaderboard`) exposes `team, submission_id(run_id), final_value, evaluations_used,
score, solved`. Note: leaderboard dedup by input (`input_exists_in_leaderboard`) no
longer applies for run entries — store best input of run for reference.

## Docs / clients
Update `docs/api/endpoints.md`, `docs/issues/platform-runs.md` (decisions + open
questions resolved), `clients/*` example to open run → validate loop → poll jobs,
`web/leaderboard.html` new columns.

## Tests (`tests/test_runs.py`, extend `conftest.py` fixtures with fake model)
create/get/list runs, foreign 403, unknown 404, 401 without key; limits copied at creation;
429 when full; timeout closes run (monkeypatch time) → 409; user close; 422 bounds with
counts unchanged, and with `OUT_OF_BOUNDS_CONSUMES_SLOT=True` slot consumed; task
exception → job `failed`, quota refunded, slot released; concurrency cap 429; non-submit
run never writes leaderboard; submit run writes one row at close with `evaluations_used`;
submission cap 429; restart persistence (re-init DB).

## Delivery
Branch `feature/run-management`, commits: `feat(db): add runs table`, `feat(api): add run
endpoints (#22)`, `feat(api): run-scoped /validate (#23)`, `feat(api): score runs and
submit at close (#24)`, `docs`, `test`. Post summary comment on #23/#24 explaining the
run-level submit choice.

## Verification
`pip install -e '.[dev]' && pytest`; manual: start fake model + `PYTHONPATH=src uvicorn
slacathon.main:app --reload`, curl: open run (max 3, timeout 30s) → 3 validates → 4th 429
→ run closed; submit run → `/leaderboard` row; wait timeout → 409.
