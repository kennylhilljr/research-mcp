"""Cross-source search: selection, fan-out, merge, ranking and the combined cursor.

LLD-search-v4 5.4; the ``web`` fallback chain and site sets: LLD-sources-v3 5.8 and 5.9.
Search recording is an injected port. Its default does nothing; ``store_recorder`` builds
the ``searches`` row of LLD-search-v4 5.11 and hands it to ``StateStore.search_put`` or to
a writer that calls it off the request path (the composition root wires it; SRCH-34).
"""

import hashlib
import json
import logging
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import Literal

import anyio
from ulid import ULID

from research_mcp.core.budget import decode_cursor, encode_cursor
from research_mcp.core.envelope import SourceStatus
from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.core.models import (
    Clock,
    FederatedResult,
    JsonValue,
    SearchFilters,
    SearchPage,
    SearchRequest,
    Work,
)
from research_mcp.platform.logging import query_hash
from research_mcp.platform.stores import SearchRow
from research_mcp.services.works import Answer, group, merge, run_sources
from research_mcp.settings import Settings
from research_mcp.sources.base import Capability, SourceAdapter
from research_mcp.sources.registry import Selected, SourceRegistry
from research_mcp.sources.sitequery import resolve_site_set

RRF_K = 60
MULTI_SOURCE_BOOST = 0.1
_log = logging.getLogger(__name__)

# Upstream type names mapped onto the ``search`` tool's ``work_type`` values, so a
# ``work_type`` filter matches Crossref, OpenAlex and ERIC records alike [assumption].
_WORK_TYPES = {
    "journal-article": "article",
    "proceedings-article": "article",
    "review": "article",
    "letter": "article",
    "editorial": "article",
    "posted-content": "preprint",
    "monograph": "book",
    "edited-book": "book",
    "reference-book": "book",
    "book-part": "book-chapter",
    "book-section": "book-chapter",
    "dissertation": "thesis",
    "report-component": "report",
    "software": "code",
    "journal articles": "article",
    "books": "book",
    "book/product reviews": "article",
}
_WORK_TYPE_PREFIXES = (
    ("reports", "report"),
    ("dissertations", "thesis"),
    ("guides", "report"),
    ("numerical/quantitative data", "dataset"),
)
# Filters no source or merged work can express yet; they are reported, not silently dropped.
UNSUPPORTED_FILTERS = ("provider", "repository")
# The warning prefix for a source that dropped site-set domains (LLD-sources-v3 5.8); the
# ``search`` tool sets the envelope's ``truncated`` from it.
SITE_SET_TRUNCATED = "site_set_truncated"

RecordSearch = Callable[[SearchRequest, FederatedResult, int], Awaitable[None]]
SearchPut = Callable[[SearchRow], Awaitable[None]]


async def record_nothing(req: SearchRequest, result: FederatedResult, latency_ms: int) -> None:
    """The default search-recording port: it keeps no search records."""


def _compact(value: JsonValue) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def search_row(
    req: SearchRequest, result: FederatedResult, latency_ms: int, *, ts: datetime, search_id: str
) -> SearchRow:
    """The ``searches`` row of one search (LLD-search-v4 3, 5.11): the query hash and length,
    the ordered source ids, the statuses, the total latency and the filters set. It holds
    no query text.

    ``filters_json`` lists only the filters that differ from their defaults, plus
    ``site_set`` when one restricted the search, so a search with no filters records ``{}``,
    the column default.
    """
    filters = req.filters.model_dump(mode="json", exclude_defaults=True)
    if req.site_set is not None:
        filters["site_set"] = req.site_set
    return SearchRow(
        search_id=search_id,
        ts=ts,
        query_hash=query_hash(req.query),
        query_len=len(unicodedata.normalize("NFC", req.query)),
        sources_json=_compact([status.source for status in result.statuses]),
        statuses_json=_compact([status.model_dump(mode="json") for status in result.statuses]),
        latency_ms=latency_ms,
        filters_json=_compact(filters),
    )


def store_recorder(put: SearchPut, clock: Clock) -> RecordSearch:
    """The recording port that writes one ``searches`` row per search through ``put``.

    The query goes to the log as ``query``, which the logging filter replaces with
    ``query_hash`` and ``query_len`` unless ``logging.debug`` is on (PLAT-FR-42), so the
    text is kept only in debug.
    """

    # @spec SRCH-34
    async def record(req: SearchRequest, result: FederatedResult, latency_ms: int) -> None:
        row = search_row(req, result, latency_ms, ts=clock.now(), search_id=str(ULID()))
        _log.info(
            "search.recorded",
            extra={
                "operation": "search",
                "search_id": row.search_id,
                "query": req.query,
                "latency_ms": latency_ms,
            },
        )
        await put(row)

    return record


