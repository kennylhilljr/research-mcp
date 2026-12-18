"""The Library of Congress adapter: the loc.gov JSON API (``fo=json``) over https, no
credential (LLD-sources-v3 5.1; PRD-sources-v5 SRC-20, catalog row 43: "photos,
manuscripts, maps, books, newspapers; rate from LoC's published per-endpoint limits").
Serves ``search``, ``get`` and ``fulltext``. A record's identifier is its loc.gov page
(``https://www.loc.gov/item/<id>``, or the ``lccn.loc.gov`` permalink LoC gives some
catalog records) as a normalized ``url`` identifier; the LCCN, the formats and the
subjects are kept in ``extra``. ``fulltext_candidates`` offers the PDFs LoC lists for the
item's resources, then the item page itself.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import (
    Author,
    CitationPage,
    FulltextCandidate,
    JsonValue,
    OaLocation,
    ProbeResult,
    Provenance,
    SearchPage,
    SearchRequest,
    WorkRecord,
)
from research_mcp.core.specs import RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"

_HOST = "www.loc.gov"
# Hosts a record's fulltext locations point at: LoC's file store, where the PDFs are, and
# the LCCN permalinks some catalog records use as their page. The adapter calls neither;
# they are listed so a fetch of a location stays inside this source's policy.
_LOCATION_HOSTS = frozenset({"tile.loc.gov", "lccn.loc.gov"})
_SEARCH_URL = f"https://{_HOST}/search/"
_ITEM_URL = f"https://{_HOST}/item/"
# A digitized 1912 book with a PDF: a stable item for the probe [assumption].
_PROBE_ITEM = "12017492"
_YEAR = re.compile(r"(?<!\d)(\d{4})(?!\d)")
# LoC's original formats, mapped onto the search tool's ``work_type`` values
# (``mcp_app/tools_discovery.py``); any other format is passed through as LoC names it.
_TYPES = {
    "book": "book",
    "newspaper": "article",
    "periodical": "article",
    "legislation": "report",
    "web page": "webpage",
    "archived web site": "webpage",
    "software, e-resource": "code",
}
# How many subjects a record keeps; LoC lists dozens for some items [assumption].
_MAX_SUBJECTS = 20


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="loc",
        title="Library of Congress",
        group="reference",
        capabilities=frozenset({Capability.SEARCH, Capability.GET, Capability.FULLTEXT}),
        id_schemes=frozenset({"url"}),
        hosts=frozenset({_HOST}) | _LOCATION_HOSTS,
        auth=None,
        # LoC publishes 20 requests a minute for the JSON API and blocks a client that goes
        # over for an hour, so stay under it with room for retries: 15 a minute, one at a
        # time.
        rate=RateSpec(rps=0.25, burst=1, concurrency=1),
        # LoC recommends at most 1000 results a page; the search tool asks for at most 25.
        max_page_size=100,
        # An item record lists every page of a digitized book; a long one runs to megabytes.
        max_bytes=20_000_000,
        timeout_s=15.0,
        docs_url="https://www.loc.gov/apis/json-and-yaml/",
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
    """A LoC field as a list of strings; LoC writes some fields as a bare string."""
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    return [str(item) for item in items if isinstance(item, str) and item.strip()]


def _page_url(doc: dict[str, Any]) -> str:
    """The record's https page: ``url`` (sometimes protocol relative), else ``id``."""
    raw = str(doc.get("url") or doc["id"])
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw.startswith("http://"):
        raw = "https://" + raw.removeprefix("http://")
    return normalize_url(raw)


def _item_id(ident: Identifier) -> str:
    """The LoC item id from a ``url`` identifier (``.../item/<id>`` or an ``lccn.loc.gov``
    permalink), or the identifier's bare value when it is not a url."""
    value = ident.value.strip()
    if "://" not in value:
        return value.strip("/")
    path = [part for part in urlsplit(value).path.split("/") if part]
    if "item" in path and path.index("item") + 1 < len(path):
        return path[path.index("item") + 1]
    if not path:
        raise ValueError("a LoC url without a path names no item")
    return path[-1]


