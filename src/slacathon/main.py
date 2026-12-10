import asyncio
import logging
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Depends, Body, Request
from fastapi.responses import RedirectResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, EmailStr

from .captcha import create_challenge, verify_captcha
from .email_service import send_verification_email, send_api_key_email
from .task_loader import load_active_task, list_public_tasks, register_tasks
from .middleware import (
    verify_api_key,
    get_tracker,
    UserSubmissionTracker,
    add_to_leaderboard,
    get_leaderboard,
    get_display_name,
)
from .job_manager import (
    create_job,
    get_job,
    complete_job,
    make_json_safe,
    charge_validation_quota,
    get_quota_info,
)
from .runs_api import router as runs_router
from .settings import settings
from . import db as _db

logger = logging.getLogger(__name__)

_WEB_ROOT = Path(__file__).resolve().parents[2] / "web"
_templates = Jinja2Templates(directory=str(_WEB_ROOT / "page_templates"))


async def _cleanup_loop():
    while True:
        await asyncio.sleep(settings.cleanup_interval_minutes * 60)
        try:
            n = _db.delete_expired_unverified_users()
            if n:
                logger.info(f"Cleanup: removed {n} expired unverified user(s)")
            closed = _db.close_expired_runs(time.time())
            if closed:
                logger.info(f"Cleanup: closed {closed} expired run(s)")
        except Exception:
            logger.exception("Cleanup loop error")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await asyncio.get_running_loop().run_in_executor(None, register_tasks)
    task = asyncio.create_task(_cleanup_loop())
    yield
    task.cancel()


app = FastAPI(root_path=settings.root_path, lifespan=lifespan)
app.include_router(runs_router)
app.mount("/static", StaticFiles(directory=str(_WEB_ROOT / "static")), name="static")

TASK = load_active_task()
logger.info(f"Loaded task: {getattr(TASK, 'TASK_NAME', 'Unknown')}")

landing_page_html = (Path(__file__).resolve().parent.parent.parent / "web/index.html").read_text()
leaderboard_page_html = (Path(__file__).resolve().parent.parent.parent / "web/leaderboard.html").read_text()
team_page_html = (Path(__file__).resolve().parent.parent.parent / "web/team.html").read_text()


# ---------------------------------------------------------------------------
# Registration models
# ---------------------------------------------------------------------------

class RegisterRequest(BaseModel):
    email: EmailStr
    display_name: str
    altcha_payload: str


class VerifyRequest(BaseModel):
    token: str
    altcha_payload: str


class ResendKeyRequest(BaseModel):
    email: EmailStr
    altcha_payload: str


# ---------------------------------------------------------------------------
# Registration endpoints
# ---------------------------------------------------------------------------

@app.get("/captcha-challenge")
async def captcha_challenge():
    return create_challenge()


@app.get("/register", response_class=HTMLResponse)
async def register_page(request: Request):
    return _templates.TemplateResponse(
        request, "register.html.j2",
        {"root_path": settings.root_path},
    )


@app.post("/register", status_code=202)
async def register(body: RegisterRequest):
    verify_captcha(body.altcha_payload)

    existing = _db.get_user_by_email(body.email)
    if existing:
        if existing.get("verified"):
            raise HTTPException(status_code=409, detail="Email already registered")
        _db.delete_user_by_id(existing["api_key"])

    verify_token = secrets.token_urlsafe(32)
    expires_at = time.time() + settings.verify_timeout_hours * 3600
    row_id = _db.create_unverified_user(body.email, body.display_name, verify_token, expires_at)

    verify_url = f"{settings.public_url}/verify?token={verify_token}"
    try:
        await send_verification_email(body.email, verify_url, settings.verify_timeout_hours)
    except Exception:
        logger.exception("Failed to send verification email for %s", body.email)
        _db.delete_user_by_id(row_id)
        raise HTTPException(status_code=503, detail="Email service unavailable. Please try again in a moment.")

    logger.info("Registration initiated for %s", body.email)
    return {"detail": "Check your email — verification link sent"}


