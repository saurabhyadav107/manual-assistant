"""Optional Azure AI Search backend. SQL stays the source of truth; Azure only ranks item ids."""
from functools import lru_cache

import numpy as np
from azure.core.credentials import AzureKeyCredential
from azure.core.exceptions import ResourceNotFoundError
from azure.search.documents import SearchClient
from azure.search.documents.indexes import SearchIndexClient
from azure.search.documents.indexes import models as m
from azure.search.documents.models import VectorizedQuery

from .config import settings


@lru_cache
def _client():
    s = settings()
    return SearchClient(s.azure_search_endpoint, s.azure_search_index, AzureKeyCredential(s.azure_search_key))


def ensure_index(dims):
    s = settings()
    admin = SearchIndexClient(s.azure_search_endpoint, AzureKeyCredential(s.azure_search_key))
    try:
        found = next(f for f in admin.get_index(s.azure_search_index).fields if f.name == "emb").vector_search_dimensions
        if found != dims:
            raise RuntimeError(f"Azure index '{s.azure_search_index}' holds {found}-dimension vectors, not {dims}. "
                               "Set a new AZURE_SEARCH_INDEX name.")
        return
    except ResourceNotFoundError:
        pass
    text = m.SearchFieldDataType.String
    admin.create_index(m.SearchIndex(
        name=s.azure_search_index,
        fields=[m.SimpleField(name="id", type=text, key=True),
                m.SimpleField(name="doc", type=text, filterable=True),
                m.SimpleField(name="kind", type=text, filterable=True),
                m.SearchableField(name="title", type=text, analyzer_name="en.microsoft"),
                m.SearchableField(name="content", type=text, analyzer_name="en.microsoft"),
                m.SearchField(name="emb", type=m.SearchFieldDataType.Collection(m.SearchFieldDataType.Single),
                              searchable=True, vector_search_dimensions=dims, vector_search_profile_name="p")],
        vector_search=m.VectorSearch(
            algorithms=[m.HnswAlgorithmConfiguration(name="h", parameters=m.HnswParameters(metric="cosine"))],
            profiles=[m.VectorSearchProfile(name="p", algorithm_configuration_name="h")])))


def replace(doc, items):
    """items: dicts with id, kind, title, text, emb (vector)."""
    if items:
        ensure_index(len(items[0]["emb"]))
    delete(doc)
    for i in range(0, len(items), 200):
        result = _client().upload_documents([
            {"id": str(x["id"]), "doc": doc, "kind": x["kind"], "title": x["title"], "content": x["text"],
             "emb": np.asarray(x["emb"], np.float32).tolist()} for x in items[i:i + 200]])
        failed = [r.key for r in result if not r.succeeded]
        if failed:
            raise RuntimeError(f"Azure rejected {len(failed)} items")


def delete(doc):
    try:
        while ids := [r["id"] for r in _client().search("*", filter=f"doc eq '{doc}'", select=["id"], top=1000)]:
            _client().delete_documents([{"id": i} for i in ids])
            if len(ids) < 1000:
                return
    except ResourceNotFoundError:
        return


def rank(vector, words, docs=None):
    """Returns ({item_id: cosine}, [item ids by keyword rank])."""
    scope = f"search.in(doc, '{','.join(docs)}')" if docs else None
    cosine = {}
    for kind, k in (("kind ne 'figure'", 80), ("kind eq 'figure'", 60)):
        hits = _client().search(None, select=["id"], top=k, filter=f"{kind} and {scope}" if scope else kind,
                                vector_queries=[VectorizedQuery(vector=vector.tolist(), k_nearest_neighbors=k, fields="emb")])
        for r in hits:  # Azure reports 1 / (2 - cosine)
            cosine[int(r["id"])] = 2 - 1 / r["@search.score"]
    keyword = [int(r["id"]) for r in _client().search(" ".join(words), select=["id"], top=100, filter=scope)] if words else []
    return cosine, keyword
