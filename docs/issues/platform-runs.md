# Proposed GitHub Issues — Run-scoped Validation & Submission (PLAT-1..5)

Terminology: a **task** is a problem (one class in `src/slacathon/tasks/`).

Agreed flow: a team **opens a run** on a task and receives a `run_id`, then calls
`POST /validate` with API key + `run_id` + task parameters. Each run has a maximum
number of validations, set by the application configuration
(`SLACATHON_MAX_VALIDATIONS_PER_RUN`), same default for all tasks.

**Authentication:** every endpoint in these issues requires the API key
(`verify_api_key`). Missing or invalid key → `401`.
When satisfied, the team calls `POST /validate` again with `"submit": true`:
the setting is re-evaluated server-side and the result is placed on the
leaderboard. There is no separate `/submit` endpoint.

---

## Issue 0 — Epic: Run-scoped validation and submission (PLAT-1..5)

**Labels:** `epic`, `api`

Track implementation of platform requirements PLAT-1..PLAT-5.

- [ ] #1 Run creation API (PLAT-2)
- [ ] #2 `/validate` requires `run_id`, validates input before charge (422), no charge on platform errors, no leaderboard write when `submit=false` (PLAT-1, PLAT-2, PLAT-3, PLAT-5)
- [ ] #3 `/validate` with `submit=true` re-evaluates and stores on leaderboard, no write on platform errors (PLAT-1, PLAT-2, PLAT-5)
- [ ] #4 `GET /task` exposes ranges, model version, threshold, remaining quota (PLAT-4)
- [ ] #5 Test coverage for runs and quota rules

---

## Issue 1 — feat(api): add run creation for a task (PLAT-2)

**Labels:** `enhancement`, `api`, `db`

### Description
A team must open a run on a task before validating. The run groups
evaluations so a submission can report how many evaluations its run used.

### API
- `POST /tasks/{task_name}/runs`
  - optional body `{ "label": "<team chosen name>" }`
  - response `201 { "run_id", "task", "max_validations", "validations_used": 0, "created_at" }`
  - `404` unknown task
- `GET /runs/{run_id}` → `{ run_id, task, max_validations, validations_used, remaining, created_at }`
  - `403` if run belongs to another user, `404` if missing
- `GET /runs` → list of the caller's runs (optional `?task=`)

### Acceptance criteria
- [ ] `run_id` is server-generated (UUID), bound to user + task.
- [ ] Max validations per run read from application setting
      `SLACATHON_MAX_VALIDATIONS_PER_RUN` (global default for all tasks).
- [ ] Limit is copied into the run at creation, so config changes do not affect open runs.
- [ ] Run state persisted (survives restart).

### Implementation notes
- `src/slacathon/db.py`: new table
  `runs(run_id TEXT PK, user_id, task_name, label, max_validations, validations_used INT DEFAULT 0, created_at)`
  + helpers `create_run`, `get_run`, `list_runs`, `try_consume_run_validation` (atomic
  `UPDATE runs SET validations_used = validations_used + 1 WHERE run_id=? AND validations_used < max_validations`),
  `release_run_validation`.
- `src/slacathon/settings.py`: add `max_validations_per_run: int` (env `SLACATHON_MAX_VALIDATIONS_PER_RUN`).
- Resolve task via `task_loader.py` registry.

---

## Issue 2 — feat(api): `/validate` requires `run_id`, validates input before charge, no charge on platform errors, default mode never touches leaderboard (PLAT-1, PLAT-2, PLAT-3, PLAT-5)

**Labels:** `enhancement`, `api`, `quota`, `reliability`

### Description
`/validate` evaluates a setting within a run and returns the score. With
`submit` omitted or `false` it must never write to the leaderboard (submission
mode is Issue 3).

Input must be fully checked (schema + task `BOUNDS`) before any quota charge or
run slot consumption. Today invalid input falls into the generic `except` and
returns `500`, and quota is charged before the input check. Note `cuinj`/`fel`
`Input` models use `extra="allow"`, so pydantic alone does not enforce ranges.

Platform or model service errors must not cost the team. Today charges happen
before evaluation (`charge_validation_quota`, `job_manager.py`) and failed
background jobs store a fake `FAILURE_SCORE` result.

### Request
`POST /validate` `{ "run_id": "...", "input": { ...task parameters... }, "submit": false }`
- `submit` optional boolean, default `false`.

### Acceptance criteria
- [ ] Missing `run_id` → `422`.
- [ ] Unknown run → `404`; run owned by another user → `403`.
- [ ] Task resolved from the run (no separate task param needed).
- [ ] Run validation limit reached → `429` with `{ max_validations, validations_used }`.
- [ ] Response includes `job_id`, `run_id`, `validations_used`, `remaining`.
- [ ] `GET /jobs/{job_id}` result includes `run_id`.
- [ ] No leaderboard writes when `submit` is `false`/omitted (test asserts).
- [ ] Check order: API key → run `404`/`403` → pydantic schema → task `BOUNDS`
      per field → consume run slot / charge quota.
