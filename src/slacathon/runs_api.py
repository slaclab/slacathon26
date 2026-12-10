"""HTTP endpoints for runs (PLAT-2). All endpoints require the API key."""

import asyncio
from functools import partial
from typing import Literal

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import db as _db
from . import runs
from .middleware import verify_api_key

router = APIRouter(tags=["runs"])


class CreateRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str | None = Field(default=None, max_length=64)


async def _call(fn, *args, **kwargs):
    """Run blocking DB work off the event loop, mapping domain errors to HTTP."""
    try:
        return await asyncio.get_running_loop().run_in_executor(None, partial(fn, *args, **kwargs))
    except (runs.RunNotFound, runs.TaskNotFound) as e:
        raise HTTPException(status_code=404, detail=str(e))
    except runs.RunForbidden as e:
        raise HTTPException(status_code=403, detail=str(e))
    except runs.TaskUnavailable as e:
        raise HTTPException(status_code=409, detail=str(e))
    except _db.RunLimitError as e:
        raise HTTPException(status_code=429, detail=str(e))


@router.post("/tasks/{task_name}/runs", status_code=201)
async def create_run(
    task_name: str,
    body: CreateRunRequest | None = Body(default=None),
    api_key: str = Depends(verify_api_key),
):
    label = body.label if body else None
    run = await _call(runs.open_run, api_key, task_name, label)
    return runs.run_view(run)


@router.get("/runs")
async def list_runs(
    task: str | None = None,
    status: Literal["open", "closed"] | None = None,
    api_key: str = Depends(verify_api_key),
):
    items = await _call(runs.list_user_runs, api_key, task, status)
    return {"runs": [runs.run_view(r) for r in items]}


@router.get("/runs/{run_id}")
async def get_run(run_id: str, api_key: str = Depends(verify_api_key)):
    return runs.run_view(await _call(runs.load_run, run_id, api_key))


@router.post("/runs/{run_id}/close")
async def close_run(run_id: str, api_key: str = Depends(verify_api_key)):
    return runs.run_view(await _call(runs.close_user_run, run_id, api_key))