@app.get("/verify", response_class=HTMLResponse)
async def verify_page(request: Request, token: str = ""):
    if not token:
        return _templates.TemplateResponse(
            request, "verify.html.j2",
            {"token": "", "root_path": settings.root_path, "error": "Missing verification token"},
        )
    return _templates.TemplateResponse(
        request, "verify.html.j2",
        {"token": token, "root_path": settings.root_path, "error": None},
    )


@app.post("/verify")
async def verify_email(body: VerifyRequest):
    verify_captcha(body.altcha_payload)

    user = _db.get_user_by_token(body.token)
    if not user:
        raise HTTPException(status_code=404, detail="Invalid or expired link")

    if user.get("expires_at") and user["expires_at"] < time.time():
        _db.delete_user_by_id(user["api_key"])
        raise HTTPException(status_code=410, detail="Link expired — please register again")

    api_key = secrets.token_urlsafe(32)
    _db.mark_user_verified(user["api_key"], api_key)

    await send_api_key_email(user["email"], api_key)
    logger.info("Email verified for %s", user["email"])

    return RedirectResponse(url=f"{settings.root_path}/registered", status_code=303)


@app.get("/registered", response_class=HTMLResponse)
async def registered_page(request: Request):
    return _templates.TemplateResponse(
        request, "registered.html.j2",
        {"root_path": settings.root_path},
    )


@app.get("/resend-key", response_class=HTMLResponse)
async def resend_key_page(request: Request):
    return _templates.TemplateResponse(
        request, "resend_key.html.j2",
        {"root_path": settings.root_path},
    )


@app.post("/resend-key", status_code=200)
async def resend_key(body: ResendKeyRequest):
    verify_captcha(body.altcha_payload)
    user = _db.get_user_by_email(body.email)
    if not user or not user.get("verified"):
        raise HTTPException(status_code=404, detail="No verified account found for that email")
    await send_api_key_email(user["email"], user["api_key"])
    logger.info("API key resent for %s", user["email"])
    return {"detail": "API key sent — check your inbox"}


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _extract_input_data(body: dict) -> dict:
    """Shared helper to extract input from either {"input": <obj>} or flat object.
    Supports both wrapped and direct input formats used by clients.
    """
    if "input" in body:
        return body["input"]
    return body


@app.get("/")
async def root():
    logger.info("Root endpoint accessed")
    return HTMLResponse(content=landing_page_html, status_code=200)

@app.get("/board")
async def leaderboard_page():
    logger.info("Leaderboard page accessed")
    return HTMLResponse(content=leaderboard_page_html, status_code=200)

@app.get("/health")
async def health():
    logger.debug("Health check accessed")
    return {"status": "rockin' and rollin'"}


@app.get("/task")
async def get_task_info() -> list[dict]:
    """Public list of registered tasks, one normalized object per task.

    Exactly one entry has active=true. Info is served from the DB cache while
    valid and refreshed from the task module / model service when expired.
    """
    return await asyncio.get_running_loop().run_in_executor(None, list_public_tasks)

@app.get("/team")
async def team_page():
    logger.info("Team page accessed")
    return HTMLResponse(content=team_page_html, status_code=200)

@app.get("/america")
async def america():
    logger.info("America endpoint accessed - redirecting")
    return RedirectResponse("https://www.youtube.com/watch?v=dQw4w9WgXcQ")


@app.get("/history")
async def get_history(
    api_key: str = Depends(verify_api_key),
    tracker: UserSubmissionTracker = Depends(get_tracker)
):
    user = get_display_name(api_key)
    logger.info(f"History request from user: {user}")

    history = tracker.get_recent_submissions(api_key)
    count = tracker.get_submission_count(api_key)

    logger.info(f"Returning {count} submissions for user: {user}")

    return {
        "user": user,
        "total_submissions": count,
        "history": history
    }

