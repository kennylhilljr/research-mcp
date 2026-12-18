"""The DSpace adapter: one module, one source per configured repository (LLD-sources-v3 5.12).

An instance kind (2.3): each ``sources.<id>`` entry with ``instance_of = "dspace"`` names
a repository's REST base URL (``https://<host>/server/api``) and a title. The four
defaults (``dspace_mit``, ``dspace_harvard``, ``dspace_cornell``, ``dspace_penn``) live in
``packaging/defaults.toml``; the owner adds or replaces one in ``config.toml`` with no code
change (SRC-FR-4).

The DSpace 7 REST shapes are fixed by the fixtures ``[inferred]``: ``search`` reads
``discover/search/objects``, ``get`` finds a handle or DOI through the same endpoint and
keeps only an item that carries it, and ``fulltext_candidates`` reads the item's
``ORIGINAL`` bundle with its bitstreams. ``probe`` reads the REST root and reports
``dspaceVersion`` as ``ProbeResult.api_version``; every record carries the same value in
``extra["dspace_version"]`` (SRC-21). A DSpace 8 repository is the same adapter with a
different recorded version.
"""

from __future__ import annotations

import dataclasses
import functools
import re
from collections.abc import Iterator, Sequence
from datetime import date
from typing import Any, Literal
from urllib.parse import urlsplit

import anyio
from pydantic import BaseModel, ConfigDict, Field, field_validator

from research_mcp.core.errors import HttpError
from research_mcp.core.ids import (
    Identifier,
    IdentifierError,
    normalize_doi,
    normalize_dspace_uuid,
    normalize_handle,
)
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
from research_mcp.core.specs import ProbeSpec, RateSpec
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"

# The unconfigured kind entry is listed once and never called (2.3; SRC-INV-1). The
# conformance suite still exercises it with empty settings, so it gets a reserved host
# that can never resolve [assumption].
_KIND_BASE_URL = "https://dspace.invalid/server/api"
# Entity types of DSpace's configurable entities that describe no work.
_NOT_WORKS = frozenset({"Person", "OrgUnit", "Project", "Funding", "Journal"})
_DOI_KEYS = ("dc.identifier.doi", "dc.identifier", "dc.identifier.uri", "dc.relation.isversionof")
_VENUE_KEYS = ("dc.relation.ispartof", "dc.relation.journal", "dc.source.journal")
_YEAR = re.compile(r"([0-9]{4})(?:-([0-9]{2})-([0-9]{2}))?")
# How many hits ``get`` reads to find the item that carries a DOI. Field names for DOIs
# differ between repositories, so the lookup is a phrase query over every field, and an
# item that stores the DOI ranks near the top; one page of 20 leaves room for items that
# only cite it [assumption].
_GET_DOI_HITS = 20
# Bundles and bitstreams per page for ``fulltext_candidates``; an item rarely has more
# than a handful of either [assumption].
_FILES_PAGE = 100


class DSpaceInstance(BaseModel):
    """One ``sources.<id>`` entry with ``instance_of = "dspace"`` (LLD-sources-v3 5.12)."""

    model_config = ConfigDict(strict=True, extra="forbid", defer_build=True)

    base_url: str = Field(min_length=1, max_length=300)
    title: str = Field(min_length=1, max_length=120)

    # @spec SRC-21
    @field_validator("base_url")
    @classmethod
    def _https_only(cls, value: str) -> str:
        """``https`` with no credentials, query or fragment; the host is lowercased."""
        parts = urlsplit(value.strip())
        if parts.scheme.lower() != "https" or not parts.hostname:
            raise ValueError("base_url must be an https URL")
        if parts.username is not None or parts.password is not None:
            raise ValueError("base_url must not carry credentials")
        if parts.query or parts.fragment or "?" in value or "#" in value:
            raise ValueError("base_url must not have a query or fragment")
        port = parts.port  # a malformed port raises ValueError here
        netloc = parts.hostname if port in (None, 443) else f"{parts.hostname}:{port}"
        return parts._replace(scheme="https", netloc=netloc).geturl().rstrip("/")


INSTANCE_MODEL = DSpaceInstance


