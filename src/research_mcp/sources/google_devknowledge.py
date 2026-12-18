"""The Google Developer Knowledge adapter: the v1 REST API, JSON over https, a required key
in the ``x-goog-api-key`` header (LLD-sources-v3 5.1; PRD-sources-v5 SRC-20, catalog row
33).

``search`` calls ``documents:searchDocumentChunks``, which returns passages; passages of
the same page fold into one record whose abstract is the best passage. ``get`` calls
``documents/<uri without scheme>`` with the basic view, so a record is the page's metadata
and never its whole Markdown body. A record's id is the page's URL as a normalized ``url``
identifier. The key is shared with ``google_pse``; ``origins`` keeps it on this host
(LLD-sources-v3 4; SRC-INV-6).
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal
from urllib.parse import quote, urlsplit

from pydantic import BaseModel

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import (
    CitationPage,
    FulltextCandidate,
    OaLocation,
    ProbeResult,
    Provenance,
    SearchPage,
    SearchRequest,
    WorkRecord,
)
from research_mcp.core.specs import AuthSpec, RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"

_HOST = "developerknowledge.googleapis.com"
_API = f"https://{_HOST}/v1"
_SEARCH_URL = f"{_API}/documents:searchDocumentChunks"
_PROBE_NAME = "documents/docs.cloud.google.com/storage/docs/creating-buckets"
_BASIC_VIEW = "DOCUMENT_VIEW_BASIC"
# The API takes a query of at most 500 characters.
_MAX_QUERY = 500


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="google_devknowledge",
        title="Google Developer Knowledge",
        group="vendor_docs",
        capabilities=frozenset({Capability.SEARCH, Capability.GET}),
        id_schemes=frozenset({"url"}),
        hosts=frozenset({_HOST}),
        auth=AuthSpec(
            secrets=("GOOGLE_DEVKNOWLEDGE_API_KEY",),
            required=True,
            placement="header",
            param="x-goog-api-key",
            origins=(f"https://{_HOST}",),
            signup_url="https://developers.google.com/knowledge/quickstart",
        ),
        # The default per-project quota is 100 search and 100 retrieval requests per
        # minute; the spec stays just under the search one.
        rate=RateSpec(rps=1.5, burst=5, concurrency=2),
        # pageSize is coerced to at most 100.
        max_page_size=100,
        docs_url="https://developers.google.com/knowledge/api",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def document_name(ident: Identifier) -> str:
    """``documents/<uri without scheme>`` for a page URL; a value that is already a
    resource name, or carries no scheme, is used as the part after ``documents/``."""
    value = ident.value.strip()
    if value.startswith("documents/"):
        return value
    parts = urlsplit(value)
    if parts.scheme in {"http", "https"} and parts.netloc:
        value = f"{parts.netloc}{parts.path}"
    return f"documents/{value.strip('/')}"


def _uri(document: Any) -> str:
    """The page URL: ``uri``, or rebuilt from the resource name when ``uri`` is absent."""
    uri = document.get("uri")
    if uri:
        return str(uri)
    name = str(document["name"])
    if not name.startswith("documents/"):
        raise ValueError("devknowledge document has no uri")
    return "https://" + name.removeprefix("documents/")


def _updated(document: Any) -> datetime | None:
    raw = document.get("updateTime")
    return datetime.fromisoformat(str(raw).replace("Z", "+00:00")) if raw else None


def _work_record(
    document: Any, snippet: str | None, source_id: str, retrieved_at: datetime
) -> WorkRecord:
    uri = _uri(document)
    # A passage whose page metadata is missing still names its page; the URL stands in.
    title = document.get("title") or uri
    updated = _updated(document)
    return WorkRecord(
        ids=[Identifier("url", normalize_url(uri))],
        title=" ".join(str(title).split()),
        year=updated.year if updated else None,
        published_at=updated.date() if updated else None,
        venue=document.get("dataSource") or None,
        work_type="webpage",
        abstract=snippet or document.get("description") or None,
        oa_locations=[OaLocation(url=uri, source=source_id, kind="html")],
        extra={
            "document_name": document.get("name"),
            "data_source": document.get("dataSource"),
            "description": document.get("description"),
        },
        provenance=Provenance(
            source=source_id,
            upstream_id=str(document.get("name") or uri),
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


def _score(chunk: Any) -> float:
    return float(chunk.get("relevanceScore") or 0.0)


class GoogleDevKnowledgeAdapter:
    """Translates the Developer Knowledge API; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _document(self, name: str) -> Any:
        """One document in the basic view; ``None`` for a 404."""
        try:
            data: Any = await self.ctx.http.get_json(
                f"{_API}/{quote(name, safe='/')}",
                source=self.spec.id,
                params={"view": _BASIC_VIEW},
            )
        except HttpError as exc:
            if exc.code is ErrorCode.NOT_FOUND:
                return None
            raise
        return data

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        params = {"query": req.query[:_MAX_QUERY], "pageSize": str(limit)}
        if req.cursor:
            params["pageToken"] = req.cursor
        data: Any = await self.ctx.http.get_json(_SEARCH_URL, source=self.spec.id, params=params)
        if not isinstance(data, dict):
            raise TypeError("devknowledge search body is not an object")
        # Several passages may come from one page: the page keeps the place of its first
        # passage and the text of its most relevant one. Google APIs omit an empty
        # repeated field, so no ``results`` is an empty page.
        best: dict[str, Any] = {}
        for chunk in data.get("results", []):
            parent = str(chunk["parent"])
            held = best.get(parent)
            if held is None or _score(chunk) > _score(held):
                best[parent] = chunk
        now = self.ctx.clock.now()
        records = [
            _work_record(
                chunk.get("document") or {"name": parent},
                chunk.get("content"),
                self.spec.id,
                now,
            )
            for parent, chunk in best.items()
        ]
        next_cursor = data.get("nextPageToken") or None
        return SearchPage(records=records, next_cursor=next_cursor)

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        data = await self._document(document_name(ident))
        if data is None:
            return None
        return _work_record(data, None, self.spec.id, self.ctx.clock.now())

    async def fulltext_candidates(self, work: WorkRecord) -> list[FulltextCandidate]:
        return []

    async def citations(
        self,
        ident: Identifier,
        direction: Literal["citing", "cited"],
        cursor: str | None,
        limit: int,
    ) -> CitationPage:
        return CitationPage(ids=[])

    async def search_authors(
        self, query: str | None, orcid: str | None, limit: int
    ) -> Sequence[BaseModel]:
        return []

    async def updates(self, ident: Identifier) -> Sequence[BaseModel]:
        return []

    async def probe(self) -> ProbeResult:
        started = self.ctx.clock.now()
        try:
            data = await self._document(_PROBE_NAME)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        shape_ok = isinstance(data, dict) and bool(data.get("name")) and bool(data.get("title"))
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=shape_ok
        )


ADAPTER = GoogleDevKnowledgeAdapter
