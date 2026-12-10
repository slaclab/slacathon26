# API Endpoints

All paths are relative to the base URL (e.g. `http://localhost:8000/slacathon26`).

---

## Public — no auth

### `GET /health`

Liveness probe. Used by Kubernetes readiness/liveness probes.

**Response 200**
```json
{"status": "rockin' and rollin'"}
```

---

### `GET /task`

Public. Returns **an array** with one normalized object per registered task,
ordered by `id`. Includes tasks whose module is no longer present
(`status: "not available"`). Exactly one entry has `active: true`: the task
selected by `SLACATHON_TASK`, the one `/validate` and `/submit` evaluate.

Task info is cached in the database (`tasks` table) and served from there while
valid (`SLACATHON_TASK_INFO_TTL_SECONDS`, default 60). When expired it is
rebuilt from the task module and, for model-backed tasks, from the model service
(`/model/info`, `/inputs`, `/outputs`). If the model service is unreachable the
last good value is kept and a retry is scheduled after 30 s. Raw model payloads
are never exposed here.

**Response 200**
```json
[
  {
    "id": 2,
    "module": "fel",
    "name": "FEL Pulse Intensity",
    "status": "available",
    "active": true,
    "model_version": "22",
    "inputs": [
      {"name": "QUAD:LI29:401:BCTRL", "min": 11.776640892028809, "max": 14.72998332977295, "default": 13.422246932983398, "unit": null}
    ],
    "outputs": [
      {"name": "hxr_pulse_intensity", "unit": null}
    ],
    "objective": {
      "target": -4.0,
      "minimize": true,
      "failure_score": 1e10,
      "output": "hxr_pulse_intensity"
    },
    "limits": {"max_validations_per_user": 10000},
    "parameter_labels": ["QUAD:LI29:401:BCTRL"],
    "bounds": [[11.776640892028809, 14.72998332977295]],
    "target": -4.0,
    "minimize": true,
    "failure_score": 1e10,
    "max_validations_per_user": 10000,
    "input_schema": {
      "type": "object",
      "properties": {
        "QUAD:LI29:401:BCTRL": {"type": "number", "minimum": 11.776640892028809, "maximum": 14.72998332977295, "default": 13.422246932983398}
      },
      "required": ["QUAD:LI29:401:BCTRL"],
      "additionalProperties": false
    },
    "result_schema": { ... }
  }
]
```

| Field | Meaning |
|---|---|
| `id` | Stable numeric id assigned at registration (persisted in DB) |
| `module` | Python module under `slacathon.tasks` (`cuinj`, `fel`, `flat_beam`) |
| `name` | Human-readable task name (`TASK_NAME`) |
| `status` | `available`, or `not available` when the module is gone |
| `active` | `true` for the task currently evaluated by `/validate` / `/submit` |
| `model_version` | Version reported by the model service, else module `MODEL_VERSION`, else `null` |
| `inputs` | Tunable parameters. `name`/`min`/`max` from the task module (`INPUT_LABELS`/`BOUNDS`); `default`/`unit` from the model service when available, else pydantic default / `null` |
| `outputs` | Model outputs (`name`, `unit`); `[{"name": "score"}]` for pure-code tasks |
| `objective` | Scoring in **score frame**: `target`, `minimize`, `failure_score` from the module; `output` names the model output the score is derived from, or `null` |
| `limits` | Quota limits (`max_validations_per_user`) |
| `input_schema` | JSON schema for the `/validate` input object, one bounded `number` per input, no extra keys |
| `result_schema` | JSON schema of the evaluation result |
| `parameter_labels`, `bounds`, `target`, `minimize`, `failure_score`, `max_validations_per_user` | Legacy flat keys, same values as `inputs` / `objective` / `limits` |

Clients should pick the entry with `active: true`:
```python
tasks = requests.get(f"{base}/task").json()
task = next(t for t in tasks if t["active"])
labels, bounds = task["parameter_labels"], task["bounds"]
```

---

### `GET /leaderboard`

Returns the current top-15 leaderboard.

**Response 200**
```json
{
  "total_entries": 3,
  "leaderboard": [
    {
      "user": "Alice",
      "input": {"q1": 1.2, "q2": -0.5, "q3": 0.8, "d2": 0.3, "d3": 0.1},
      "score": 0.00002,
      "solved": false,
      "timestamp": 1720000000.0
    }
  ]
}
```

---

### `GET /captcha-challenge`

Returns an Altcha proof-of-work challenge. Required by registration forms.

---

## Registration

### `GET /register`

Returns the HTML registration form.

### `POST /register`

Submit registration request. Sends a verification email.

**Request body**
```json
{
  "email": "user@example.com",
  "display_name": "Alice",
  "altcha_payload": "<solved captcha string>"
}
```

**Response 202**
```json
{"detail": "Check your email — verification link sent"}
```

**Errors**

| Status | Condition |
|---|---|
| 409 | Email already registered and verified |
| 422 | Invalid email or missing fields |
| 503 | SMTP server unreachable |

---

### `GET /verify?token=<token>`

Returns the email verification HTML form.

### `POST /verify`

Complete email verification. On success, sends an API key email and redirects to `/registered`.

**Request body**
```json
{
  "token": "<token from email link>",
  "altcha_payload": "<solved captcha string>"
}
```

**Response** — `303` redirect to `/registered`.

**Errors**

