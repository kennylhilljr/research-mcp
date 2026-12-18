"""The SerpAPI adapter: Google results through serpapi.com, a paid key (LLD-sources-v3 5.7, 5.8).

``search`` GETs ``/search.json`` with ``engine=google``, ``q``, ``num`` and ``start``. SerpAPI
takes its key only as the ``api_key`` query parameter, so ``platform/http.py`` appends it,
only for the origin in ``SPEC.auth.origins``, to the URL it sends and to no URL it logs,
records or returns (SEC-9). The adapter never sees the key and never echoes upstream text,
so the key cannot ride along in a result or an error.

``probe`` reads ``/account.json``, which costs no search and gives the searches left. That
reply also repeats the key and the account's address; the adapter keeps only the count.
A site set becomes one ``site:`` query; domains that do not fit are dropped and the page
is marked ``truncated`` (5.8).
"""

from __future__ import annotations

import functools
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

from research_mcp.core.errors import ErrorCode, HttpError, ToolError
from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import ProbeResult, Provenance, SearchPage, SearchRequest, WorkRecord
from research_mcp.core.specs import AuthSpec, ProbeSpec, RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors
from research_mcp.sources.sitequery import site_batches

ADAPTER_VERSION = "1"

_HOST = "serpapi.com"
_ORIGIN = f"https://{_HOST}"
_SEARCH_URL = f"{_ORIGIN}/search.json"
_ACCOUNT_URL = f"{_ORIGIN}/account.json"
# Google's query limit is 2048 characters [assumption: SerpAPI passes q through].
MAX_QUERY_CHARS = 2048
_PROBE_CADENCE_S = 6 * 3600
# SerpAPI's reply, with HTTP 200, when Google found nothing.
_NO_RESULTS = "hasn't returned any results"
_DIGITS = re.compile(r"[0-9]{1,6}")


# @spec SRC-20, SRC-33
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import (PLAT-3), as in openalex.py.
    return SourceSpec(
        id="serpapi",
        title="SerpAPI (Google results)",
        group="web",
        capabilities=frozenset({Capability.SEARCH}),
        id_schemes=frozenset({"url"}),
        hosts=frozenset({_HOST}),
        auth=AuthSpec(
            secrets=("SERPAPI_API_KEY",),
            required=True,
            # The API offers nothing but the query parameter (LLD-sources-v3 4).
            placement="query",
            param="api_key",
            origins=(_ORIGIN,),
            signup_url="https://serpapi.com/users/sign_up",
            validation="probe",
        ),
        # Plans cap hourly throughput, not a per-second rate; one a second stays well
        # inside every plan [assumption]. The daily cap is budget_cap (5.9).
        rate=RateSpec(rps=1, burst=1, concurrency=1),
        timeout_s=15.0,
        # Google returns at most 10 organic results a page [assumption].
        max_page_size=10,
        probe=ProbeSpec(_PROBE_CADENCE_S, "free", "GET account.json; no search cost"),
        enabled_by_default=False,
        docs_url="https://serpapi.com/search-api",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _start(cursor: str | None) -> int:
    if cursor is None:
        return 0
    if not _DIGITS.fullmatch(cursor):
        raise ToolError(ErrorCode.INVALID_ARGUMENT, "invalid cursor for serpapi")
    return int(cursor)


def _organic(data: Any) -> list[Any] | None:
    """The organic results; None when SerpAPI reports that Google found nothing."""
    if not isinstance(data, dict):
        raise TypeError("serpapi reply is not an object")
    results = data.get("organic_results")
    if results is None:
        error = data.get("error")
        if isinstance(error, str) and _NO_RESULTS in error:
            return None
        if error is not None:
            # The message is upstream text; it is not passed on (SRC-33).
            raise HttpError(ErrorCode.UPSTREAM_ERROR, detail="upstream_reported_error")
        if not isinstance(data.get("search_metadata"), dict):
            raise ValueError("serpapi reply has no search_metadata")
        return None
    if not isinstance(results, list) or not all(isinstance(r, dict) for r in results):
        raise TypeError("serpapi organic_results is not a list of objects")
    return results


def _next_start(data: Any) -> int | None:
    """``start`` of SerpAPI's own next-page link, which counts the results it really gave."""
    pagination = data.get("serpapi_pagination")
    link = pagination.get("next") if isinstance(pagination, dict) else None
    if not isinstance(link, str):
        return None
    values = parse_qs(urlsplit(link).query).get("start") or []
    value = values[0] if values else ""
    return int(value) if _DIGITS.fullmatch(value) else None


def _total(data: Any) -> int | None:
    info = data.get("search_information")
    total = info.get("total_results") if isinstance(info, dict) else None
    return total if isinstance(total, int) and not isinstance(total, bool) else None


# @spec SRC-20
class SerpApiAdapter:
    """Translates SerpAPI's Google engine; it never sleeps, retries or reads a secret."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    def _record(self, result: Any) -> WorkRecord:
        url = normalize_url(result["link"])
        title = " ".join(str(result.get("title") or "").split()) or url
        snippet = " ".join(str(result.get("snippet") or "").split())
        venue = result.get("source") or result.get("displayed_link")
        return WorkRecord(
            ids=[Identifier("url", url)],
            title=title,
            work_type="webpage",
            venue=str(venue) if venue else None,
            abstract=snippet or None,
            provenance=Provenance(
                source=self.spec.id,
                upstream_id=url,
                adapter_version=ADAPTER_VERSION,
                retrieved_at=self.ctx.clock.now(),
            ),
        )

    # @spec SRC-33
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        num = max(1, min(req.limit, self.spec.max_page_size))
        start = _start(req.cursor)
        query, truncated = req.query, False
        if req.site_domains:
            batches = site_batches(req.query, req.site_domains, MAX_QUERY_CHARS, 1)
            query, truncated = batches.queries[0], batches.truncated
        params = {"engine": "google", "q": query, "num": str(num)}
        if start:
            params["start"] = str(start)
        data: Any = await self.ctx.http.get_json(_SEARCH_URL, source=self.spec.id, params=params)
        results = _organic(data)
        if results is None:
            return SearchPage(records=[], total=0, truncated=truncated)
        next_start = _next_start(data)
        return SearchPage(
            records=[self._record(result) for result in results],
            total=_total(data),
            next_cursor=str(next_start) if next_start is not None else None,
            truncated=truncated,
        )

    async def probe(self) -> ProbeResult:
        started = self.ctx.clock.now()
        try:
            data: Any = await self.ctx.http.get_json(_ACCOUNT_URL, source=self.spec.id)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        # Only the count is read: the reply also holds the key and the account address.
        left = data.get("total_searches_left") if isinstance(data, dict) else None
        shape_ok = isinstance(left, int) and not isinstance(left, bool)
        return ProbeResult(
            ok=True,
            latency_ms=int(elapsed.total_seconds() * 1000),
            shape_ok=shape_ok,
            quota_remaining=str(left) if shape_ok else None,
        )


ADAPTER = SerpApiAdapter