def rank(pages: Sequence[tuple[str, SearchPage]], *, fuzzy: bool = True) -> list[Work]:
    """Merged works by reciprocal rank fusion, plus a boost for each additional source.

    A work's rank in a source is the best position of its records on that source's page.
    Equal scores keep the order of first appearance.
    """
    records = []
    positions: dict[int, tuple[str, int]] = {}
    for source, page in pages:
        for position, record in enumerate(page.records, start=1):
            positions[id(record)] = (source, position)
            records.append(record)
    scored: list[tuple[float, int, Work]] = []
    for index, members in enumerate(group(records, fuzzy=fuzzy)):
        best: dict[str, int] = {}
        for record in members.records:
            source, position = positions[id(record)]
            best[source] = min(best.get(source, position), position)
        score = sum(1 / (RRF_K + p) for p in best.values())
        score += MULTI_SOURCE_BOOST * (len(best) - 1)
        scored.append((-score, index, merge(members)))
    return [work for _, _, work in sorted(scored, key=lambda item: item[:2])]


def canonical_work_type(raw: str) -> str:
    """A record's upstream type in the ``search`` tool's ``work_type`` vocabulary."""
    key = raw.strip().lower()
    if key in _WORK_TYPES:
        return _WORK_TYPES[key]
    for prefix, kind in _WORK_TYPE_PREFIXES:
        if key.startswith(prefix):
            return kind
    return key


def matches(work: Work, filters: SearchFilters) -> bool:
    """Whether a merged work satisfies the year, work type and open access filters.

    A work with no year fails a year filter, and one with no open access location fails
    ``oa_only``: the filter only holds for what the sources actually reported.
    """
    if filters.year_from is not None and (work.year is None or work.year < filters.year_from):
        return False
    if filters.year_to is not None and (work.year is None or work.year > filters.year_to):
        return False
    if filters.work_type is not None and canonical_work_type(work.work_type) != (
        canonical_work_type(filters.work_type)
    ):
        return False
    return not (filters.oa_only and not work.oa_locations)


def filter_warnings(filters: SearchFilters) -> list[str]:
    """One ``filter_not_applied:<name>`` warning for each set filter nothing can honor."""
    return [
        f"filter_not_applied:{name}"
        for name in UNSUPPORTED_FILTERS
        if getattr(filters, name) is not None
    ]


def _binding(
    req: SearchRequest, explicit: list[str] | None, groups: Sequence[str], per_source_limit: int
) -> str:
    """A digest of what a combined cursor belongs to: the query, filters, selection and
    ``per_source_limit``.

    [assumption] ``per_source_limit`` is bound because an adapter may page by page number
    and read its cursor with the current page size, so a changed per-source page size
    would skip or repeat records. ``req.limit`` only trims the merged page and is not bound.
    """
    scope = {
        "query": req.query,
        "filters": req.filters.model_dump(mode="json"),
        "sources": explicit,
        "groups": list(groups),
        "site_set": req.site_set,
        "per_source_limit": per_source_limit,
    }
    body = json.dumps(scope, separators=(",", ":"), sort_keys=True).encode()
    return hashlib.sha256(body).hexdigest()[:32]


def _triage(
    selected: Sequence[Selected],
    in_chain: set[str],
    slots: dict[str, str | None] | None,
    answered_before: str | None,
) -> tuple[dict[str, SourceStatus], list[Selected]]:
    """The statuses of sources that will not be called, and the non-chain sources to run.

    A source out of the cursor is exhausted (``empty``), unless it is a chain source and
    another one answered the chain on an earlier page (``not_needed``).
    """
    statuses: dict[str, SourceStatus] = {}
    runnable: list[Selected] = []
    for item in selected:
        if item.skip is not None:
            statuses[item.source] = item.skip
        elif slots is not None and item.source not in slots:
            passed_over = item.source in in_chain and answered_before not in (None, item.source)
            statuses[item.source] = SourceStatus(
                source=item.source, state="not_needed" if passed_over else "empty"
            )
        elif item.source not in in_chain:
            runnable.append(item)
    return statuses, runnable


