"""The Programmable Search adapter: Google's Custom Search JSON API (LLD-sources-v3 5.7, 5.8).

``search`` GETs ``/customsearch/v1`` with ``cx``, ``q``, ``num`` and ``start``. The key goes in
the ``x-goog-api-key`` header, attached by ``platform/http.py`` only for the origin in
``SPEC.auth.origins``; the adapter never sees it. The key is the one ``google_devknowledge``
uses, as in v1 (LLD-sources-v3 4). The engine id comes from ``sources.google_pse.engine_id``,
a setting, not a secret; ``REQUIRED_SETTINGS`` makes the registry list the source
``unconfigured`` while it is unset (LLD-sources-v4 5.2 row 4a).

Google retires the API on 2027-01-01, so the spec carries ``shutdown_on`` and the registry
shows ``deprecated(days)`` until then (SRC-33). There is no free probe: ``probe`` spends one
query every 24 h. A site set becomes one ``site:`` query; domains that do not fit are
dropped and the page is marked ``truncated`` (5.8).
"""

from __future__ import annotations

import functools
import re
from datetime import date
from typing import Any

from research_mcp.core.errors import ErrorCode, HttpError, ToolError
from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import ProbeResult, Provenance, SearchPage, SearchRequest, WorkRecord
from research_mcp.core.specs import AuthSpec, ProbeSpec, RateSpec
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors
from research_mcp.sources.sitequery import site_batches

ADAPTER_VERSION = "1"

_HOST = "www.googleapis.com"
_ORIGIN = f"https://{_HOST}"
_SEARCH_URL = f"{_ORIGIN}/customsearch/v1"
SHUTDOWN_ON = date(2027, 1, 1)
# Google's query limit is 2048 characters [assumption].
MAX_QUERY_CHARS = 2048
# ``start`` is 1-based and the API refuses start + num > 100, so the last start is 99.
_START_PLUS_NUM = 100
_LAST_START = _START_PLUS_NUM - 1
_DIGITS = re.compile(r"[0-9]{1,3}")
_PROBE_QUERY = "research"
_PROBE_CADENCE_S = 24 * 3600
_KIND = "customsearch#search"
# Engine ids are "<digits>:<letters>" (older) or a hex-like token (newer) [assumption].
_ENGINE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_-]{0,99}")
# Keys under ``sources.google_pse`` the registry requires (LLD-sources-v4 2.3, row 4a).
REQUIRED_SETTINGS = ("engine_id",)


# @spec SRC-20, SRC-33
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import (PLAT-3), as in openalex.py.
    return SourceSpec(
        id="google_pse",
        title="Google Programmable Search",
        group="web",
        capabilities=frozenset({Capability.SEARCH}),
        id_schemes=frozenset({"url"}),
        hosts=frozenset({_HOST}),
        auth=AuthSpec(
            secrets=("GOOGLE_DEVKNOWLEDGE_API_KEY",),
            required=True,
            placement="header",
            param="x-goog-api-key",
            origins=(_ORIGIN,),
            signup_url="https://developers.google.com/custom-search/v1/introduction",
            validation="probe",
        ),
        # The default quota is 100 queries a minute per project; one a second stays inside
        # it [assumption]. The daily cap is budget_cap (5.9).
        rate=RateSpec(rps=1, burst=1, concurrency=1),
        timeout_s=10.0,
        # The API's largest ``num``.
        max_page_size=10,
        probe=ProbeSpec(_PROBE_CADENCE_S, "metered", "One query every 24 h; no free probe"),
        enabled_by_default=False,
        shutdown_on=SHUTDOWN_ON,
        docs_url="https://developers.google.com/custom-search/v1/reference/rest/v1/cse/list",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def engine_id(settings: SourceSettings) -> str | None:
    """``sources.google_pse.engine_id``, or None when unset or not an engine id."""
    value = (settings.model_extra or {}).get("engine_id")
    if isinstance(value, str) and _ENGINE_ID.fullmatch(value):
        return value
    return None


def _start(cursor: str | None) -> int:
    if cursor is None:
        return 1
    if not _DIGITS.fullmatch(cursor) or not 1 <= int(cursor) <= _LAST_START:
        raise ToolError(ErrorCode.INVALID_ARGUMENT, "invalid cursor for google_pse")
    return int(cursor)


def _items(data: Any) -> list[Any]:
    if not isinstance(data, dict) or data.get("kind") != _KIND:
        raise ValueError("programmable search reply is not a search response")
    items = data.get("items") or []
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise TypeError("programmable search items are not a list of objects")
    return items


def _total(data: Any) -> int | None:
    info = data.get("searchInformation")
    total = info.get("totalResults") if isinstance(info, dict) else None
    return int(total) if isinstance(total, str) and re.fullmatch(r"[0-9]+", total) else None


def _next_start(data: Any) -> int | None:
    queries = data.get("queries")
    pages = queries.get("nextPage") if isinstance(queries, dict) else None
    page = pages[0] if isinstance(pages, list) and pages else None
    start = page.get("startIndex") if isinstance(page, dict) else None
    if isinstance(start, int) and not isinstance(start, bool) and 1 <= start <= _LAST_START:
        return start
    return None


# @spec SRC-20
class GooglePseAdapter:
    """Translates the Custom Search JSON API; it never sleeps, retries or reads a secret."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx
        self._cx = engine_id(ctx.settings)

    def _params(self, query: str, num: int, start: int) -> dict[str, str]:
        # The registry lists the source unconfigured while engine_id is unset (row 4a), so
        # a call without cx comes only from a malformed id or the conformance suite's
        # default entry; Google answers 400.
        params = {"q": query, "num": str(num)}
        if self._cx is not None:
            params["cx"] = self._cx
        if start > 1:
            params["start"] = str(start)
        return params

    def _record(self, item: Any) -> WorkRecord:
        url = normalize_url(item["link"])
        title = " ".join(str(item.get("title") or "").split()) or url
        snippet = " ".join(str(item.get("snippet") or "").split())
        venue = item.get("displayLink")
        return WorkRecord(
            ids=[Identifier("url", url)],
            title=title,
            work_type="webpage",
            venue=str(venue) if venue else None,
            abstract=snippet or None,
            provenance=Provenance(
                source=self.spec.id,
                upstream_id=str(item.get("cacheId") or url),
                adapter_version=ADAPTER_VERSION,
                retrieved_at=self.ctx.clock.now(),
            ),
        )

    # @spec SRC-33
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        start = _start(req.cursor)
        # Near the end of the results, ask only for what the API still serves.
        num = max(1, min(req.limit, self.spec.max_page_size, _START_PLUS_NUM - start))
        query, truncated = req.query, False
        if req.site_domains:
            batches = site_batches(req.query, req.site_domains, MAX_QUERY_CHARS, 1)
            query, truncated = batches.queries[0], batches.truncated
        data: Any = await self.ctx.http.get_json(
            _SEARCH_URL, source=self.spec.id, params=self._params(query, num, start)
        )
        items = _items(data)
        next_start = _next_start(data)
        return SearchPage(
            records=[self._record(item) for item in items],
            total=_total(data),
            next_cursor=str(next_start) if next_start is not None else None,
            truncated=truncated,
        )

    async def probe(self) -> ProbeResult:
        started = self.ctx.clock.now()
        try:
            data: Any = await self.ctx.http.get_json(
                _SEARCH_URL, source=self.spec.id, params=self._params(_PROBE_QUERY, 1, 1)
            )
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            shape_ok = all(isinstance(item.get("link"), str) for item in _items(data))
        except (TypeError, ValueError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=shape_ok
        )


ADAPTER = GooglePseAdapter
