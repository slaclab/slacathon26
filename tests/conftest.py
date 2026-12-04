import os
import socket
import tempfile
import threading
import time
import pytest
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# Point model-backed tasks at the fake model service. Must run before any task
# module is imported, since task modules read their URL at import time.
FAKE_MODEL_PORT = _free_port()
FAKE_MODEL_BASE = f"http://127.0.0.1:{FAKE_MODEL_PORT}"
os.environ["CUINJ_URL"] = f"{FAKE_MODEL_BASE}/cuinj"
os.environ["FEL_URL"] = f"{FAKE_MODEL_BASE}/fel"


@pytest.fixture(scope="session", autouse=True)
def fake_model_server():
    """Run the fake model service in a background thread for the whole session."""
    import uvicorn
    from slacathon.dev.fake_model import create_app

    server = uvicorn.Server(uvicorn.Config(
        create_app(), host="127.0.0.1", port=FAKE_MODEL_PORT, log_level="warning",
    ))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("fake model server did not start")
        time.sleep(0.05)
    yield FAKE_MODEL_BASE
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture(scope="session")
def tmp_db(tmp_path_factory):
    """Temporary SQLite DB path for the whole test session."""
    d = tmp_path_factory.mktemp("data")
    return str(d / "test_slacathon.db")


@pytest.fixture(scope="session")
def tmp_leaderboard(tmp_path_factory):
    d = tmp_path_factory.mktemp("data")
    return str(d / "test_leaderboard.json")


@pytest.fixture(scope="session")
def app(tmp_db, tmp_leaderboard):
    """FastAPI app wired to temp DB and leaderboard."""
    os.environ["SLACATHON_DB_FILE"] = tmp_db
    os.environ["SLACATHON_LEADERBOARD_FILE"] = tmp_leaderboard
    os.environ["SLACATHON_PUBLIC_URL"] = "http://testserver"
    os.environ["SLACATHON_SMTP_HOST"] = "localhost"
    os.environ["SLACATHON_SMTP_PORT"] = "1025"
    os.environ["SLACATHON_ALTCHA_HMAC_KEY"] = "test-hmac-key"
    # Import after env is set so settings picks up overrides
    from slacathon import db
    db.DB_PATH = tmp_db
    db.init_db()

    from slacathon.main import app as _app
    return _app


@pytest.fixture(scope="session")
def client(app):
    with TestClient(app, raise_server_exceptions=True) as c:
        yield c


@pytest.fixture(autouse=True)
def patch_externals():
    """Suppress real CAPTCHA verification and email sending in every test."""
    with (
        patch("slacathon.main.verify_captcha"),
        patch("slacathon.main.send_verification_email", new_callable=AsyncMock),
        patch("slacathon.main.send_api_key_email", new_callable=AsyncMock),
    ):
        yield
