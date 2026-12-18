"""The NVD adapter: the CVE API 2.0, JSON over https, an optional key (LLD-sources-v3 5.1;
PRD-sources-v5 SRC-20, catalog row 30).

A CVE id has no registered identifier scheme, so a record's id is its NVD detail page
(``https://nvd.nist.gov/vuln/detail/<CVE id>``) as a normalized ``url`` identifier, with
the CVE id kept in ``extra``. ``get`` reads the CVE id out of that url, or anywhere in the
identifier's value, and otherwise passes the value through as the CVE id. The key, when
the owner has one, goes in the ``apiKey`` header and only raises the rate NVD allows.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import (
    CitationPage,
    FulltextCandidate,
    JsonValue,
    ProbeResult,
    Provenance,
    SearchPage,
    SearchRequest,
    WorkRecord,
)
from research_mcp.core.specs import AuthSpec, RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"

_HOST = "services.nvd.nist.gov"
_CVES_URL = f"https://{_HOST}/rest/json/cves/2.0"
_DETAIL_URL = "https://nvd.nist.gov/vuln/detail/"
_PROBE_CVE = "CVE-2021-44228"
_CVE_ID = re.compile(r"CVE-[0-9]{4}-[0-9]{4,}", re.IGNORECASE)
# The CVSS metric blocks, newest version first; the first one present is the record's.
_CVSS_KEYS = ("cvssMetricV40", "cvssMetricV31", "cvssMetricV30", "cvssMetricV2")


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="nvd",
        title="NIST National Vulnerability Database",
        group="standards",
        capabilities=frozenset({Capability.SEARCH, Capability.GET}),
        id_schemes=frozenset({"url"}),
        hosts=frozenset({_HOST}),
        auth=AuthSpec(
            secrets=("NVD_API_KEY",),
            required=False,
            placement="header",
            param="apiKey",
            origins=(f"https://{_HOST}",),
            signup_url="https://nvd.nist.gov/developers/request-an-api-key",
        ),
        # NVD publishes 5 requests per rolling 30 seconds without a key and 50 with one;
        # the key is optional, so the spec holds the keyless rate. A burst above 1 would
        # let a refilled bucket exceed 5 calls in one 30 second window.
        rate=RateSpec(rps=5 / 30, burst=1, concurrency=1),
        # resultsPerPage allows 2000; a page of CVEs with configurations is large.
        max_page_size=100,
        docs_url="https://nvd.nist.gov/developers/vulnerabilities",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def cve_from_ident(ident: Identifier) -> str:
    """The CVE id in an identifier's value (a detail url or a bare id), upper case; the
    value itself when it holds none."""
    found = _CVE_ID.search(ident.value)
    return found.group(0).upper() if found else ident.value


def _detail_identifier(cve_id: str) -> Identifier:
    return Identifier("url", normalize_url(f"{_DETAIL_URL}{cve_id}"))


def _english(descriptions: Any) -> str | None:
    for entry in descriptions or []:
        if entry.get("lang") == "en" and entry.get("value"):
            return str(entry["value"])
    return None


def _severity(metrics: Any) -> dict[str, Any]:
    for key in _CVSS_KEYS:
        for metric in (metrics or {}).get(key) or []:
            data = metric.get("cvssData") or {}
            if data.get("baseScore") is None:
                continue
            return {
                "cvss_version": data.get("version"),
                "cvss_score": data.get("baseScore"),
                "cvss_severity": data.get("baseSeverity") or metric.get("baseSeverity"),
                "cvss_vector": data.get("vectorString"),
            }
    return {}


def _weaknesses(cve: Any) -> list[JsonValue]:
    found: list[JsonValue] = []
    for weakness in cve.get("weaknesses") or []:
        for entry in weakness.get("description") or []:
            value = entry.get("value")
            if value and value not in found:
                found.append(str(value))
    return found


def _references(cve: Any) -> list[JsonValue]:
    return [str(ref["url"]) for ref in cve.get("references") or []]


def _work_record(cve: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    cve_id = str(cve["id"]).upper()
    if not _CVE_ID.fullmatch(cve_id):
        raise ValueError("nvd item has no CVE id")
    published = datetime.fromisoformat(cve["published"]) if cve.get("published") else None
    return WorkRecord(
        ids=[_detail_identifier(cve_id)],
        title=cve_id,
        year=published.year if published else None,
        published_at=published.date() if published else None,
        venue="NVD",
        work_type="vulnerability",
        abstract=_english(cve.get("descriptions")),
        extra={
            "cve_id": cve_id,
            "vuln_status": cve.get("vulnStatus"),
            "last_modified": cve.get("lastModified"),
            "weaknesses": _weaknesses(cve),
            "references": _references(cve),
            **_severity(cve.get("metrics")),
        },
        provenance=Provenance(
            source=source_id,
            upstream_id=cve_id,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


class NvdAdapter:
    """Translates the NVD CVE API 2.0; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _cves(self, params: dict[str, str]) -> Any:
        return await self.ctx.http.get_json(_CVES_URL, source=self.spec.id, params=params)

    async def _by_id(self, cve_id: str) -> Any:
        """The response for one CVE id; ``None`` for a 404 (NVD's answer to an unknown id)."""
        try:
            return await self._cves({"cveId": cve_id})
        except HttpError as exc:
            if exc.code is ErrorCode.NOT_FOUND:
                return None
            raise

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        start = int(req.cursor) if req.cursor else 0
        query = req.query.strip()
        exact = _CVE_ID.fullmatch(query)
        params = {"resultsPerPage": str(limit), "startIndex": str(start)}
        if exact:
            # A CVE id as the query names one record; a keyword search would not find it.
            params["cveId"] = query.upper()
        else:
            params["keywordSearch"] = query
        data: Any = await self._cves(params)
        items = data["vulnerabilities"]
        total = data.get("totalResults")
        now = self.ctx.clock.now()
        records = [_work_record(item["cve"], self.spec.id, now) for item in items]
        next_start = start + limit
        next_cursor = str(next_start) if total is not None and next_start < total else None
        return SearchPage(records=records, total=total, next_cursor=next_cursor)

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        data = await self._by_id(cve_from_ident(ident))
        if data is None:
            return None
        items = data["vulnerabilities"]
        if not items:
            return None
        return _work_record(items[0]["cve"], self.spec.id, self.ctx.clock.now())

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
            data = await self._by_id(_PROBE_CVE)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            cve = data["vulnerabilities"][0]["cve"]
            shape_ok = bool(cve.get("id")) and bool(cve.get("descriptions"))
        except (KeyError, TypeError, IndexError, AttributeError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=shape_ok
        )


ADAPTER = NvdAdapter
