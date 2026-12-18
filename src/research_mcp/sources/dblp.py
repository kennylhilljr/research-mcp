"""The dblp adapter: the publication and author search APIs as JSON over https, no
credential (LLD-sources-v3 5.1; PRD-sources-v6 SRC-20, catalog row 12: "bot protection from
datacenter IPs; fine from the Mac"). Serves ``Capability.SEARCH`` and ``Capability.AUTHORS``
(LLD-search-v5 5.8: the ``authors`` tool merges dblp's people by their dblp pid, the
``dblp_pid`` identifier). dblp serves automated clients
from ``api.dblp.org/v1`` only (the website sits behind a bot wall) and asks each client to
name itself with ``app=<name>_<version>``, which also earns the higher rate below. A
record's identifiers are its DOI when dblp lists one and always its dblp record page
(``https://dblp.org/rec/<key>``) as a normalized ``url`` identifier; the dblp key and the
author pids are kept in ``extra``. An author found by ``search_authors`` has its pid (the
path of its profile page ``https://dblp.org/pid/<pid>``) as its only identifier and the
affiliations dblp notes for it; dblp's author search cannot look a person up by ORCID iD.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel

from research_mcp.core.errors import HttpError
from research_mcp.core.ids import Identifier, normalize_doi, normalize_url
from research_mcp.core.models import (
    Author,
    AuthorRecord,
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
from research_mcp.version import __version__

ADAPTER_VERSION = "1"

_HOST = "api.dblp.org"
_SEARCH_URL = f"https://{_HOST}/v1/search/publ/api"
_AUTHOR_SEARCH_URL = f"https://{_HOST}/v1/search/author/api"
# The human profile page of a person; its path after this prefix is the person's pid.
_PID_URL = re.compile(r"^https?://dblp\.org/pid/(?P<pid>[^?#]+)$")
# The human record page, used as the record's identifier; the adapter never calls it.
_RECORD_URL = "https://dblp.org/rec/"
_APP = f"research-mcp_{__version__}"
# A query with a stable top hit: the dblp team's own paper about dblp [assumption].
_PROBE_QUERY = "dblp computer science bibliography"
# dblp's publication types, mapped onto the search tool's ``work_type`` values
# (``mcp_app/tools_discovery.py``); anything else is an article [assumption].
_TYPES = {
    "Journal Articles": "article",
    "Conference and Workshop Papers": "article",
    "Informal and Other Publications": "preprint",
    "Informal Publications": "preprint",
    "Books and Theses": "book",
    "Editorship": "book",
    "Parts in Books or Collections": "book-chapter",
    "Data and Artifacts": "dataset",
}
# dblp tells homonyms apart with a four digit suffix, as in "Wei Wang 0001".
_HOMONYM = re.compile(r"\s+\d{4}$")


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="dblp",
        title="dblp computer science bibliography",
        group="scholarly",
        capabilities=frozenset({Capability.SEARCH, Capability.AUTHORS}),
        id_schemes=frozenset({"doi", "url"}),
        hosts=frozenset({_HOST}),
        auth=None,
        # dblp publishes at least two requests a second and no daily cap for a client that
        # sends ``app`` (one a second and 600 a day without it); one call at a time is ours.
        rate=RateSpec(rps=2, burst=2, concurrency=1),
        # The API serves at most 1000 hits a page; the search tool asks for at most 25.
        max_page_size=100,
        docs_url="https://api.dblp.org/v1/",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _as_list(value: Any) -> list[Any]:
    """dblp writes a one element list as the element itself."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _object(value: Any) -> dict[str, Any]:
    """``value`` as a JSON object; anything else is a malformed body (``TypeError``)."""
    if not isinstance(value, dict):
        raise TypeError("expected a JSON object")
    return value


def _text(value: Any) -> str:
    """The text of a dblp field, which is either a string or ``{"text": ...}``."""
    return str(value["text"] if isinstance(value, dict) else value)


def _authors(info: dict[str, Any]) -> tuple[list[Author], list[JsonValue]]:
    authors: list[Author] = []
    pids: list[JsonValue] = []
    for entry in _as_list(_object(info.get("authors") or {}).get("author")):
        authors.append(Author(name=_HOMONYM.sub("", _text(entry))))
        if isinstance(entry, dict) and entry.get("@pid"):
            pids.append(str(entry["@pid"]))
    return authors, pids