@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import (PLAT-3), as in openalex.py.
    return SourceSpec(
        id="dspace",
        title="DSpace",
        group="repositories",
        capabilities=frozenset({Capability.SEARCH, Capability.GET, Capability.FULLTEXT}),
        id_schemes=frozenset({"handle", "doi"}),
        hosts=frozenset({urlsplit(_KIND_BASE_URL).hostname or ""}),
        auth=None,
        # DSpace publishes no caller limit, and each repository runs its own server; a
        # conservative rate per instance [assumption].
        rate=RateSpec(rps=1, burst=3, concurrency=2),
        # Discovery queries on a large repository can take several seconds [assumption].
        timeout_s=15.0,
        # The DSpace REST page size cap (rest.cfg ``rest.max.page.size``) is 100 by
        # default; stay below it [assumption].
        max_page_size=100,
        probe=ProbeSpec(3600, "free", "GET the REST root; reports dspaceVersion"),
        docs_url="https://wiki.lyrasis.org/display/DSDOC7x/REST+API",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# @spec SRC-21
def instance_spec(base: SourceSpec, instance_id: str, cfg: BaseModel) -> SourceSpec:
    """One repository's spec: its id and title, and its base URL's host as the only host."""
    if not isinstance(cfg, DSpaceInstance):
        raise ValueError("dspace instance settings are not a DSpaceInstance")
    host = urlsplit(cfg.base_url).hostname or ""
    return dataclasses.replace(
        base,
        id=instance_id,
        title=cfg.title,
        hosts=frozenset({host}),
        instance_of=base.id,
    )


def _base_url(settings: SourceSettings) -> str:
    fields = {k: v for k, v in (settings.model_extra or {}).items() if k != "instance_of"}
    if not fields:
        return _KIND_BASE_URL
    try:
        return DSpaceInstance.model_validate(fields).base_url
    except ValueError:
        # The registry lists an invalid entry unconfigured and never calls it (5.2 row 5).
        return _KIND_BASE_URL


def _obj(value: Any, what: str) -> dict[str, Any]:
    """``value`` as a JSON object; anything else is a malformed body (``TypeError``)."""
    if not isinstance(value, dict):
        raise TypeError(f"dspace {what} is not an object")
    return value


def _values(metadata: dict[str, Any], key: str) -> list[str]:
    entries = metadata.get(key) or []
    if not isinstance(entries, list):
        raise TypeError("dspace metadata values are not a list")
    found = []
    for entry in entries:
        value = _obj(entry, "metadata value").get("value")
        if isinstance(value, str) and value.strip():
            found.append(value.strip())
    return found


def _first(metadata: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        values = _values(metadata, key)
        if values:
            return values[0]
    return None


def _author(name: str) -> Author:
    """``Family, Given`` as DSpace stores it, shown as ``Given Family``."""
    family, comma, given = name.partition(",")
    if comma and given.strip():
        return Author(name=f"{given.strip()} {family.strip()}", family=family.strip())
    return Author(name=name)


def _dois(metadata: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for key in _DOI_KEYS:
        for value in _values(metadata, key):
            lowered = value.lower()
            if not (lowered.startswith(("10.", "doi:")) or "doi.org/" in lowered.split("?")[0]):
                continue
            try:
                doi = normalize_doi(value)
            except IdentifierError:
                continue
            if doi not in found:
                found.append(doi)
    return found


def _handle(item: dict[str, Any]) -> str | None:
    value = item.get("handle")
    if not isinstance(value, str) or not value:
        return None
    try:
        return normalize_handle(value)
    except IdentifierError:
        return None


def _issued(value: str | None) -> tuple[int | None, date | None]:
    match = _YEAR.match(value or "")
    if match is None:
        return None, None
    year, month, day = match.groups()
    published = None
    if month is not None and day is not None:
        try:
            published = date(int(year), int(month), int(day))
        except ValueError:
            published = None
    return int(year), published


def _items(data: Any) -> Iterator[dict[str, Any]]:
    """The items of a ``discover/search/objects`` reply, in rank order."""
    result = _obj(_obj(_obj(data, "reply")["_embedded"], "embedded")["searchResult"], "result")
    objects = _obj(result.get("_embedded") or {}, "result embedded").get("objects") or []
    if not isinstance(objects, list):
        raise TypeError("dspace objects are not a list")
    for hit in objects:
        yield _obj(_obj(_obj(hit, "hit")["_embedded"], "hit embedded")["indexableObject"], "item")


def _page(data: Any) -> dict[str, Any]:
    result = _obj(_obj(_obj(data, "reply")["_embedded"], "embedded")["searchResult"], "result")
    return _obj(result.get("page") or {}, "page")


def _quoted(value: str) -> str:
    """A Solr phrase: the value in double quotes with ``\\`` and ``"`` escaped."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


# @spec SRC-20
class DSpaceAdapter:
    """Translates one DSpace 7 or 8 REST API; it never sleeps, retries or reads a secret."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx
        self._base = _base_url(ctx.settings)
        self._version: str | None = None
        self._version_asked = False
        # Concurrent first calls share one root request, so none returns before it.
        self._version_lock = anyio.Lock()

    async def _root_version(self) -> str | None:
        """``dspaceVersion`` from the REST root, or None when the root does not report one."""
        data: Any = await self.ctx.http.get_json(self._base, source=self.spec.id)
        version = data.get("dspaceVersion") if isinstance(data, dict) else None
        return version.strip() if isinstance(version, str) and version.strip() else None

    async def _learn_version(self) -> None:
        """Ask the root once per adapter; ``probe`` refreshes the value on its cadence.

        A failed root call does not fail the search that triggered it: the version is
        recorded metadata, and the records are already in hand.
        """
        if self._version_asked:
            return
        async with self._version_lock:
            if self._version_asked:
                return
            try:
                self._version = await self._root_version()
            except HttpError:
                self._version = None
            # Only an answer or an HTTP error counts as asked: a cancelled lookup (a call
            # deadline) leaves the next call to ask again.
            self._version_asked = True

    async def _discover(self, query: str, size: int, page: int = 0) -> Any:
        return await self.ctx.http.get_json(
            f"{self._base}/discover/search/objects",
            source=self.spec.id,
            params={"query": query, "dsoType": "ITEM", "page": str(page), "size": str(size)},
        )

    def _record(self, item: dict[str, Any]) -> WorkRecord | None:
        """One item as a ``WorkRecord``; None for an item that describes no work."""
        if item.get("entityType") in _NOT_WORKS:
            return None
        uuid = normalize_dspace_uuid(str(item["uuid"]))
        metadata = _obj(item.get("metadata") or {}, "metadata")
        title = _first(metadata, "dc.title") or item.get("name")
        if not isinstance(title, str) or not title.strip():
            return None
        handle = _handle(item)
        ids = [Identifier("handle", handle)] if handle is not None else []
        ids += [Identifier("doi", doi) for doi in _dois(metadata)]
        if not ids:
            ids = [Identifier("dspace_uuid", uuid)]
        year, published = _issued(_first(metadata, "dc.date.issued"))
        extra: dict[str, JsonValue] = {"dspace_uuid": uuid, "dspace_version": self._version}
        uri = _first(metadata, "dc.identifier.uri")
        if uri is not None:
            extra["landing_url"] = uri
        return WorkRecord(
            ids=ids,
            title=" ".join(title.split()),
            authors=[_author(name) for name in _values(metadata, "dc.contributor.author")],
            year=year,
            published_at=published,
            venue=_first(metadata, *_VENUE_KEYS),
            work_type=_first(metadata, "dc.type") or "article",
            abstract=_first(metadata, "dc.description.abstract"),
            extra=extra,
            provenance=Provenance(
                source=self.spec.id,
                upstream_id=uuid,
                adapter_version=ADAPTER_VERSION,
                retrieved_at=self.ctx.clock.now(),
            ),
        )

    # @spec SRC-20, SRC-21
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        size = min(req.limit, self.spec.max_page_size)
        page = int(req.cursor) if req.cursor else 0
        if page < 0:
            raise ValueError("negative page cursor")
        data = await self._discover(req.query, size, page)
        items = list(_items(data))
        info = _page(data)
        await self._learn_version()
        records = [r for r in (self._record(item) for item in items) if r is not None]
        total = info.get("totalElements")
        pages = info.get("totalPages")
        more = isinstance(pages, int) and page + 1 < pages
        return SearchPage(
            records=records,
            total=total if isinstance(total, int) else None,
            next_cursor=str(page + 1) if more else None,
        )

    # @spec SRC-20, SRC-21
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        """The item that carries the handle or DOI; None when no hit carries it."""
        if ident.scheme == "handle":
            wanted = normalize_handle(ident.value)
            data = await self._discover(f"handle:{_quoted(wanted)}", 1)
        elif ident.scheme == "doi":
            wanted = normalize_doi(ident.value)
            data = await self._discover(_quoted(wanted), _GET_DOI_HITS)
        else:
            return None
        items = list(_items(data))
        await self._learn_version()
        for item in items:
            record = self._record(item)
            if record is not None and any(
                (i.scheme, i.value) == (ident.scheme, wanted) for i in record.ids
            ):
                return record
        return None

    # @spec SRC-20
    @translate_errors
    async def fulltext_candidates(self, work: WorkRecord) -> list[FulltextCandidate]:
        """The PDF and HTML files of the item's ``ORIGINAL`` bundle, PDFs first."""
        uuid = await self._uuid_of(work)
        if uuid is None:
            return []
        data: Any = await self.ctx.http.get_json(
            f"{self._base}/core/items/{uuid}/bundles",
            source=self.spec.id,
            params={
                "embed": "bitstreams/format",
                "size": str(_FILES_PAGE),
                "embed.size": f"bitstreams={_FILES_PAGE}",
            },
        )
        bundles = _obj(_obj(data, "reply").get("_embedded") or {}, "embedded").get("bundles")
        if not isinstance(bundles, list):
            raise TypeError("dspace bundles are not a list")
        found: list[tuple[int, OaLocation]] = []
        for bundle in bundles:
            bundle = _obj(bundle, "bundle")
            if bundle.get("name") != "ORIGINAL":
                continue
            listed = _obj(_obj(bundle.get("_embedded") or {}, "bundle")["bitstreams"], "list")
            for bitstream in _obj(listed.get("_embedded") or {}, "list").get("bitstreams") or []:
                location = self._location(_obj(bitstream, "bitstream"))
                if location is not None:
                    found.append((0 if location.kind == "pdf" else 1, location))
        found.sort(key=lambda pair: pair[0])
        return [
            FulltextCandidate(location=location, priority=index)
            for index, (_, location) in enumerate(found)
        ]

    async def _uuid_of(self, work: WorkRecord) -> str | None:
        if work.provenance.source == self.spec.id:
            uuid = work.extra.get("dspace_uuid")
            if isinstance(uuid, str):
                return normalize_dspace_uuid(uuid)
        handle = next((i for i in work.ids if i.scheme == "handle"), None)
        if handle is None:
            return None
        record = await self.get(handle)
        uuid = record.extra.get("dspace_uuid") if record is not None else None
        return normalize_dspace_uuid(uuid) if isinstance(uuid, str) else None

    def _location(self, bitstream: dict[str, Any]) -> OaLocation | None:
        """A bitstream's content link, when it is a PDF or HTML file on this repository."""
        content = _obj(_obj(bitstream.get("_links") or {}, "links").get("content") or {}, "link")
        href = content.get("href")
        if not isinstance(href, str):
            return None
        parts = urlsplit(href)
        if parts.scheme != "https" or parts.hostname not in self.spec.hosts:
            return None
        fmt = _obj(_obj(bitstream.get("_embedded") or {}, "embedded").get("format") or {}, "fmt")
        mime = str(fmt.get("mimetype") or "").lower()
        name = str(bitstream.get("name") or "").lower()
        kind: Literal["pdf", "html"]
        if mime == "application/pdf" or (not mime and name.endswith(".pdf")):
            kind = "pdf"
        elif mime in ("text/html", "application/xhtml+xml"):
            kind = "html"
        else:
            return None
        return OaLocation(url=href, source=self.spec.id, kind=kind)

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

    # @spec SRC-21
    async def probe(self) -> ProbeResult:
        """The REST root: reachable, a HAL reply, and the ``dspaceVersion`` it reports."""
        started = self.ctx.clock.now()
        try:
            data: Any = await self.ctx.http.get_json(self._base, source=self.spec.id)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        links = data.get("_links") if isinstance(data, dict) else None
        own = links.get("self") if isinstance(links, dict) else None
        shape_ok = isinstance(own, dict) and isinstance(own.get("href"), str)
        raw = data.get("dspaceVersion") if isinstance(data, dict) else None
        version = raw.strip() if isinstance(raw, str) and raw.strip() else None
        if version is not None:
            # Records from now on carry what the repository reports today.
            self._version = version
            self._version_asked = True
        return ProbeResult(
            ok=True,
            latency_ms=int(elapsed.total_seconds() * 1000),
            shape_ok=shape_ok,
            api_version=version,
        )


ADAPTER = DSpaceAdapter
