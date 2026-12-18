"""The Brave Search adapter: the web search API, a paid key (LLD-sources-v3 5.7, 5.8).

``search`` GETs ``/res/v1/web/search`` with ``q``, ``count`` and ``offset``. The key goes in
the ``X-Subscription-Token`` header, attached by ``platform/http.py`` only for the origin
in ``SPEC.auth.origins``; the adapter never sees it. Brave has no free probe, so ``probe``
spends one query every 24 h; the rate-limit headers of every call are parsed passively by
the HTTP client into the call record.

A site set is split by ``site_batches`` into at most three queries of at most 380
characters, because Brave rejects a ``q`` over 400 characters; the batches run as separate
calls (each counts against the cap, 5.9) and their results are merged. Each batch asks for
an equal share of the page and every result it returns is kept, so the next page (the next
``offset`` of every batch) follows on without a gap. A limit below the number of batches
uses only that many batches and marks the page ``truncated``.
"""

from __future__ import annotations

import functools
import html
import re
from typing import Any

from research_mcp.core.errors import ErrorCode, HttpError, ToolError
from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import ProbeResult, Provenance, SearchPage, SearchRequest, WorkRecord
from research_mcp.core.specs import AuthSpec, ProbeSpec, RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors
from research_mcp.sources.sitequery import site_batches

ADAPTER_VERSION = "1"

_HOST = "api.search.brave.com"
_ORIGIN = f"https://{_HOST}"
_SEARCH_URL = f"{_ORIGIN}/res/v1/web/search"
# Brave rejects a q over 400 characters (HTTP 422), so batches stay under 380 (5.8).
MAX_QUERY_CHARS = 380
MAX_BATCHES = 3
# Brave's offset counts pages of ``count`` results and stops at 9.
_MAX_OFFSET = 9
_PROBE_QUERY = "research"
_PROBE_CADENCE_S = 24 * 3600
_TAG = re.compile(r"<[^>]+>")
_DIGITS = re.compile(r"[0-9]{1,3}")


# @spec SRC-20, SRC-33
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import (PLAT-3), as in openalex.py.
    return SourceSpec(
        id="brave_search",
        title="Brave Search",
        group="web",
        capabilities=frozenset({Capability.SEARCH}),
        id_schemes=frozenset({"url"}),
        hosts=frozenset({_HOST}),
        auth=AuthSpec(
            secrets=("BRAVE_SEARCH_API_KEY",),
            required=True,
            placement="header",
            param="X-Subscription-Token",
            origins=(_ORIGIN,),
            signup_url="https://brave.com/search/api/",
            validation="probe",
        ),
        # The free plan allows one query a second [assumption: paid plans allow more, and
        # one a second keeps every plan inside its limit]. The daily cap is budget_cap (5.9).
        rate=RateSpec(rps=1, burst=1, concurrency=1),
        timeout_s=10.0,
        # The API's largest ``count``.
        max_page_size=20,
        probe=ProbeSpec(
            _PROBE_CADENCE_S,
            "metered",
            "One query every 24 h; rate-limit headers are parsed passively on every call",
        ),
        enabled_by_default=False,
        docs_url="https://api-dashboard.search.brave.com/app/documentation/web-search/get-started",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _text(value: Any) -> str:
    """Brave marks matches with ``<strong>`` and escapes entities; keep the plain text."""
    return " ".join(html.unescape(_TAG.sub("", str(value))).split())


def _offset(cursor: str | None) -> int:
    if cursor is None:
        return 0
    if not _DIGITS.fullmatch(cursor) or int(cursor) > _MAX_OFFSET:
        raise ToolError(ErrorCode.INVALID_ARGUMENT, "invalid cursor for brave_search")
    return int(cursor)


def _results(data: Any) -> tuple[list[Any], bool]:
    """The web results and whether Brave has another page; no ``web`` key means none."""
    if not isinstance(data, dict) or data.get("type") != "search":
        raise ValueError("brave reply is not a search response")
    web = data.get("web") or {}
    query = data.get("query") or {}
    if not isinstance(web, dict) or not isinstance(query, dict):
        raise TypeError("brave web or query is not an object")
    results = web.get("results") or []
    if not isinstance(results, list) or not all(isinstance(r, dict) for r in results):
        raise TypeError("brave web results are not a list of objects")
    return results, bool(query.get("more_results_available"))


def _interleaved(batches: list[list[Any]]) -> list[Any]:
    """One result from each batch in turn, so a later batch is not crowded out."""
    merged: list[Any] = []
    for position in range(max((len(batch) for batch in batches), default=0)):
        merged.extend(batch[position] for batch in batches if position < len(batch))
    return merged


# @spec SRC-20
class BraveSearchAdapter:
    """Translates the Brave web search API; it never sleeps, retries or reads a secret."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    def _record(self, result: Any) -> WorkRecord:
        url = normalize_url(result["url"])
        title = _text(result.get("title") or "") or url
        description = _text(result.get("description") or "")
        profile = result.get("profile")
        venue = profile.get("name") if isinstance(profile, dict) else None
        return WorkRecord(
            ids=[Identifier("url", url)],
            title=title,
            work_type="webpage",
            venue=str(venue) if venue else None,
            abstract=description or None,
            provenance=Provenance(
                source=self.spec.id,
                upstream_id=url,
                adapter_version=ADAPTER_VERSION,
                retrieved_at=self.ctx.clock.now(),
            ),
        )

    async def _call(self, query: str, count: int, offset: int) -> tuple[list[Any], bool]:
        params = {"q": query, "count": str(count)}
        if offset:
            params["offset"] = str(offset)
        data = await self.ctx.http.get_json(
            _SEARCH_URL,
            source=self.spec.id,
            params=params,
            headers={"Accept": "application/json"},
        )
        return _results(data)

    # @spec SRC-33
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        count = max(1, min(req.limit, self.spec.max_page_size))
        offset = _offset(req.cursor)
        truncated = False
        if req.site_domains:
            batches = site_batches(req.query, req.site_domains, MAX_QUERY_CHARS, MAX_BATCHES)
            queries, truncated = batches.queries, batches.truncated
        else:
            queries = [req.query]
        if len(queries) > count:
            # Fewer results than batches: one each from the first ``count`` batches, so the
            # page never passes the limit; the rest of the domains are dropped.
            queries, truncated = queries[:count], True
        # An equal share per batch; the offset pages through each batch in steps of it.
        share = count // len(queries)
        found: list[list[Any]] = []
        more = False
        for query in queries:
            results, has_more = await self._call(query, share, offset)
            found.append(results)
            more = more or has_more
        records: list[WorkRecord] = []
        seen: set[str] = set()
        for result in _interleaved(found):
            record = self._record(result)
            url = record.ids[0].value
            if url not in seen:
                seen.add(url)
                records.append(record)
        return SearchPage(
            records=records,
            next_cursor=str(offset + 1) if more and offset < _MAX_OFFSET else None,
            truncated=truncated,
        )

    async def probe(self) -> ProbeResult:
        started = self.ctx.clock.now()
        try:
            data: Any = await self.ctx.http.get_json(
                _SEARCH_URL,
                source=self.spec.id,
                params={"q": _PROBE_QUERY, "count": "1"},
                headers={"Accept": "application/json"},
            )
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            results, _ = _results(data)
            shape_ok = all(isinstance(r.get("url"), str) for r in results)
        except (TypeError, ValueError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=shape_ok
        )


ADAPTER = BraveSearchAdapter