def _identifiers(info: dict[str, Any], key: str) -> list[Identifier]:
    ids: list[Identifier] = []
    if info.get("doi"):
        ids.append(Identifier("doi", normalize_doi(str(info["doi"]))))
    ids.append(Identifier("url", normalize_url(_RECORD_URL + key)))
    return ids


def _work_record(hit: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    info = _object(_object(hit)["info"])
    key = str(info["key"])
    title = " ".join(_text(info["title"]).split()).removesuffix(".")
    if not title:
        raise ValueError("dblp hit has no title")
    authors, pids = _authors(info)
    year = info.get("year")
    venue = _as_list(info.get("venue"))
    return WorkRecord(
        ids=_identifiers(info, key),
        title=title,
        authors=authors,
        year=int(year) if year else None,
        venue=", ".join(str(v) for v in venue) or None,
        work_type=_TYPES.get(str(info.get("type")), "article"),
        extra={"dblp_key": key, "dblp_pids": pids},
        provenance=Provenance(
            source=source_id,
            upstream_id=key,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


def _affiliations(info: dict[str, Any]) -> list[str]:
    notes = _as_list(_object(info.get("notes") or {}).get("note"))
    return [
        " ".join(_text(note).split())
        for note in notes
        if isinstance(note, dict) and note.get("@type") == "affiliation" and _text(note).strip()
    ]


def _author_record(hit: Any, source_id: str) -> AuthorRecord:
    info = _object(_object(hit)["info"])
    match = _PID_URL.match(str(info["url"]))
    if match is None:
        raise ValueError("dblp author hit has no profile url")
    name = _HOMONYM.sub("", " ".join(_text(info["author"]).split()))
    if not name:
        raise ValueError("dblp author hit has no name")
    return AuthorRecord(
        name=name,
        orcid=None,
        ids=[Identifier("dblp_pid", match["pid"])],
        affiliations=_affiliations(info),
        works_count=None,
        found_in=[source_id],
    )


class DblpAdapter:
    """Translates the dblp publication and author search APIs; it sleeps, retries and reads
    no secret."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _search(self, query: str, first: int, hits: int) -> Any:
        params = {"q": query, "format": "json", "h": str(hits), "f": str(first), "app": _APP}
        return await self.ctx.http.get_json(_SEARCH_URL, source=self.spec.id, params=params)

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        first = int(req.cursor) if req.cursor else 0
        data = await self._search(req.query, first, limit)
        hits = _object(data["result"]["hits"])
        total = int(hits["@total"])
        now = self.ctx.clock.now()
        records = [_work_record(hit, self.spec.id, now) for hit in _as_list(hits.get("hit"))]
        next_first = first + limit
        next_cursor = str(next_first) if records and next_first < total else None
        return SearchPage(records=records, total=total, next_cursor=next_cursor)

    async def get(self, ident: Identifier) -> WorkRecord | None:
        return None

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

    # @spec SRC-20
    @translate_errors
    async def search_authors(
        self, query: str | None, orcid: str | None, limit: int
    ) -> Sequence[BaseModel]:
        """People by name. A lookup by ORCID iD finds nobody here, because dblp cannot
        filter by iD and a name search would answer a different question."""
        if orcid is not None or not query or not query.strip():
            return []
        hits = max(1, min(limit, self.spec.max_page_size))
        params = {"q": query.strip(), "format": "json", "h": str(hits), "f": "0", "app": _APP}
        data: Any = await self.ctx.http.get_json(
            _AUTHOR_SEARCH_URL, source=self.spec.id, params=params
        )
        found = _as_list(_object(data["result"]["hits"]).get("hit"))
        return [_author_record(hit, self.spec.id) for hit in found[:hits]]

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
            hit = _as_list(_object(data["result"]["hits"]).get("hit"))[0]
            shape_ok = bool(hit["info"]["key"]) and bool(hit["info"]["title"])
        except (KeyError, TypeError, IndexError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = DblpAdapter
