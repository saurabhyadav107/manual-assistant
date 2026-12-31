"""Hybrid search over the manuals: meaning + keywords + model numbers, and the drawings that belong to a passage."""
import difflib
import json
import logging
import re
import sqlite3
import threading
import time

import numpy as np

from . import db, embeddings
from .config import settings
from .extract import MODEL_RE, models_in

log = logging.getLogger("index")

STOP = set("a an the is are was of for to in on with and or how what which do does i my can show me "
           "please it this that be from by at give tell about ka ki ke ko se me mein hai hain kaise kya aur".split())

# What a drawing is for, judged from its headings, against what the question asks for.
# Keeps an outline drawing from being offered as the answer to a wiring question.
PURPOSE = {
    "wiring": (re.compile(r"connect|wiring|wire|circuit|hook ?up|cable|install|set-?up|jod|lagana", re.I),
               re.compile(r"connection|wiring|circuit|junction|expansion|application|installation|set-?up", re.I),
               "interconnections connection wiring"),
    "size": (re.compile(r"dimension|\bsize|height|width|depth|how (big|tall|wide)|mount", re.I),
             re.compile(r"dimension", re.I), "dimensions dimensional"),
}


class Snapshot:
    """One consistent, read-only copy of the index held in memory."""

    def __init__(self):
        self.version = db.one("SELECT v FROM meta WHERE k = 'index_version'")["v"]
        self.checked = time.monotonic()
        current, azure = embeddings.model_id(), settings().use_azure
        emb = "NULL AS emb" if azure else "CASE WHEN d.embed_model = :m THEN i.emb END AS emb"
        self.rows = db.rows(
            f"SELECT i.id, i.doc, i.page, i.label, i.kind, i.title, i.text, i.[file], i.page_image, i.fig, i.refs, "
            f"i.figrefs, d.name, {emb} FROM items i JOIN documents d ON d.id = i.doc WHERE d.status = 'ready' ORDER BY i.id",
            **({} if azure else {"m": current}))
        self.pos = {r["id"]: i for i, r in enumerate(self.rows)}
        vecs = [r.pop("emb") for r in self.rows]
        dims = next((len(v) // 4 for v in vecs if v), 0)
        self.vecs = None
        if dims:
            self.vecs = np.zeros((len(vecs), dims), np.float32)
            for i, v in enumerate(vecs):
                if v:
                    self.vecs[i] = np.frombuffer(v, np.float32)
        self.known, self.share, total, self.pages = set(), {}, {}, {}
        for i, r in enumerate(self.rows):
            r["refs"], r["figrefs"] = json.loads(r["refs"]), json.loads(r["figrefs"])
            r["own"] = models_in(f"{r['title']} {r['text']}")
            r["series"] = models_in(r["name"].replace("_", " "))
            self.known |= r["own"] | r["series"]
            total[r["doc"]] = total.get(r["doc"], 0) + 1
            for m in r["own"]:
                self.share[r["doc"], m] = self.share.get((r["doc"], m), 0) + 1
            self.pages.setdefault((r["doc"], r["page"]), []).append(i)
        self.share = {k: n / total[k[0]] for k, n in self.share.items()}
        self._fts, self._lock = sqlite3.connect(":memory:", check_same_thread=False), threading.Lock()
        self._fts.execute("CREATE VIRTUAL TABLE t USING fts5(title, text, tokenize='porter unicode61')")
        self._fts.executemany("INSERT INTO t(rowid, title, text) VALUES (?, ?, ?)",
                              ((i, r["title"], r["text"]) for i, r in enumerate(self.rows)))
        if not self.rows:
            log.warning("search index is empty: no document is 'ready' yet (upload a PDF and run the worker: python -m app.ingest)")
        else:
            log.info("search index built: version %s, %d items from %d documents, vectors: %s", self.version, len(self.rows),
                     len(total), "in Azure Search" if azure else "yes" if self.vecs is not None else
                     "NO (keyword search only; check the embedding model)")

    def keywords(self, words):
        if not words:
            return []
        with self._lock:
            return [r[0] for r in self._fts.execute(
                "SELECT rowid FROM t WHERE t MATCH ? ORDER BY bm25(t, 2.0, 1.0) LIMIT 300",
                (" OR ".join(f'"{w}"' for w in words),))]


_snapshot = None
_load_lock = threading.Lock()


def snapshot(fresh=False) -> Snapshot:
    """The current index. Checks SQL for changes at most every INDEX_REFRESH_SECONDS."""
    global _snapshot
    s = _snapshot
    if s and not fresh and time.monotonic() - s.checked < settings().index_refresh_seconds:
        return s
    with _load_lock:
        s = _snapshot
        if s and not fresh and time.monotonic() - s.checked < settings().index_refresh_seconds:
            return s
        if s and db.one("SELECT v FROM meta WHERE k = 'index_version'")["v"] == s.version:
            s.checked = time.monotonic()
        else:
            s = _snapshot = Snapshot()
        return s


def view(r):
    """What tools and the web page see of an item. F = drawing, P = passage or table."""
    return {"id": f"{'F' if r['kind'] == 'figure' else 'P'}{r['id']}", "doc": r["doc"], "name": r["name"], "page": r["page"],
            "kind": r["kind"], "title": r["title"], "text": r["text"],
            "url": f"/files/{r['doc']}/{r['file']}" if r["file"] else None, "page_url": f"/files/{r['doc']}/{r['page_image']}"}


def page(doc, number):
    s = snapshot()
    return [view(s.rows[i]) for i in s.pages.get((doc, number), [])]


def documents():
    s, out = snapshot(), {}
    for r in s.rows:
        out.setdefault(r["doc"], {"document_id": r["doc"], "name": r["name"], "pages": 0})
        out[r["doc"]]["pages"] = max(out[r["doc"]]["pages"], r["page"])
    return list(out.values())


def figures_of(s, i):
    """Drawings a passage cites, else the drawings on its own page."""
    r = s.rows[i]
    cited = [j for j, x in enumerate(s.rows) if x["kind"] == "figure" and x["doc"] == r["doc"]
             and ((x["fig"] and x["fig"] in r["figrefs"]) or x["label"] in r["refs"])]
    return cited or [j for j in s.pages[r["doc"], r["page"]] if s.rows[j]["kind"] == "figure"]


def figures_for_passage(item_id):
    s = snapshot()
    return [view(s.rows[j]) for j in figures_of(s, s.pos[item_id])] if item_id in s.pos else []


def search(query, k=5, max_figures=4, product="", strict=False):
    """strict=True applies a relevance cut-off, for use without the agent judging the results."""
    s, provider = snapshot(), embeddings.provider()
    rows = s.rows
    asked = models_in(f"{product} {query}")
    wanted = asked & s.known
    if not wanted:  # one stray OCR character in a long model number
        wanted = {m for a in asked for m in difflib.get_close_matches(a, s.known, 1, .93)}
    # Only joined tokens count as "a model we do not have"; "for 15" is not one.
    typed = {t for t in re.findall(r"\b[A-Za-z]{2,5}-?[A-Za-z]?\d{2,5}[A-Za-z]{0,4}\b", f"{product} {query}") if models_in(t)}
    result = {"passages": [], "figures": [], "unknown_products": sorted(typed) if typed and not wanted else []}
    if not rows:
        return result
    docs = {r["doc"] for r in rows if (r["own"] | r["series"]) & wanted} if wanted else None

    # Once the model has picked the manual, it should not also drown out the actual question.
    topic = MODEL_RE.sub(lambda m: " " if models_in(m[0]) & wanted else m[0], query.upper()).lower() if wanted else query
    if len(re.findall(r"[^\W\d_]{3,}", topic)) < 2:
        topic = query
    intents = {n for n, (ask, _, _) in PURPOSE.items() if ask.search(topic)}
    words = [w for w in re.findall(r"\w+", topic.lower()) if w not in STOP]
    core = {w[:5] for w in words}
    words += [w for n in intents for w in PURPOSE[n][2].split()]

    vector, sims, keyword = None, np.zeros(len(rows), np.float32), None
    try:
        vector = embeddings.embed_query(topic)
        if vector is not None and settings().use_azure:
            from . import azure_index
            cosine, ids = azure_index.rank(vector, words, docs)
            for item, c in cosine.items():
                if item in s.pos:
                    sims[s.pos[item]] = c
            keyword = [s.pos[i] for i in ids if i in s.pos]
    except Exception:  # an outage of the embedding or vector service leaves keyword search working
        log.exception("vector search unavailable, using keywords only")
        vector, keyword = None, None
    if not settings().use_azure and vector is not None and s.vecs is not None and s.vecs.shape[1] == len(vector):
        sims = s.vecs @ vector
    if keyword is None:
        keyword = s.keywords(words)

    def allowed(i):
        return docs is None or rows[i]["doc"] in docs

    def specific(r):
        """The item names the asked model, and that model is not the whole manual's subject."""
        hit = (r["own"] & wanted) - r["series"]
        return bool(hit) and min(s.share[r["doc"], m] for m in hit) < .2

    def purpose(r):
        kinds = {n for n, (_, is_, _) in PURPOSE.items() if is_.search(r["title"])}
        if "size" in kinds and "size" not in intents:
            return -.2
        return .15 if kinds & intents else 0

    def covers(i):
        text = f"{rows[i]['title']} {rows[i]['text']}".lower()
        return sum(w in text for w in core) / len(core) if core else 0

    # Reciprocal rank fusion of the vector and keyword rankings.
    by_vector = [i for i in np.argsort(-sims) if sims[i] > 0 and allowed(i)][:60]
    score = {}
    for ranking in (by_vector, [i for i in keyword if allowed(i)][:60]):
        for rank, i in enumerate(ranking):
            score[int(i)] = score.get(int(i), 0) + 1 / (60 + rank)
    for i in score:
        score[i] += (.012 if specific(rows[i]) else 0) + .03 * purpose(rows[i])
    ranked = sorted(score, key=score.get, reverse=True)
    if not ranked:
        return result
    if strict and not wanted:
        near_enough = provider == "local" and max(sims[i] for i in ranked) >= .27
        if not near_enough and not (len(core) > 1 and any(covers(i) >= (1 if provider == "local" else .6) for i in ranked[:10])):
            return result
    passages = [i for i in ranked if rows[i]["kind"] != "figure"][:k]

    # Drawings: found directly, on the same page as a passage, or cited by one.
    bonus = {i: 0.0 for i in ranked[:12] if rows[i]["kind"] == "figure"}
    for rank, i in enumerate(passages[:3]):
        for j in s.pages[rows[i]["doc"], rows[i]["page"]]:
            if rows[j]["kind"] == "figure":
                bonus[j] = max(bonus.get(j, 0), .12 - .03 * rank)
        if rows[i]["figrefs"] or rows[i]["refs"]:
            for j in figures_of(s, i):
                bonus[j] = max(bonus.get(j, 0), .18 - .03 * rank)
    for j, r in enumerate(rows):
        if r["kind"] == "figure" and (j in bonus or (allowed(j) and purpose(r) > 0)):
            title = r["title"].lower()
            in_title = sum(w in title for w in core) / len(core) if core else 0
            # Labels printed in a drawing (RECEIVER, CD PLAYER, ...) say what it covers.
            bonus[j] = bonus.get(j, 0) + (.12 if specific(r) else 0) + purpose(r) + .2 * covers(j) + .1 * in_title
    figs = sorted(bonus, key=lambda j: sims[j] + bonus[j], reverse=True)
    if figs:
        cut = float(sims[figs[0]] + bonus[figs[0]]) - .15
        chosen = [j for j in figs if sims[j] + bonus[j] >= cut][:max_figures]
        # The passage shown first must come with its own drawing.
        own = figures_of(s, passages[0]) if passages else []
        if own and not set(own) & set(chosen):
            chosen = chosen[:max_figures - 1] + [max(own, key=lambda j: sims[j] + bonus.get(j, 0))]
        result["figures"] = [view(rows[j]) for j in chosen]
    result["passages"] = [view(rows[i]) for i in passages]
    return result