| Status | Condition |
|---|---|
| 404 | Token not found |
| 410 | Token expired (re-register) |

---

### `GET /resend-key`

Returns the API key resend HTML form.

### `POST /resend-key`

Resend API key to a verified email address.

**Request body**
```json
{
  "email": "user@example.com",
  "altcha_payload": "<solved captcha string>"
}
```

**Response 200**
```json
{"detail": "API key sent — check your inbox"}
```

---

## Protected — `X-API-Key` required

### Runs

A **run** is a sequence of validations of one task by one user. Every run has a
fixed validation budget (`max_validations`) and a timeout (`timeout_seconds`),
both copied into the run at creation from the task module
(`MAX_VALIDATIONS_PER_RUN`, `RUN_TIMEOUT_SECONDS`) or from settings, so later
config changes never affect existing runs. The run expires at
`created_at + timeout_seconds`.

Lifecycle: `open` → `closed`, with `close_reason`:

| `close_reason` | When |
|---|---|
| `max_validations` | the last validation slot is used |
| `timeout` | `now >= created_at + timeout_seconds` (closed on next read and by the cleanup loop) |
| `user` | `POST /runs/{run_id}/close` |

Caps per user and task: `SLACATHON_MAX_OPEN_RUNS_PER_USER` open runs and
`SLACATHON_MAX_RUNS_PER_USER` runs in total (`429` when reached).

Run object:

```json
{
  "run_id": "6f1c2e0a-...",
  "task": "fel",
  "label": "try-1",
  "status": "open",
  "close_reason": null,
  "max_validations": 500,
  "validations_used": 0,
  "remaining": 500,
  "timeout_seconds": 3600,
  "created_at": 1765400000.0,
  "expires_at": 1765403600.0,
  "time_left_seconds": 3600.0,
  "closed_at": null
}
```

`remaining` and `time_left_seconds` are `0` once the run is closed.

#### `POST /tasks/{task_name}/runs`

Open a run. `task_name` is the task `module` from `GET /task`. Body optional:
`{"label": "<= 64 chars"}` (unknown fields rejected).

| Status | Meaning |
|---|---|
| `201` | run object |
| `404` | unknown task |
| `409` | task registered but not available |
| `422` | invalid body |
| `429` | open-run or total-run cap reached |

#### `GET /runs?task=<module>&status=open|closed`

Caller's runs, newest first: `{"runs": [<run>, ...]}`.

#### `GET /runs/{run_id}`

`200` run object, `403` run of another user, `404` unknown run.

#### `POST /runs/{run_id}/close`

Close the run (`close_reason: "user"`). Closing an already closed run returns
it unchanged. `403` / `404` as above.

### `POST /validate`

Submit parameter inputs for asynchronous evaluation. Returns a `job_id` immediately; poll `GET /jobs/{job_id}` for results.

**Request body** — flat dict or wrapped:
```json
{"input": {"q1": 1.5, "q2": -2.0, "q3": 0.5, "d2": 1.0, "d3": 0.8}}
```
or directly:
```json
{"q1": 1.5, "q2": -2.0, "q3": 0.5, "d2": 1.0, "d3": 0.8}
```

**Response 200**
```json
{
  "job_id": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
  "status": "processing",
  "message": "Submission recorded. Poll GET /jobs/{job_id} to retrieve the result when ready.",
  "quota": {"used": 42, "limit": 10000, "remaining": 9958}
}
```

**Errors**

| Status | Condition |
|---|---|
| 401 | Missing or invalid `X-API-Key` |
| 422 | Input fields fail schema validation |
| 429 | Quota exhausted |

---

### `GET /jobs/{job_id}`

Poll for job result.

**Response 200 — processing**
```json
{
  "job_id": "...",
  "status": "processing",
  "created_at": 1720000000.0,
  "input": {"q1": 1.5, ...},
  "quota": {"used": 42, "limit": 10000, "remaining": 9958}
}
```

**Response 200 — completed**
```json
{
  "job_id": "...",
  "status": "completed",
  "created_at": 1720000000.0,
  "completed_at": 1720000002.1,
  "input": {"q1": 1.5, ...},
  "result": {
    "score": 0.000012,
    "solved": false,
    "message": "Objective is 0.000012, expected minimal (less than 1e-4)",
    "evaltime": 0.002
  },
  "quota": {"used": 42, "limit": 10000, "remaining": 9958}
}
```

**Errors**

| Status | Condition |
|---|---|
| 403 | Job belongs to a different user |
| 404 | Job not found |

---

### `POST /submit`

Evaluate inputs and, if not a duplicate, add to the leaderboard.

**Request body** — same format as `/validate`.

**Response 200**
```json
{
  "submitted": true,
  "user": "Alice",
  "score": 0.000012,
  "solved": false,
  "message": "Objective is 0.000012, expected minimal (less than 1e-4)",
  "rank": 3,
  "leaderboard_size": 3
}
```

`rank` is `null` if the submission was a duplicate (identical input vector already on the board).

---

### `GET /history`

Returns the last `max_queries_per_user` (default 10) submitted input vectors for the authenticated user (in-memory, resets on restart).

**Response 200**
```json
{
  "user": "Alice",
  "total_submissions": 5,
  "history": [
    {"q1": 1.5, "q2": -2.0, "q3": 0.5, "d2": 1.0, "d3": 0.8}
  ]
}
```
