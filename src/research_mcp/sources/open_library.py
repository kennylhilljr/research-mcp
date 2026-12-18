"""The Open Library adapter: the ``search.json`` API over https, no credential
(LLD-sources-v3 5.1; PRD-sources-v5 SRC-20, catalog row 44: "books and editions by title,
author, subject or ISBN; metadata and cover links only, no lending"). Serves ``search``
and ``get``. A record is an Open Library work; its identifier is the work page
(``https://openlibrary.org/works/<OLnW>``) as a normalized ``url`` identifier, with the
work id, the author ids, the edition count, the subjects and a cover link in ``extra``.
Lending and borrowing fields are never requested.

``get`` takes a work page, an edition page (``/books/<OLnM>``) or an ISBN page
(``/isbn/<isbn>``), or the bare work id, edition id or ISBN, and looks it up through the
same search API, which returns the author names in the same call (Open Library asks for
``search.json`` over many single-book requests).
"""

from __future__ import annotations

import functools
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel

from research_mcp.core.errors import HttpError
from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import (
    Author,
    CitationPage,
    FulltextCandidate,
    JsonValue,
    ProbeResult,
    Provenance,
    SearchPage,
    SearchRequest,
    WorkRecord,
)
from research_mcp.core.specs import RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"

_HOST = "openlibrary.org"
_SEARCH_URL = f"https://{_HOST}/search.json"
_WORK_URL = f"https://{_HOST}/works/"
# Cover links point at Open Library's cover store; the adapter never calls it.
_COVER_URL = "https://covers.openlibrary.org/b/id/{}-L.jpg"
# Only metadata: no ``ia``, ``ebook_access`` or other lending fields (catalog row 44).
_FIELDS = (
    "key,title,subtitle,author_name,author_key,first_publish_year,cover_i,edition_count,subject"
)
# The Lord of the Rings: a stable, well known work for the probe [assumption].
_PROBE_QUERY = "key:/works/OL27448W"
_WORK_ID = re.compile(r"OL\d+W")
_EDITION_ID = re.compile(r"OL\d+M")
_ISBN = re.compile(r"(?:\d{9}[\dX]|\d{13})")
_NOT_ID = re.compile(r"[^A-Za-z0-9]")
# How many subjects a record keeps; popular works list hundreds [assumption].
_MAX_SUBJECTS = 20


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="open_library",
        title="Open Library",
        group="reference",
        capabilities=frozenset({Capability.SEARCH, Capability.GET}),
        id_schemes=frozenset({"url"}),
        hosts=frozenset({_HOST}),
        auth=None,
        # Open Library publishes 1 request a second for a client without a contact in its
        # User-Agent and 3 with one; the contact is optional here, so keep to the lower.
        rate=RateSpec(rps=1, burst=1, concurrency=1),
        # The search API serves up to 1000 rows; the search tool asks for at most 25.
        max_page_size=100,
        timeout_s=10.0,
        docs_url="https://openlibrary.org/developers/api",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _object(value: Any) -> dict[str, Any]:
    """``value`` as a JSON object; anything else is a malformed body (``TypeError``)."""
    if not isinstance(value, dict):
        raise TypeError("expected a JSON object")
    return value


def _strings(value: Any) -> list[str]:
    return [str(item) for item in value if isinstance(item, str)] if isinstance(value, list) else []


def lookup_query(ident: Identifier) -> str:
    """The ``search.json`` query that finds the work an identifier names."""
    value = ident.value.strip()
    if "://" in value:
        parts = [part for part in urlsplit(value).path.split("/") if part]
        if len(parts) >= 2 and parts[0] in {"works", "books", "isbn"}:
            value = parts[1]
        elif parts:
            value = parts[-1]
    # Only letters and digits reach the query, so a caller cannot add search syntax.
    value = _NOT_ID.sub("", value).upper()
    if _EDITION_ID.fullmatch(value):
        return f"edition_key:{value}"
    if _ISBN.fullmatch(value):
        return f"isbn:{value}"
    return f"key:/works/{value}"


def _work_record(doc: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    doc = _object(doc)
    key = str(doc["key"])
    work_id = key.rsplit("/", 1)[-1]
    if not _WORK_ID.fullmatch(work_id):
        raise ValueError("an Open Library doc is not a work")
    title = " ".join(str(doc["title"]).split())
    if not title:
        raise ValueError("an Open Library work has no title")
    subtitle = doc.get("subtitle")
    if subtitle:
        title = f"{title}: {' '.join(str(subtitle).split())}"
    year = doc.get("first_publish_year")
    cover = doc.get("cover_i")
    extra: dict[str, JsonValue] = {
        "open_library_work": work_id,
        "open_library_authors": list(_strings(doc.get("author_key"))),
        "edition_count": int(doc["edition_count"]) if doc.get("edition_count") else None,
        "subjects": list(_strings(doc.get("subject"))[:_MAX_SUBJECTS]),
        "cover_url": _COVER_URL.format(int(cover)) if cover else None,
    }
    return WorkRecord(
        ids=[Identifier("url", normalize_url(_WORK_URL + work_id))],
        title=title,
        authors=[Author(name=name) for name in _strings(doc.get("author_name"))],
        year=int(year) if year else None,
        work_type="book",
        extra=extra,
        provenance=Provenance(
            source=source_id,
            upstream_id=work_id,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


class OpenLibraryAdapter:
    """Translates the Open Library search API; it sleeps, retries and reads no secret."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _search(self, query: str, offset: int, limit: int) -> Any:
        params = {"q": query, "limit": str(limit), "offset": str(offset), "fields": _FIELDS}
        return await self.ctx.http.get_json(_SEARCH_URL, source=self.spec.id, params=params)

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        offset = int(req.cursor) if req.cursor else 0
        data = _object(await self._search(req.query, offset, limit))
        total = int(data["numFound"])
        now = self.ctx.clock.now()
        records = [_work_record(doc, self.spec.id, now) for doc in data["docs"]]
        next_offset = offset + limit
        next_cursor = str(next_offset) if records and next_offset < total else None
        return SearchPage(records=records, total=total, next_cursor=next_cursor)

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        data = _object(await self._search(lookup_query(ident), 0, 1))
        docs = data["docs"]
        if not docs:
            return None
        return _work_record(docs[0], self.spec.id, self.ctx.clock.now())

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
            data = await self._search(_PROBE_QUERY, 0, 1)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            doc = data["docs"][0]
            shape_ok = bool(doc["key"]) and bool(doc["title"])
        except (KeyError, TypeError, IndexError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = OpenLibraryAdapter
