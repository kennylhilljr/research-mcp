"""The OSF Preprints adapter: JSON over https, no credential (LLD-sources-v3 5.1;
PRD-sources-v5 SRC-20, catalog row 16: search, get and fulltext, "providers as a filter
(PsyArXiv, SocArXiv)"; v1's separate PsyArXiv tool becomes that filter).

``search`` goes to SHARE (``share.osf.io``), the Center for Open Science's search index for
OSF, because the OSF API's own ``filter[title]`` matches the query as one substring.
``SearchFilters.provider`` (``psyarxiv``, ``socarxiv`` and so on) narrows it to one OSF
preprint provider. ``get`` reads ``api.osf.io/v2/preprints/<guid>/``. A record's ids are
its OSF page as a ``url`` identifier and, when it has one, its preprint DOI. The fulltext
candidate is OSF's download link for the preprint's primary file.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, Literal
from urllib.parse import parse_qs, quote, urlsplit

from pydantic import BaseModel

from research_mcp.core.errors import ErrorCode, HttpError, ToolError
from research_mcp.core.ids import Identifier, normalize_doi, normalize_url
from research_mcp.core.models import (
    Author,
    CitationPage,
    FulltextCandidate,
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

_API_HOST = "api.osf.io"
_SEARCH_HOST = "share.osf.io"
_PREPRINTS_URL = f"https://{_API_HOST}/v2/preprints"
_SEARCH_URL = f"https://{_SEARCH_HOST}/trove/index-card-search"
_SITE = "https://osf.io"
_DOI_URL = re.compile(r"https?://(?:dx\.)?doi\.org/(10\..+)", re.I)
_PROVIDER = re.compile(r"[a-z0-9-]{1,64}")
_PROBE_GUID = "3ar8e"


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="osf",
        title="OSF Preprints",
        group="preprints",
        capabilities=frozenset({Capability.SEARCH, Capability.GET, Capability.FULLTEXT}),
        id_schemes=frozenset({"doi", "url"}),
        hosts=frozenset({_API_HOST, _SEARCH_HOST}),
        auth=None,
        # OSF and SHARE publish no anonymous caller number; a conservative rate
        # [assumption].
        rate=RateSpec(rps=1, burst=3, concurrency=2),
        timeout_s=15.0,
        docs_url="https://developer.osf.io",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def guid_of(ident: Identifier) -> str:
    """The OSF guid an identifier names: the last path segment of an OSF url
    (``https://osf.io/preprints/psyarxiv/3ar8e_v5/`` gives ``3ar8e_v5``) or of a preprint
    DOI's suffix (``10.31234/osf.io/3ar8e`` gives ``3ar8e``)."""
    value = urlsplit(ident.value).path if ident.scheme == "url" else ident.value
    segments = [segment for segment in value.split("/") if segment]
    if not segments:
        raise ValueError("identifier names no OSF guid")
    return segments[-1]


def _download(guid: str) -> OaLocation:
    # OSF redirects /download/<preprint guid>/ to the preprint's primary file, usually a
    # PDF [assumption: the fetch step checks the content type it gets].
    return OaLocation(url=f"{_SITE}/download/{guid}/", source="osf", kind="pdf")


def _date(text: Any) -> date | None:
    return date.fromisoformat(str(text)[:10]) if text else None


def _record(
    *,
    guid: str,
    page_url: str,
    doi: str | None,
    title: Any,
    fields: dict[str, Any],
    retrieved_at: datetime,
) -> WorkRecord:
    if not title:
        raise ValueError("osf preprint has no title")
    ids = [Identifier("url", normalize_url(page_url))]
    if doi:
        ids.insert(0, Identifier("doi", normalize_doi(doi)))
    published = fields.pop("published_at")
    return WorkRecord(
        ids=ids,
        title=" ".join(str(title).split()),
        year=published.year if published else None,
        published_at=published,
        work_type="preprint",
        oa_locations=[_download(guid)],
        provenance=Provenance(
            source="osf",
            upstream_id=guid,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
        **fields,
    )


def _values(card: Any, key: str) -> list[str]:
    """The ``@value`` strings of a SHARE card field (a list of ``{"@value": ...}``)."""
    return [str(item["@value"]) for item in card.get(key) or [] if "@value" in item]


def _first(card: Any, key: str) -> str | None:
    return next(iter(_values(card, key)), None)


def _card_record(card: Any, retrieved_at: datetime) -> WorkRecord:
    """One SHARE index card (``Accept: application/json``) as a record."""
    page_url = str(card["@id"])
    guid = guid_of(Identifier("url", page_url))
    doi = next(
        (
            match.group(1)
            for value in _values(card, "identifier")
            if (match := _DOI_URL.match(value))
        ),
        None,
    )
    publisher: Any = next(iter(card.get("publisher") or []), {})
    authors = [
        Author(name=name, family=_first(creator, "foaf:familyName"))
        for creator in card.get("creator") or []
        if (name := _first(creator, "name"))
    ]
    fields = {
        "authors": authors,
        "abstract": _first(card, "description"),
        "venue": _first(publisher, "name"),
        "published_at": _date(_first(card, "dateAccepted") or _first(card, "dateCreated")),
        "extra": {"provider": publisher["@id"].rstrip("/").rsplit("/", 1)[-1]}
        if "@id" in publisher
        else {},
    }
    return _record(
        guid=guid,
        page_url=page_url,
        doi=doi,
        title=_first(card, "title"),
        fields=fields,
        retrieved_at=retrieved_at,
    )


def _contributor(entry: Any) -> Author | None:
    """A ``bibliographic_contributors`` embed: a registered user, or an unregistered name."""
    user = ((entry.get("embeds") or {}).get("users") or {}).get("data") or {}
    attributes = user.get("attributes") or {}
    name = attributes.get("full_name") or (entry.get("attributes") or {}).get(
        "unregistered_contributor"
    )
    if not name:
        return None
    return Author(name=str(name), family=attributes.get("family_name") or None)


def _preprint_record(data: Any, retrieved_at: datetime) -> WorkRecord:
    """One OSF API ``preprints`` resource (with contributors embedded) as a record."""
    attributes = data["attributes"]
    links = data.get("links") or {}
    doi_match = _DOI_URL.match(str(links.get("preprint_doi") or ""))
    provider = (((data.get("relationships") or {}).get("provider") or {}).get("data") or {}).get(
        "id"
    )
    contributors = ((data.get("embeds") or {}).get("bibliographic_contributors") or {}).get(
        "data"
    ) or []
    extra: dict[str, Any] = {"version": attributes.get("version")}
    if provider:
        extra["provider"] = provider
    if attributes.get("doi"):
        extra["published_doi"] = normalize_doi(attributes["doi"])
    fields = {
        "authors": [author for entry in contributors if (author := _contributor(entry))],
        "abstract": attributes.get("description") or None,
        "venue": provider,
        "published_at": _date(attributes.get("date_published")),
        "extra": extra,
    }
    guid = str(data["id"])
    return _record(
        guid=guid,
        page_url=str(links.get("html") or f"{_SITE}/{guid}"),
        doi=doi_match.group(1) if doi_match else None,
        title=attributes.get("title"),
        fields=fields,
        retrieved_at=retrieved_at,
    )


def _next_cursor(links: Any) -> str | None:
    """SHARE's ``page[cursor]`` out of its ``links.next`` url."""
    next_url = (links or {}).get("next")
    if not next_url:
        return None
    found = parse_qs(urlsplit(str(next_url)).query).get("page[cursor]")
    return found[0] if found else None


class OsfAdapter:
    """Translates SHARE and the OSF API; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _preprint(self, guid: str) -> Any:
        """``preprints/<guid>/`` with contributors embedded; ``None`` for a 404."""
        try:
            return await self.ctx.http.get_json(
                f"{_PREPRINTS_URL}/{quote(guid, safe='')}/",
                source=self.spec.id,
                params={"embed": "bibliographic_contributors"},
            )
        except HttpError as exc:
            if exc.code is ErrorCode.NOT_FOUND:
                return None
            raise

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        params = {"cardSearchText": req.query, "cardSearchFilter[resourceType]": "Preprint"}
        # SHARE's cursor carries the page size and may not be sent with page[size].
        if req.cursor:
            params["page[cursor]"] = req.cursor
        else:
            params["page[size]"] = str(limit)
        provider = (req.filters.provider or "").strip().lower()
        if provider:
            if not _PROVIDER.fullmatch(provider):
                raise ToolError(
                    ErrorCode.INVALID_ARGUMENT,
                    "osf provider must be an OSF preprint provider id, such as psyarxiv",
                )
            params["cardSearchFilter[publisher]"] = f"{_SITE}/preprints/{provider}"
        data: Any = await self.ctx.http.get_json(
            _SEARCH_URL,
            source=self.spec.id,
            params=params,
            headers={"Accept": "application/json"},
        )
        cards = data["data"]
        if not isinstance(cards, list):
            raise TypeError("share data is not a list")
        total = (data.get("meta") or {}).get("total")
        records = [_card_record(card, self.ctx.clock.now()) for card in cards]
        return SearchPage(
            records=records,
            total=total if isinstance(total, int) else None,
            next_cursor=_next_cursor(data.get("links")) if records else None,
        )

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        data = await self._preprint(guid_of(ident))
        if data is None:
            return None
        return _preprint_record(data["data"], self.ctx.clock.now())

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
            data = await self._preprint(_PROBE_GUID)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            resource = (data or {})["data"]
            shape_ok = bool(resource.get("id")) and bool(resource["attributes"].get("title"))
        except (KeyError, TypeError, AttributeError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = OsfAdapter