- [ ] Invalid input → `422` with per-field errors (name, value, allowed range).
- [ ] On `422`: no quota charge, no run slot consumed (tests assert counts unchanged).
- [ ] Applies for both `submit=false` and `submit=true`.
- [ ] On evaluation exception / model service error: quota charge refunded and run slot released.
- [ ] Job status becomes `failed` with error message (no fake `FAILURE_SCORE`).
- [ ] User errors (`422`) and successful evaluations charge as expected.

### Implementation notes
- `src/slacathon/main.py` `validate()` (~L346): consume run slot atomically,
  store `run_id` on job (`jobs` table column), dispatch to the run's task.
- Reserve-then-commit: reserve run slot + quota on enqueue, commit on success,
  release on failure (`run_validation_job` in `main.py`, `charge_quota` and
  `release_run_validation` in `db.py`).
- Add bounds check helper: iterate task `INPUT_LABELS`/`BOUNDS` pairs, collect
  all violations, raise `HTTPException(422, detail=[...])`. Run it before
  `try_consume_run_validation`.

---

## Issue 3 — feat(api): `/validate` with `submit=true` re-evaluates and stores on leaderboard (PLAT-1, PLAT-2, PLAT-5)

**Labels:** `enhancement`, `api`, `leaderboard`

### Description
Submission reuses `/validate`. When the request carries `"submit": true` the
setting is evaluated again server-side and the result is placed on the
leaderboard, reporting the number of evaluations its run used. The standalone
`/submit` endpoint is removed (or kept as a deprecated alias that forwards to
`/validate` with `submit=true`).

### Request
`POST /validate` `{ "run_id": "...", "input": { ... }, "submit": true }`

### Acceptance criteria
- [ ] Same checks and order as `submit=false` (Issue 2): API key, run ownership (`403`/`404`), input schema/bounds (`422`).
- [ ] Setting re-evaluated server-side; client score never trusted.
- [ ] Leaderboard entry stores `run_id` and `evaluations_used` (= run's `validations_used` at submit time).
- [ ] `/leaderboard` exposes `evaluations_used` per entry.
- [ ] Submission run does not consume a run validation slot (`validations_used` unchanged).
- [ ] Response same shape as validation, plus `submitted: true` and leaderboard entry id.
- [ ] `GET /jobs/{job_id}` result includes `submitted` flag.
- [ ] Platform/model error during submission → `5xx`/`503`, no quota charge, nothing written to leaderboard; job `failed`.

### Implementation notes
- Add `submit: bool = False` to the `/validate` request model in `main.py` `validate()` (~L346).
- Branch in `run_validation_job`: on `submit=True` skip `try_consume_run_validation`, on success write leaderboard row.
- `db.py`: add `run_id`, `evaluations_used` columns to `leaderboard` (migration for existing DB); add `submitted` column to `jobs`.
- Remove or alias existing `submit_result()` (~L278).

---

## Issue 4 — feat(api): `GET /task` exposes ranges, model version, solved threshold, remaining quota (PLAT-4)

**Labels:** `enhancement`, `api`

### Acceptance criteria
- [ ] Response (per task, e.g. `GET /tasks/{task_name}`) includes: `bounds`,
      `model_version`, `solved_threshold`, `max_validations_per_run`.
- [ ] API key required (`401` without it).
- [ ] Includes caller's `remaining_quota` (global user quota) and open runs summary.

### Implementation notes
- Add `MODEL_VERSION` and `SOLVED_THRESHOLD` (or map existing `TARGET`) to task classes.
- Add `Depends(verify_api_key)` to `get_task_info()` (currently public).

---

## Issue 5 — test: coverage for runs and quota rules

**Labels:** `test`

- [ ] `tests/test_runs.py`: create/get/list runs, foreign run 403, limit 429.
- [ ] `/validate` `submit=false` never writes leaderboard; `submit=true` stores `evaluations_used`, does not consume slot.
- [ ] Out-of-range → 422, counts unchanged.
- [ ] Simulated task exception → no charge, job `failed`.
- [ ] `/task` returns all fields with API key; `401` without.
- [ ] Every run/validate/task endpoint returns `401` without API key.

---

## Open questions
0. Later: allow per-task override of the max validations per run?
1. Do runs expire or can a team close a run explicitly?
2. Is `submit=true` allowed when the run has exhausted its validations? (proposed: yes)
3. Can a run be submitted more than once? (proposed: yes, latest/best kept per leaderboard rules)
4. Does the global per-user quota still apply on top of the per-run limit? (proposed: yes)
