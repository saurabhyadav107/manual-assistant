"""Background worker: turns uploaded PDFs into searchable passages and drawings.

Run with: python -m app.ingest. Any number of workers may run; each document is claimed by one.
"""
import json
import logging
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

from . import db, embeddings, logs
from .config import ROOT, settings

log = logging.getLogger("ingest")
MAX_ATTEMPTS = 3


def pdf_path(doc):
    return settings().storage_dir / "pdfs" / f"{doc}.pdf"


def files_dir(doc):
    return settings().storage_dir / "files" / doc


def claim():
    """Take the oldest waiting document, or one whose worker died. Returns None when idle."""
    lease = settings().extract_timeout_seconds + 900
    with db.tx() as c:
        db.run("UPDATE documents SET status = 'failed', error = 'Stopped after repeated failures' "
               "WHERE status = 'processing' AND lease_until < SYSUTCDATETIME() AND attempts >= :n", c, n=MAX_ATTEMPTS)
        return db.one("""
            WITH next AS (SELECT TOP (1) * FROM documents WITH (UPDLOCK, READPAST, ROWLOCK)
                WHERE status = 'queued' OR (status = 'processing' AND lease_until < SYSUTCDATETIME()) ORDER BY created)
            UPDATE next SET status = 'processing', attempts = attempts + 1, error = NULL,
                lease_until = DATEADD(second, :s, SYSUTCDATETIME())
            OUTPUT inserted.id, inserted.name, inserted.attempts""", c, s=lease)


def read_pdf(doc):
    """Extract in a separate process, so a damaged or huge PDF cannot take the worker down."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "pages.json"
        done = subprocess.run([sys.executable, "-m", "app.extract_job", str(pdf_path(doc)), str(files_dir(doc)), str(out)],
                              cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=settings().extract_timeout_seconds)
        if done.returncode:
            raise RuntimeError((done.stderr.strip().splitlines() or ["Could not read this PDF"])[-1])
        return json.loads(out.read_text("utf-8"))


def to_items(pages):
    out = []
    for p in pages:
        base = {"page": p["page"], "label": p["label"], "page_image": p["image"]}

        def title(*parts):
            return " - ".join(dict.fromkeys(x for x in parts if x))[:400]

        for c in p["chunks"]:
            out.append({**base, "kind": "text", "title": title(p["section"], c["head"]), "text": c["text"], "file": None,
                        "fig": None, "refs": json.dumps(c["refs"][:40]), "figrefs": json.dumps(c["figrefs"][:40])})
        for f in p["figures"]:
            # A product photo carries no words of its own; borrow the start of its product's passage.
            about = next((c["text"][:200] for c in p["chunks"] if c["head"] and c["head"] == f["title"]), "")
            out.append({**base, "kind": f["kind"], "title": title(p["section"], f["title"]), "text": f"{f['text']} {about}".strip(),
                        "file": f["file"], "fig": f["fig"], "refs": "[]", "figrefs": "[]"})
    return out


def _vectors(name, items):
    stem = re.sub(r"[_-]+", " ", Path(name).stem)
    return embeddings.embed_documents(
        [(f"{stem}: {'Diagram: ' if x['kind'] == 'figure' else ''}{x['title']}", x["text"]) for x in items]) if items else None


def _push_azure(doc, items, vecs):
    if settings().use_azure and vecs is not None:
        from . import azure_index
        azure_index.replace(doc, [{**x, "emb": v} for x, v in zip(items, vecs)])


def store(doc, name, pages):
    items = to_items(pages)
    if not any(x["text"].strip() for x in items):
        raise RuntimeError("No readable text or drawings were found")
    vecs = _vectors(name, items)
    with db.tx() as c:
        db.run("DELETE FROM items WHERE doc = :d", c, d=doc)
        for i, x in enumerate(items):
            x["id"] = db.one("INSERT INTO items (doc, page, label, kind, title, text, [file], page_image, fig, refs, figrefs, emb) "
                             "OUTPUT inserted.id VALUES (:doc, :page, :label, :kind, :title, :text, :file, :page_image, :fig, "
                             ":refs, :figrefs, CAST(:emb AS VARBINARY(MAX)))",
                             c, doc=doc, emb=None if vecs is None else vecs[i].tobytes(), **x)["id"]
        _push_azure(doc, items, vecs)
        db.run("UPDATE documents SET status = 'ready', error = NULL, lease_until = NULL, pages = :p, figures = :f, "
               "ocr_pages = :o, embed_model = :m WHERE id = :d", c, d=doc, p=len(pages),
               f=sum(x["kind"] == "figure" for x in items), o=sum(p["ocr"] for p in pages), m=embeddings.model_id())
        db.bump_index(c)


def reembed_one():
    """After the embedding model changes, refresh one document's vectors from its stored text."""
    model = embeddings.model_id()
    if embeddings.provider() == "none":
        return None
    d = db.one("SELECT TOP (1) id, name FROM documents WHERE status = 'ready' AND embed_model <> :m ORDER BY created", m=model)
    if not d:
        return None
    items = db.rows("SELECT id, kind, title, text FROM items WHERE doc = :d ORDER BY id", d=d["id"])
    vecs = _vectors(d["name"], items)
    with db.tx() as c:
        for x, v in zip(items, vecs if vecs is not None else []):
            db.run("UPDATE items SET emb = :e WHERE id = :i", c, e=np.asarray(v).tobytes(), i=x["id"])
        _push_azure(d["id"], items, vecs)
        db.run("UPDATE documents SET embed_model = :m WHERE id = :d", c, m=model, d=d["id"])
        db.bump_index(c)
    return d["name"]


def work_once():
    """Process one document. Returns False when there was nothing to do."""
    job = claim()
    if not job:
        name = reembed_one()
        if name:
            log.info("updated vectors for %s", name)
        return bool(name)
    start = time.monotonic()
    log.info("started %s (attempt %d)", job["name"], job["attempts"])
    try:
        pages = read_pdf(job["id"])
        log.info("read %d pages of %s in %.0fs, now embedding and storing", len(pages), job["name"], time.monotonic() - start)
        store(job["id"], job["name"], pages)
        log.info("indexed %s in %.0fs", job["name"], time.monotonic() - start)
    except Exception as e:
        log.exception("failed on %s (attempt %d)", job["name"], job["attempts"])
        message = "Reading this PDF took too long" if isinstance(e, subprocess.TimeoutExpired) else str(e)
        db.run("UPDATE documents SET status = :s, error = :e, lease_until = NULL WHERE id = :d", d=job["id"],
               e=message[:500], s="failed" if job["attempts"] >= MAX_ATTEMPTS else "queued")
        time.sleep(2)
    return True


def main():
    logs.setup("ingest")
    log.info("worker started, embeddings: %s", embeddings.model_id())
    while True:
        try:
            if not work_once():
                time.sleep(3)
        except Exception:  # e.g. SQL Server restarting
            log.exception("worker error, retrying")
            time.sleep(15)


if __name__ == "__main__":
    main()