async def _run_chain(
    links: Sequence[Selected],
    call: Callable[[SourceAdapter], Awaitable[SearchPage]],
    deadline: float,
    answers: dict[str, Answer[SearchPage]],
    failures: dict[str, SourceStatus],
) -> list[str]:
    """Run the ``web`` fallback chain one source at a time until one returns a record.

    Fills ``answers``, and ``failures`` with the status of every link that has no answer:
    its error, ``timeout`` when the deadline passed before it was reached (it is never
    called), or ``not_needed`` after the answering link. Returns the answering source, if
    any, as a one-item list (LLD-sources-v3 5.9).
    """
    for index, item in enumerate(links):
        remaining = deadline - anyio.current_time()
        if remaining <= 0:
            for late in links[index:]:
                failures[late.source] = SourceStatus(
                    source=late.source,
                    state="timeout",
                    latency_ms=0,
                    error_code=ErrorCode.UPSTREAM_TIMEOUT,
                )
            return []
        found, failed = await run_sources([item], call, remaining)
        failures.update(failed)
        answer = found.get(item.source)
        if answer is not None:
            answers[item.source] = answer
            if answer.value.records:
                for later in links[index + 1 :]:
                    failures[later.source] = SourceStatus(source=later.source, state="not_needed")
                return [item.source]
    return []


def _warnings(
    req: SearchRequest,
    pages: Sequence[tuple[str, SearchPage]],
    kept: Sequence[Work],
    selected: Sequence[Selected],
) -> list[str]:
    warnings = filter_warnings(req.filters)
    # A source whose whole page failed the filters is named, so an agent can tell
    # "nothing matched" from "this source cannot express the filter" (for example
    # Crossref reports no open access locations, so ``oa_only`` removes all of it).
    surviving = {source for work in kept for source in work.found_in}
    warnings += [
        f"filter_excluded_all:{source}"
        for source, answer in pages
        if answer.records and source not in surviving
    ]
    warnings += [f"{SITE_SET_TRUNCATED}:{source}" for source, answer in pages if answer.truncated]
    if req.site_set is not None and not any(item.adapter.spec.group == "web" for item in selected):
        # [assumption] Only web sources restrict by site; say so rather than ignore it.
        warnings.append("filter_not_applied:site_set")
    return warnings


