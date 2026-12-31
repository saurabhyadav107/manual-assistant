"""Text to vectors: Gemini when a key is set, else a local model if installed, else keyword search only."""
import importlib.util
import os
import threading

import numpy as np

from .config import settings

_lock = threading.Lock()
_local = None


def provider() -> str:
    if settings().gemini_api_key:
        return "gemini"
    return "local" if importlib.util.find_spec("sentence_transformers") else "none"


def model_id() -> str:
    """Stored with each document. When it changes, the worker refreshes that document's vectors."""
    s = settings()
    name = {"gemini": f"{s.gemini_embed_model}@{s.gemini_embed_dims}", "local": s.local_embed_model, "none": "none"}[provider()]
    return f"{name}+azure:{s.azure_search_index}"[:120] if s.use_azure and name != "none" else name


def embed_documents(pairs):
    """pairs: list of (title, text). Returns a float32 matrix, or None without a provider."""
    kind = provider()
    if kind == "gemini":
        if "embedding-001" in settings().gemini_embed_model:
            return _gemini([f"{t}\n{x}" for t, x in pairs], "RETRIEVAL_DOCUMENT")
        return _gemini([f"title: {t or 'none'} | text: {x}" for t, x in pairs])
    if kind == "local":
        return _sentence_transformer([f"{t}. {x}" for t, x in pairs])
    return None


def embed_query(query):
    kind = provider()
    if kind == "gemini":
        if "embedding-001" in settings().gemini_embed_model:
            return _gemini([query], "RETRIEVAL_QUERY")[0]
        return _gemini([f"task: search result | query: {query}"])[0]
    if kind == "local":
        return _sentence_transformer([query])[0]
    return None


def _gemini(texts, task_type=None):
    from google.genai import types

    from .llm import client
    out = []
    for i in range(0, len(texts), 50):
        # One Content per text: gemini-embedding-2 merges a plain list into a single vector.
        batch = [types.Content(role="user", parts=[types.Part(text=t[:20000])]) for t in texts[i:i + 50]]
        got = client().models.embed_content(
            model=settings().gemini_embed_model, contents=batch,
            config=types.EmbedContentConfig(output_dimensionality=settings().gemini_embed_dims, task_type=task_type))
        if len(got.embeddings) != len(batch):
            raise RuntimeError(f"Expected {len(batch)} embeddings, got {len(got.embeddings)}")
        out += [e.values for e in got.embeddings]
    m = np.asarray(out, np.float32)
    return m / np.maximum(np.linalg.norm(m, axis=1, keepdims=True), 1e-9)


def _sentence_transformer(texts):
    global _local
    with _lock:
        if _local is None:
            os.environ.setdefault("HF_HUB_OFFLINE", "1")
            from sentence_transformers import SentenceTransformer
            _local = SentenceTransformer(settings().local_embed_model, device="cpu")
        return _local.encode(texts, normalize_embeddings=True, batch_size=32, show_progress_bar=False).astype(np.float32)