@app.get("/leaderboard")
async def view_leaderboard():
    logger.info("Leaderboard API request received")
    board = get_leaderboard()
    
    return {
        "total_entries": len(board),
        "leaderboard": board
    }

@app.post("/submit")
async def submit_result(
    body: dict = Body(...),
    api_key: str = Depends(verify_api_key)
):
    input_data = _extract_input_data(body)
    logger.info(f"Leaderboard submission from user: {get_display_name(api_key)}")
    logger.info(f"Submitted input: {input_data}")
    
    try:
        # charge via single primitive: minimal record for submit path (persisted, counted on restart)
        charge_validation_quota(
            api_key,
            record={"user_id": api_key, "kind": "submit", "created_at": time.time()}
        )

        validated_input = TASK.Input(**input_data)
        result = TASK.validate(validated_input).model_dump()
        logger.info(f"Evaluation result: {result}")
        
        rank = add_to_leaderboard(
            user_id=api_key,
            input=input_data,
            score=result['score'],
            solved=result['solved']
        )
        
        board = get_leaderboard()
        display_name = get_display_name(api_key)
        
        return {
            "submitted": True,
            "user": display_name,
            "score": result['score'],
            "solved": result['solved'],
            "message": result['message'],
            "rank": rank,
            "leaderboard_size": len(board)
        }
        
    except RuntimeError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except Exception as e:
        logger.error(f"Submission error: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error while processing submission")

async def run_validation_job(job_id: str, input_data: dict):
    try:
        logger.info(f"Background job {job_id} starting heavy validation...")
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, lambda d: TASK.validate(d).model_dump(), input_data)
        logger.info(f"Background job {job_id} computation done, applying delay...")

        await asyncio.sleep(1.0)

        complete_job(job_id, result)
        logger.info(f"Background job {job_id} finished and result stored.")
    except Exception as e:
        logger.error(f"Background job {job_id} failed: {e}", exc_info=True)
        job = get_job(job_id)
        if job:
            complete_job(job_id, {
                "solved": False,
                "score": getattr(TASK, "FAILURE_SCORE", 1.0e10),
                "message": f"Job failed: {str(e)}",
                "evaltime": 0.0
            })

@app.post("/validate")
async def validate(
    body: dict = Body(...),
    api_key: str = Depends(verify_api_key),
    tracker: UserSubmissionTracker = Depends(get_tracker)
):
    input_data = _extract_input_data(body)
    logger.info(f"Validation job request received from user: {get_display_name(api_key)}")
    logger.info(f"Submitted input: {input_data}")

    try:
        if isinstance(input_data, dict):
            TASK.Input(**input_data)

        tracker.add_submission(api_key, input_data)

        job_id = create_job(api_key, input_data)

        asyncio.create_task(run_validation_job(job_id, input_data))

        logger.info(f"Validation job {job_id} enqueued for user {get_display_name(api_key)}")

        return {
            "job_id": job_id,
            "status": "processing",
            "message": "Submission recorded. Validation is running in the background (this can take time). Poll GET /jobs/{job_id} to retrieve the result when ready.",
            "quota": get_quota_info(api_key)
        }
    except RuntimeError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Validation job creation error: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to start validation job")


@app.get("/jobs/{job_id}")
async def get_job_status(
    job_id: str,
    api_key: str = Depends(verify_api_key)
):
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.get("user_id") != api_key:
        raise HTTPException(status_code=403, detail="This job belongs to another user")

    response = {
        "job_id": job["job_id"],
        "status": job["status"],
        "created_at": job["created_at"],
        "input": job.get("input"),
    }

    if job["status"] == "completed" and job.get("result"):
        response["result"] = make_json_safe(job["result"])
        response["completed_at"] = job.get("completed_at")

    response["quota"] = get_quota_info(api_key)

    return response