class FederationService:
    def __init__(
        self,
        registry: SourceRegistry,
        settings: Settings,
        cursor_key: bytes,
        *,
        record_search: RecordSearch = record_nothing,
    ) -> None:
        self._registry = registry
        self._settings = settings
        self._cursor_key = cursor_key
        self._record_search = record_search

    def _slots(
        self, cursor: str | None, binding: str
    ) -> tuple[dict[str, str | None] | None, str | None]:
        """Each pending source's own cursor (``None`` on the first page), and the ``web``
        source that answered the fallback chain on an earlier page, if any.

        A source absent from the cursor is exhausted. One present with ``None`` failed or
        was skipped before it returned a page, so it starts again from its first page.
        """
        if cursor is None:
            return None, None
        payload = decode_cursor(cursor, self._cursor_key)
        slots = payload.get("s")
        answered = payload.get("w")
        if (
            payload.get("q") != binding
            or not isinstance(slots, dict)
            or not (answered is None or isinstance(answered, str))
        ):
            raise ToolError(ErrorCode.INVALID_ARGUMENT, "Invalid cursor")
        own: dict[str, str | None] = {}
        for source, value in slots.items():
            if value is not None and not isinstance(value, str):
                raise ToolError(ErrorCode.INVALID_ARGUMENT, "Invalid cursor")
            own[source] = value
        return own, answered

    def _chain(self, selected: Sequence[Selected]) -> list[Selected]:
        """The selected ``web`` sources in fallback-chain order; empty under strategy ``all``.

        ``web.order`` comes first. [assumption] A selected web source that ``web.order``
        does not list joins the end of the chain in id order rather than fanning out, so a
        page still costs one paid query (SRC-30) and a web source named on its own still
        runs.
        """
        if self._settings.web.strategy != "fallback":
            return []
        order = {
            item.source: index for index, item in enumerate(self._registry.web_chain("fallback"))
        }
        web = [item for item in selected if item.adapter.spec.group == "web"]
        return sorted(web, key=lambda item: (order.get(item.source, len(order)), item.source))

    # @spec SRCH-1, SRCH-2, SRCH-3, SRCH-6, SRCH-7, SRCH-8, SRCH-37, SRC-30
    async def search(
        self,
        req: SearchRequest,
        sources: Literal["auto"] | Sequence[str] = "auto",
        groups: Sequence[str] = (),
        *,
        per_source_limit: int = 10,
    ) -> FederatedResult:
        """One page of merged, ranked works with exactly one status per selected source.

        ``req.site_set`` is resolved to its domains before any source is called, so an
        unknown set is ``invalid_argument`` with no call (SRC-FR-22). Under
        ``web.strategy = "fallback"`` the selected ``web`` sources run one at a time in
        ``web.order`` while every other source fans out in parallel, all inside the one
        deadline; the first web source with a record ends the chain and the rest report
        ``not_needed``, so a page costs one paid query (LLD-sources-v3 5.9).
        """
        started = anyio.current_time()
        federation = self._settings.federation
        if req.site_set is not None:
            domains = resolve_site_set(req.site_set, self._settings.site_sets)
            req = req.model_copy(update={"site_domains": domains})
        explicit = None if sources == "auto" else list(sources)
        binding = _binding(req, explicit, groups, per_source_limit)
        slots, answered_before = self._slots(req.cursor, binding)
        selected = self._registry.select(groups or None, Capability.SEARCH, req.filters, explicit)
        chain = self._chain(selected)
        in_chain = {item.source for item in chain}
        statuses, runnable = _triage(selected, in_chain, slots, answered_before)
        links = [item for item in chain if item.source not in statuses]

        async def search(adapter: SourceAdapter) -> SearchPage:
            limit = min(per_source_limit, adapter.spec.max_page_size)
            cursor = None if slots is None else slots[adapter.spec.id]
            return await adapter.search(req.model_copy(update={"limit": limit, "cursor": cursor}))

        deadline = anyio.current_time() + federation.deadline_s
        answers: dict[str, Answer[SearchPage]] = {}
        failures: dict[str, SourceStatus] = {}
        answered: list[str] = []

        async def fan_out() -> None:
            found, failed = await run_sources(runnable, search, federation.deadline_s)
            answers.update(found)
            failures.update(failed)

        async def run_chain() -> None:
            answered.extend(await _run_chain(links, search, deadline, answers, failures))

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(fan_out)
            tasks.start_soon(run_chain)
        statuses.update(failures)
        winner = answered[0] if answered else None
        pages: list[tuple[str, SearchPage]] = []
        next_slots: dict[str, JsonValue] = {}
        for item in selected:
            # Once a chain source answers, the next pages go to it alone (one paid query).
            pending = winner is None or item.source not in in_chain or item.source == winner
            answer = answers.get(item.source)
            if answer is None:
                # Failed or skipped: still pending, from the cursor it had. Exhausted stays out.
                if pending and (slots is None or item.source in slots):
                    next_slots[item.source] = None if slots is None else slots[item.source]
                continue
            count = len(answer.value.records)
            statuses[item.source] = SourceStatus(
                source=item.source,
                state="ok" if count else "empty",
                count=count,
                latency_ms=answer.latency_ms,
            )
            pages.append((item.source, answer.value))
            if pending and answer.value.next_cursor is not None:
                next_slots[item.source] = answer.value.next_cursor
        # Adapters push what they can upstream; every filter is enforced here on the merged
        # works, so a source that ignores a filter cannot leak non-matching results.
        ranked = rank(pages, fuzzy=federation.fuzzy_merge)
        kept = [work for work in ranked if matches(work, req.filters)]
        # [assumption] Only a source with more pages keeps the listing open, so a source
        # that keeps failing cannot hold a cursor open by itself.
        more = any(isinstance(value, str) for value in next_slots.values())
        result = FederatedResult(
            works=kept[: req.limit],
            statuses=[statuses[item.source] for item in selected],
            warnings=_warnings(req, pages, kept, selected),
            next_cursor=self._encode(binding, next_slots, winner or answered_before)
            if more
            else None,
        )
        if federation.record_searches:
            await self._record(req, result, int((anyio.current_time() - started) * 1000))
        return result

    def _encode(self, binding: str, slots: dict[str, JsonValue], answered: str | None) -> str:
        payload: dict[str, JsonValue] = {"q": binding, "s": slots}
        if answered is not None:
            payload["w"] = answered
        return encode_cursor(payload, self._cursor_key)

    async def _record(self, req: SearchRequest, result: FederatedResult, latency_ms: int) -> None:
        try:
            await self._record_search(req, result, latency_ms)
        except Exception as exc:  # noqa: BLE001 - a recording failure never fails the search
            _log.warning("search record failed", extra={"error": type(exc).__name__})
