from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import db, embeddings, ingest
from app.config import Settings

from .conftest import HEADERS, sign_in
from .fake_gemini import call
from .test_agent import ask


def test_everything_needs_sign_in(server, manual):
    c = TestClient(server, headers=HEADERS)
    assert c.get("/healthz").status_code == 200 and c.get("/readyz").status_code == 200
    for path in ("/api/me", "/api/conversations", "/api/documents", "/api/users", f"/files/{manual['id']}/p1.jpg"):
        assert c.get(path).status_code == 401, path
    assert c.post("/api/chat", json={"question": "x"}).status_code == 401


def test_users_cannot_administer(user):
    for path in ("/api/documents", "/api/specs", "/api/reviews", "/api/users"):
        assert user.get(path).status_code == 403
    assert user.post("/api/documents", files={"file": ("a.pdf", b"%PDF-1")}).status_code == 403


def test_cross_site_requests_are_refused(server):
    c = sign_in(server, "one")
    del c.headers["X-Requested-With"]
    assert c.post("/api/chat", json={"question": "x"}).status_code == 403


def test_forged_and_revoked_sessions(server, admin):
    c = sign_in(server, "two")
    good = c.cookies["session"]
    head, body, sig = good.split(".")
    c.cookies.set("session", f"{head}.{body}.{'A' * len(sig)}", domain="testserver.local", path="/")
    assert TestClient(server, headers=HEADERS, cookies={"session": f"{head}.{body}.{'A' * len(sig)}"}).get("/api/me").status_code == 401
    uid = next(u["id"] for u in admin.get("/api/users").json() if u["email"] == "two@example.com")
    assert TestClient(server, cookies={"session": good}).get("/api/me").status_code == 200
    admin.patch(f"/api/users/{uid}", json={"active": False})
    assert TestClient(server, cookies={"session": good}).get("/api/me").status_code == 401
    admin.patch(f"/api/users/{uid}", json={"active": True})


def test_login_is_throttled(server):
    c = TestClient(server, headers=HEADERS)
    body = {"email": "nobody@example.com", "password": "wrong"}
    assert [c.post("/api/login", json=body).status_code for _ in range(6)] == [401] * 5 + [429]


def test_conversations_are_private(server, user, gemini, manual):
    gemini.script = [call(("submit_answer", {"kind": "chat", "answer": "Hello"}))]
    cid, m, _ = ask(user, "hi")
    two = sign_in(server, "two")
    assert two.get(f"/api/conversations/{cid}").status_code == 404
    assert two.delete(f"/api/conversations/{cid}").status_code == 404
    assert two.post("/api/chat", json={"question": "x", "conversation": cid}).status_code == 404
    assert two.post(f"/api/messages/{m['id']}/rating", json={"rating": 1}).status_code == 404
    assert user.post(f"/api/messages/{m['id']}/rating", json={"rating": -1}).status_code == 200
    assert db.one("SELECT reason FROM reviews WHERE message_id = :m", m=m["id"])
    assert user.delete(f"/api/conversations/{cid}").status_code == 200


def test_uploads_are_checked(admin, manual):
    def send(name, data):
        return admin.post("/api/documents", files={"file": (name, data)}).status_code
    assert send("a.pdf", b"hello") == 400
    assert send("a.pdf", b"") == 400
    assert send("a.pdf", b"%PDF-1.4" + b"0" * 3_000_000) == 413
    assert send("again.pdf", ingest.pdf_path(manual["id"]).read_bytes()) == 409


def test_file_paths_cannot_escape(user, manual):
    for name in ("..%2f..%2fpdfs%2fx.pdf", "ocr_p1.json", "p1.jpg.bak"):
        assert user.get(f"/files/{manual['id']}/{name}").status_code == 404


def test_broken_pdf_is_retried_then_failed(admin, manual, monkeypatch):
    monkeypatch.setattr(ingest.time, "sleep", lambda _: None)
    doc = admin.post("/api/documents", files={"file": ("broken.pdf", b"%PDF-1.4 not really")}).json()["id"]
    for _ in range(3):
        assert ingest.work_once()
    row = db.one("SELECT status, error FROM documents WHERE id = :d", d=doc)
    assert row["status"] == "failed" and row["error"]
    assert admin.delete(f"/api/documents/{doc}").status_code == 200 and not ingest.pdf_path(doc).exists()


def test_each_document_is_claimed_once(manual):
    for i in range(6):
        db.run("INSERT INTO documents (id, name, status) VALUES (:d, 'x', 'queued')", d=f"{i:016x}")
    try:
        with ThreadPoolExecutor(8) as pool:
            got = [j["id"] for j in pool.map(lambda _: ingest.claim(), range(12)) if j]
        assert len(got) == len(set(got)) and len(got) <= 6
        while j := ingest.claim():
            got.append(j["id"])
        assert sorted(got) == [f"{i:016x}" for i in range(6)]
        db.run("UPDATE documents SET lease_until = DATEADD(hour, -1, SYSUTCDATETIME()) WHERE id = :d", d=f"{3:016x}")
        assert ingest.claim()["id"] == f"{3:016x}"  # its worker died
    finally:
        db.run("DELETE FROM documents WHERE name = 'x'")


def test_vectors_refresh_when_the_model_changes(manual):
    db.run("UPDATE documents SET embed_model = 'old' WHERE id = :d", d=manual["id"])
    assert ingest.work_once() and not ingest.work_once()
    assert db.one("SELECT embed_model FROM documents WHERE id = :d", d=manual["id"])["embed_model"] == embeddings.model_id()


def test_specs_import(admin, manual):
    def send(text):
        return admin.post("/api/specs", files={"file": ("s.csv", text.encode("utf-8-sig"))})
    assert send("product,name,value,source\nABC-1000,Power,100 W,p2\n").json() == {"imported": 1}
    assert send("product,name,value\nABC 1000,Power,120 W\n").status_code == 200
    assert [s["value"] for s in admin.get("/api/specs").json()] == ["120 W"]
    assert send("product,name,value\nnothing,Power,\n").status_code == 400


def test_password_change_signs_out_other_devices(server, admin):
    admin.post("/api/users", json={"email": "three@example.com", "password": "first password"})
    a, b = (TestClient(server, headers=HEADERS) for _ in range(2))
    for c in (a, b):
        assert c.post("/api/login", json={"email": "three@example.com", "password": "first password"}).status_code == 200
    assert a.post("/api/password", json={"current": "wrong", "new": "second password"}).status_code == 400
    assert a.post("/api/password", json={"current": "first password", "new": "short"}).status_code == 400
    assert a.post("/api/password", json={"current": "first password", "new": "second password"}).status_code == 200
    assert a.get("/api/me").status_code == 200 and b.get("/api/me").status_code == 401


def test_weak_secret_is_refused():
    with pytest.raises(ValueError, match="SECRET_KEY"):
        Settings(secret_key="short")