def _year(doc: dict[str, Any]) -> int | None:
    match = _YEAR.search(str(doc.get("date") or ""))
    return int(match.group(1)) if match else None


def _pdf_locations(resources: Any, source_id: str) -> list[OaLocation]:
    locations: list[OaLocation] = []
    for resource in resources if isinstance(resources, list) else []:
        pdf = resource.get("pdf") if isinstance(resource, dict) else None
        if isinstance(pdf, str) and pdf.startswith("https://"):
            locations.append(OaLocation(url=pdf, source=source_id, kind="pdf"))
    return locations


def _work_record(doc: Any, resources: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    doc = _object(doc)
    title = " ".join(str(doc["title"]).split())
    if not title:
        raise ValueError("a LoC record has no title")
    page = _page_url(doc)
    formats = _strings(doc.get("original_format"))
    lccn = _strings(doc.get("number_lccn"))
    names = _strings(doc.get("contributor_names")) or _strings(doc.get("contributor"))
    description = " ".join(_strings(doc.get("description"))) or None
    locations = [
        *_pdf_locations(resources, source_id),
        OaLocation(url=page, source=source_id, kind="landing"),
    ]
    extra: dict[str, JsonValue] = {
        "loc_id": str(doc["id"]),
        "lccn": lccn[0] if lccn else None,
        "original_format": list(formats),
        "online_format": list(_strings(doc.get("online_format"))),
        "subjects": list(_strings(doc.get("subject"))[:_MAX_SUBJECTS]),
    }
    return WorkRecord(
        ids=[Identifier("url", page)],
        title=title,
        authors=[Author(name=name) for name in names],
        year=_year(doc),
        work_type=_TYPES.get(formats[0], formats[0]) if formats else "book",
        abstract=description,
        oa_locations=locations,
        extra=extra,
        provenance=Provenance(
            source=source_id,
            upstream_id=str(doc["id"]),
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


class LocAdapter:
    """Translates the loc.gov JSON API; it sleeps, retries and reads no secret."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _item(self, item_id: str) -> Any:
        """``item/<id>/?fo=json``; ``None`` for a 404."""
        try:
            return await self.ctx.http.get_json(
                f"{_ITEM_URL}{item_id}/", source=self.spec.id, params={"fo": "json"}
            )
        except HttpError as exc:
            if exc.code is ErrorCode.NOT_FOUND:
                return None
            raise

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        page = int(req.cursor) if req.cursor else 1
        params = {
            "q": req.query,
            "fo": "json",
            "c": str(limit),
            "sp": str(page),
            "at": "results,pagination",
        }
        data = _object(
            await self.ctx.http.get_json(_SEARCH_URL, source=self.spec.id, params=params)
        )
        pagination = _object(data["pagination"])
        now = self.ctx.clock.now()
        records = [
            _work_record(doc, _object(doc).get("resources"), self.spec.id, now)
            for doc in data["results"]
        ]
        next_cursor = str(page + 1) if records and pagination.get("next") else None
        return SearchPage(records=records, total=int(pagination["of"]), next_cursor=next_cursor)

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        data = await self._item(_item_id(ident))
        if data is None:
            return None
        data = _object(data)
        item = _object(data["item"])
        return _work_record(item, data.get("resources"), self.spec.id, self.ctx.clock.now())

    # @spec SRC-20
    async def fulltext_candidates(self, work: WorkRecord) -> list[FulltextCandidate]:
        return [
            FulltextCandidate(location=location, priority=index)
            for index, location in enumerate(work.oa_locations)
        ]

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
            data = await self._item(_PROBE_ITEM)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            item = data["item"]
            shape_ok = bool(item["id"]) and bool(item["title"])
        except (KeyError, TypeError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = LocAdapter
