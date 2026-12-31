import os
import tempfile
from pathlib import Path

import fitz
import pytest

from .fake_gemini import FakeGemini

GEMINI = FakeGemini()
DB = os.environ.get("TEST_DB", "ManualAssistantTest")  # set another name to run test files side by side
TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
# Real SQL Server, separate database. Server settings come from .env; everything else is fixed here.
os.environ.update(APP_ENV="development", SECRET_KEY="t" * 40, DB_NAME=DB, STORAGE_DIR=TMP.name, LOG_DIR=str(Path(TMP.name) / "logs"),
                  GEMINI_API_KEY="test", GEMINI_BASE_URL=GEMINI.url, GEMINI_EMBED_DIMS="64", INDEX_REFRESH_SECONDS="0",
                  MAX_UPLOAD_MB="2", CHAT_PER_MINUTE="100")
# Blank values in the environment would fall back to .env, so Azure is switched off explicitly.
from app.config import settings  # noqa: E402

object.__setattr__(settings(), "azure_search_endpoint", "")
object.__setattr__(settings(), "azure_search_key", "")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402

from app import auth, db, ingest  # noqa: E402
from app.main import app  # noqa: E402

HEADERS = {"X-Requested-With": "manual-assistant"}


def drop():
    master = create_engine(db._url("master"), isolation_level="AUTOCOMMIT")
    with master.connect() as c:
        c.execute(text(f"IF DB_ID('{DB}') IS NOT NULL BEGIN ALTER DATABASE [{DB}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
                       f"DROP DATABASE [{DB}] END"))
    master.dispose()


def make_pdf(path):
    """Two pages: a wiring page with a drawing and caption, and a specification page."""
    d = fitz.open()
    p = d.new_page()
    p.insert_text((60, 60), "Interconnections", fontsize=20)
    for i, line in enumerate(["Connect the 100V speaker line to terminals COM and 100V of the ABC-1000 amplifier.",
                              "Keep the speaker cable away from the mains cable. See Fig. 1 for the complete wiring."]):
        p.insert_text((60, 110 + 16 * i), line, fontsize=10)
    for i in range(6):
        p.draw_rect(fitz.Rect(120 + 40 * i, 250, 150 + 40 * i, 380), width=2)
    p.draw_line((120, 400), (350, 400), width=2)
    p.insert_text((150, 415), "Fig. 1: Speaker wiring", fontsize=10)
    p = d.new_page()
    p.insert_text((60, 60), "Specifications", fontsize=20)
    p.insert_text((60, 110), "ABC-1000 power output is 100 W RMS. Speaker output 4 ohm, 8 ohm, 70V and 100V.", fontsize=10)
    d.save(path)


@pytest.fixture(scope="session", autouse=True)
def database():
    drop()
    db.create_database()
    db.migrate()
    auth.create_user("admin@example.com", "admin password 1", "admin")
    for n in ("one", "two"):
        auth.create_user(f"{n}@example.com", "user password 12")
    yield
    db.engine().dispose()
    drop()


@pytest.fixture(scope="session")
def server(database):
    with TestClient(app, raise_server_exceptions=False):
        yield app


def sign_in(server, name):
    c = TestClient(server, headers=HEADERS, raise_server_exceptions=False)
    password = "admin password 1" if name == "admin" else "user password 12"
    assert c.post("/api/login", json={"email": f"{name}@example.com", "password": password}).status_code == 200
    return c


@pytest.fixture(scope="session")
def admin(server):
    return sign_in(server, "admin")


@pytest.fixture(scope="session")
def user(server):
    return sign_in(server, "one")


@pytest.fixture(scope="session")
def other(server):
    return sign_in(server, "two")


@pytest.fixture(scope="session")
def manual(admin):
    path = Path(TMP.name) / "ABC-1000_OM.pdf"
    make_pdf(path)
    r = admin.post("/api/documents", files={"file": (path.name, path.read_bytes(), "application/pdf")})
    assert r.status_code == 200, r.text
    assert ingest.work_once()
    doc = db.one("SELECT * FROM documents WHERE id = :d", d=r.json()["id"])
    assert doc["status"] == "ready", doc["error"]
    return doc


@pytest.fixture
def gemini():
    GEMINI.script, GEMINI.requests, GEMINI.fail = [], [], False
    yield GEMINI
    GEMINI.fail = False
