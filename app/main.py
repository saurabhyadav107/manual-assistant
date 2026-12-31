"""Web API. Run with: uvicorn app.main:app"""
import csv
import hashlib
import io
import json
import logging
import re
import shutil
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from . import agent, auth, db, embeddings, index, logs
from .config import ROOT, settings
from .extract import models_in
from .ingest import files_dir, pdf_path

logs.setup("api")
log = logging.getLogger("api")


@asynccontextmanager
async def lifespan(_):
    s = settings()
    for d in ("pdfs", "files"):
        (s.storage_dir / d).mkdir(parents=True, exist_ok=True)
    log.info("answers: %s, embeddings: %s", s.gemini_model if s.gemini_api_key else "search only (no GEMINI_API_KEY)", embeddings.model_id())
    try:
        index.snapshot(fresh=True)
    except Exception:
        log.exception("could not build the search index at startup")
    yield


app = FastAPI(title="Manual Assistant", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

HEADERS = {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
           "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"}


@app.middleware("http")
async def guard(request: Request, call_next):
    # A cross-site page cannot add this header, so it cannot use a signed-in person's cookie to change anything.
    if request.method not in ("GET", "HEAD") and request.headers.get("x-requested-with") != "manual-assistant":
        response = JSONResponse({"detail": "Request not allowed"}, 403)
    else:
        response = await call_next(request)
    for k, v in HEADERS.items():
        response.headers.setdefault(k, v)
    if settings().production:
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(Exception)
async def unexpected(request, exc):
    log.exception("error on %s %s", request.method, request.url.path, exc_info=exc)
    return JSONResponse({"detail": "Something went wrong. Please try again."}, 500)


# ---------- health and pages ----------

@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/readyz")
def readyz():
    try:
        db.one("SELECT v FROM meta WHERE k = 'index_version'")
    except Exception:
        raise HTTPException(503, "Database is not ready")
    return {"ok": True}


@app.get("/")
def home():
    return FileResponse(ROOT / "static" / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


@app.get("/files/{doc}/{name}")
def manual_file(doc: str, name: str, user=Depends(auth.current_user)):
    if not re.fullmatch(r"[0-9a-f]{16}", doc) or not re.fullmatch(r"p\d+(_f\d+\.png|\.jpg)", name):
        raise HTTPException(404)
    path = files_dir(doc) / name
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, headers={"Cache-Control": "private, max-age=3600"})


# ---------- sign in ----------

class Login(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)


class NewPassword(BaseModel):
    current: str = Field(max_length=200)
    new: str = Field(max_length=200)


def _me(u):
    return {"email": u["email"], "role": u["role"], "ai": bool(settings().gemini_api_key)}


@app.post("/api/login")
def login(body: Login, request: Request, response: Response):
    return _me(auth.login(body.email, body.password, request, response))


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(auth.COOKIE, path="/")
    return {"ok": True}


@app.get("/api/me")
def me(user=Depends(auth.current_user)):
    return _me(user)


@app.post("/api/password")
def change_password(body: NewPassword, response: Response, user=Depends(auth.current_user)):
    row = db.one("SELECT * FROM users WHERE id = :i", i=user["id"])
    if not auth.bcrypt.checkpw(body.current.encode()[:72], row["password_hash"].encode()):
        raise HTTPException(400, "The current password is wrong")
    try:
        hashed = auth.hash_password(body.new)
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.run("UPDATE users SET password_hash = :p, token_version = token_version + 1 WHERE id = :i", p=hashed, i=user["id"])
    auth.start_session({**row, "token_version": row["token_version"] + 1}, response)  # other devices are signed out
    return {"ok": True}


# ---------- chat ----------

class Question(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    conversation: str | None = Field(None, pattern=r"^[0-9a-f]{32}$")


class Rating(BaseModel):
    rating: Literal[-1, 1]


def _own_conversation(cid, user):
    if not db.one("SELECT id FROM conversations WHERE id = :c AND user_id = :u", c=cid, u=user["id"]):
        raise HTTPException(404, "Conversation not found")


@app.get("/api/conversations")
def conversations(user=Depends(auth.current_user)):
    return db.rows("SELECT TOP (50) id, title FROM conversations WHERE user_id = :u ORDER BY created DESC", u=user["id"])


@app.get("/api/conversations/{cid}")
def conversation(cid: str, user=Depends(auth.current_user)):
    _own_conversation(cid, user)
    return [{"id": m["id"], "role": m["role"], "content": m["content"], "rating": m["rating"], **_public(m["payload"])}
            for m in db.rows("SELECT id, role, content, payload, rating FROM messages WHERE conversation = :c ORDER BY id", c=cid)]


@app.delete("/api/conversations/{cid}")
def delete_conversation(cid: str, user=Depends(auth.current_user)):
    _own_conversation(cid, user)
    db.run("DELETE FROM conversations WHERE id = :c", c=cid)
    return {"ok": True}


def _public(payload):
    """What the page needs; token counts and the tool trace stay on the server."""
    p = json.loads(payload) if payload else {}
    return {k: p[k] for k in ("mode", "kind", "notice", "sources", "figures", "review") if k in p}


@app.post("/api/chat")
def chat(body: Question, user=Depends(auth.current_user)):
    s, question = settings(), body.question.strip()
    if not question:
        raise HTTPException(400, "Type a question")
    n = db.one("""SELECT COUNT(*) AS day, COUNT(CASE WHEN m.created > DATEADD(minute, -1, SYSUTCDATETIME()) THEN 1 END) AS minute
        FROM messages m JOIN conversations c ON c.id = m.conversation
        WHERE c.user_id = :u AND m.role = 'user' AND m.created > DATEADD(day, -1, SYSUTCDATETIME())""", u=user["id"])
    if n["minute"] >= s.chat_per_minute or n["day"] >= s.chat_per_day:
        raise HTTPException(429, "You have reached the question limit. Please wait and try again.")
    if body.conversation:
        _own_conversation(body.conversation, user)
    cid = body.conversation or uuid.uuid4().hex
    history = db.rows("SELECT role, content FROM (SELECT TOP (8) id, role, content FROM messages WHERE conversation = :c "
                      "ORDER BY id DESC) x ORDER BY id", c=cid)
    with db.tx() as c:
        if not body.conversation:
            db.run("INSERT INTO conversations (id, user_id, title) VALUES (:c, :u, :t)", c, c=cid, u=user["id"], t=question[:120])
        db.run("INSERT INTO messages (conversation, role, content) VALUES (:c, 'user', :q)", c, c=cid, q=question)

    def stream():
        yield json.dumps({"conversation": cid}) + "\n"
        try:
            for event in agent.answer(question, history):
                if "step" in event:
                    yield json.dumps(event, ensure_ascii=False) + "\n"
                    continue
                r = event["result"]
                mid = _save_answer(cid, r)  # saved first, so the answer is kept even if the browser disconnects mid-stream
                pieces = _pieces(r["answer"])
                pause = min(0.03, 2.5 / max(len(pieces), 1))
                for piece in pieces:  # the checked answer goes out a few words at a time, so the page fills in live
                    yield json.dumps({"delta": piece}, ensure_ascii=False) + "\n"
                    time.sleep(pause)
                yield json.dumps({"message": {"id": mid, "role": "assistant", "content": r["answer"], "rating": None,
                                              **_public(json.dumps(r))}}, ensure_ascii=False) + "\n"
        except Exception:
            log.exception("chat failed")
            yield json.dumps({"error": "Something went wrong. Please try again."}) + "\n"

    return StreamingResponse(stream(), media_type="application/x-ndjson", headers={"X-Accel-Buffering": "no"})


def _pieces(text, words=3):
    parts = re.findall(r"\S+\s*|\s+", text)
    return ["".join(parts[i:i + words]) for i in range(0, len(parts), words)]


def _save_answer(cid, r):
    payload = {k: v for k, v in r.items() if k != "answer"}
    with db.tx() as c:
        mid = db.one("INSERT INTO messages (conversation, role, content, payload) OUTPUT inserted.id VALUES (:c, 'assistant', :a, :p)",
                     c, c=cid, a=r["answer"], p=json.dumps(payload, ensure_ascii=False))["id"]
        if r.get("review"):
            db.run("INSERT INTO reviews (message_id, reason) VALUES (:m, :r)", c, m=mid, r=r["review"])
    return mid


@app.post("/api/messages/{mid}/rating")
def rate(mid: int, body: Rating, user=Depends(auth.current_user)):
    with db.tx() as c:
        if not db.run("""UPDATE m SET rating = :r FROM messages m JOIN conversations c ON c.id = m.conversation
                WHERE m.id = :m AND m.role = 'assistant' AND c.user_id = :u""", c, r=body.rating, m=mid, u=user["id"]):
            raise HTTPException(404)
        if body.rating < 0 and not db.one("SELECT id FROM reviews WHERE message_id = :m AND status = 'open'", c, m=mid):
            db.run("INSERT INTO reviews (message_id, reason) VALUES (:m, 'Marked as not helpful by the user')", c, m=mid)
    return {"ok": True}


# ---------- administration ----------

@app.get("/api/documents")
def documents(_=Depends(auth.admin)):
    return db.rows("SELECT id, name, status, error, pages, figures, ocr_pages FROM documents ORDER BY created DESC, name")


@app.post("/api/documents")
def upload(file: UploadFile, user=Depends(auth.admin)):
    name = Path((file.filename or "manual.pdf").replace("\\", "/")).name[:260]
    limit, digest, size = settings().max_upload_mb * 1024 * 1024, hashlib.sha256(), 0
    with tempfile.NamedTemporaryFile(dir=settings().storage_dir, suffix=".part", delete=False) as tmp:
        try:
            while block := file.file.read(1024 * 1024):
                if not size and b"%PDF-" not in block[:1024]:
                    raise HTTPException(400, f"{name} is not a PDF")
                size += len(block)
                if size > limit:
                    raise HTTPException(413, f"{name} is larger than {settings().max_upload_mb} MB")
                digest.update(block)
                tmp.write(block)
            if not size:
                raise HTTPException(400, f"{name} is empty")
            tmp.close()
            doc = digest.hexdigest()[:16]  # the same file twice is the same document
            old = db.one("SELECT name FROM documents WHERE id = :d", d=doc)
            if old:
                raise HTTPException(409, f"{name} was already uploaded as {old['name']}")
            shutil.move(tmp.name, pdf_path(doc))
            try:
                db.run("INSERT INTO documents (id, name, status, uploaded_by) VALUES (:d, :n, 'queued', :u)", d=doc, n=name, u=user["id"])
            except IntegrityError:
                raise HTTPException(409, f"{name} was already uploaded")
            log.info("uploaded %s (%d KB) as %s by %s, queued for the worker", name, size // 1024, doc, user["email"])
        except HTTPException as e:
            log.warning("upload of %s rejected: %s", name, e.detail)
            raise
        finally:
            tmp.close()
            Path(tmp.name).unlink(missing_ok=True)
    return {"id": doc, "name": name}


@app.post("/api/documents/{doc}/retry")
def retry(doc: str, _=Depends(auth.admin)):
    if not db.run("UPDATE documents SET status = 'queued', attempts = 0, error = NULL WHERE id = :d AND status IN ('failed', 'ready')", d=doc):
        raise HTTPException(409, "This manual is already being processed")
    return {"ok": True}


@app.delete("/api/documents/{doc}")
def delete_document(doc: str, _=Depends(auth.admin)):
    with db.tx() as c:
        if not db.run("DELETE FROM documents WHERE id = :d AND status <> 'processing'", c, d=doc):
            raise HTTPException(409, "Not found, or still being processed")
        db.bump_index(c)
    if settings().use_azure:
        from . import azure_index
        azure_index.delete(doc)
    shutil.rmtree(files_dir(doc), ignore_errors=True)
    pdf_path(doc).unlink(missing_ok=True)
    index.snapshot(fresh=True)
    return {"ok": True}


@app.get("/api/specs")
def specs(_=Depends(auth.admin)):
    return db.rows("SELECT id, product, name, value, source FROM specs ORDER BY product, name")


@app.post("/api/specs")
def import_specs(file: UploadFile, user=Depends(auth.admin)):
    """CSV with the columns product, name, value, source. Existing rows are updated."""
    try:
        reader = csv.DictReader(io.StringIO(file.file.read(5_000_000).decode("utf-8-sig")))
        lines = [{(k or "").strip().lower(): (v or "").strip() if isinstance(v, str) else "" for k, v in row.items()} for row in reader]
    except (UnicodeDecodeError, csv.Error):
        raise HTTPException(400, "Save the file as CSV UTF-8 and try again")
    problems, good = [], []
    for n, r in enumerate(lines, 2):
        key = next(iter(models_in(r.get("product", ""))), None)
        if not key or not r.get("name") or not r.get("value"):
            problems.append(f"Line {n}: product (such as CMA-5400), name and value are required")
        else:
            good.append(dict(p=r["product"][:60], k=key, n=r["name"][:120], v=r["value"][:400], s=r.get("source", "")[:300], u=user["id"]))
    if problems or not good:
        raise HTTPException(400, "Nothing was imported. " + ("; ".join(problems[:5]) or "The file has no rows."))
    with db.tx() as c:
        for g in good:
            if not db.run("UPDATE specs SET product = :p, value = :v, source = :s, checked_by = :u, updated = SYSUTCDATETIME() "
                          "WHERE product_key = :k AND name = :n", c, **g):
                db.run("INSERT INTO specs (product, product_key, name, value, source, checked_by) VALUES (:p, :k, :n, :v, :s, :u)", c, **g)
    return {"imported": len(good)}


@app.delete("/api/specs/{sid}")
def delete_spec(sid: int, _=Depends(auth.admin)):
    db.run("DELETE FROM specs WHERE id = :i", i=sid)
    return {"ok": True}


class Close(BaseModel):
    note: str = Field("", max_length=2000)


@app.get("/api/reviews")
def reviews(_=Depends(auth.admin)):
    return db.rows("""SELECT TOP (200) r.id, r.reason, r.created, m.content AS answer, u.email,
        (SELECT TOP (1) q.content FROM messages q WHERE q.conversation = m.conversation AND q.id < m.id AND q.role = 'user' ORDER BY q.id DESC) AS question
        FROM reviews r JOIN messages m ON m.id = r.message_id JOIN conversations c ON c.id = m.conversation JOIN users u ON u.id = c.user_id
        WHERE r.status = 'open' ORDER BY r.created DESC""")


@app.post("/api/reviews/{rid}/close")
def close_review(rid: int, body: Close, user=Depends(auth.admin)):
    if not db.run("UPDATE reviews SET status = 'closed', note = :n, closed_by = :u WHERE id = :i AND status = 'open'", n=body.note, u=user["id"], i=rid):
        raise HTTPException(404)
    return {"ok": True}


class NewUser(BaseModel):
    email: str = Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    password: str = Field(max_length=200)
    role: Literal["admin", "user"] = "user"


class UserChange(BaseModel):
    active: bool


@app.get("/api/users")
def users(_=Depends(auth.admin)):
    return db.rows("SELECT id, email, role, active FROM users ORDER BY email")


@app.post("/api/users")
def add_user(body: NewUser, _=Depends(auth.admin)):
    try:
        auth.create_user(body.email, body.password, body.role)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.patch("/api/users/{uid}")
def change_user(uid: int, body: UserChange, user=Depends(auth.admin)):
    if uid == user["id"]:
        raise HTTPException(400, "You cannot change your own account here")
    db.run("UPDATE users SET active = :a, token_version = token_version + 1 WHERE id = :i", a=body.active, i=uid)
    return {"ok": True}
