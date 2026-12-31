"""The Azure calls against stand-in clients: checks request shapes and score handling, not the live service."""
import numpy as np
from azure.core.exceptions import ResourceNotFoundError

from app import azure_index
from app.config import settings


class Admin:
    made = None

    def __init__(self, *_):
        pass

    def get_index(self, _):
        raise ResourceNotFoundError()

    def create_index(self, index):
        Admin.made = index


class Search:
    calls = []

    def search(self, text, **kw):
        self.calls.append((text, kw))
        return [{"id": "7", "@search.score": 1 / (2 - .8)}] if kw.get("vector_queries") else [{"id": "9"}]

    def delete_documents(self, d):
        self.calls.append(("delete", d))

    def upload_documents(self, d):
        self.calls.append(("upload", d))
        return [type("R", (), {"succeeded": True, "key": x["id"]}) for x in d]


def test_azure_backend(manual, monkeypatch):
    monkeypatch.setattr(azure_index, "SearchIndexClient", Admin)
    monkeypatch.setattr(azure_index, "_client", lambda: Search())
    object.__setattr__(settings(), "azure_search_endpoint", "https://example.invalid")
    object.__setattr__(settings(), "azure_search_key", "k")
    try:
        azure_index.replace("d", [{"id": 7, "kind": "text", "title": "t", "text": "x", "emb": np.ones(4, np.float32)}])
        assert next(f for f in Admin.made.fields if f.name == "emb").vector_search_dimensions == 4
        assert [c[0] for c in Search.calls][-2:] == ["delete", "upload"]
        cosine, keyword = azure_index.rank(np.ones(4, np.float32), ["power"], ["a", "b"])
        assert abs(cosine[7] - .8) < 1e-6 and keyword == [9]
        assert "search.in(doc, 'a,b')" in Search.calls[-1][1]["filter"]
    finally:
        object.__setattr__(settings(), "azure_search_endpoint", "")
        object.__setattr__(settings(), "azure_search_key", "")
