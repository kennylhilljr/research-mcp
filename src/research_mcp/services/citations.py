"""The ``citations`` service: citing and cited works merged across sources (LLD-search-v4 5.7).

OpenCitations, OpenAlex and Semantic Scholar are asked concurrently, under the deadline and
timeouts of the federation service (5.4). Their links are deduplicated by normalized DOI, or
by another shared identifier when a link has no DOI; missing titles are filled by a lookup
bounded to the page size; and the listing pages with one combined cursor that has a slot per
source and direction.
"""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

import anyio
from pydantic import BaseModel, ConfigDict

from research_mcp.core.budget import decode_cursor, encode_cursor
from research_mcp.core.envelope import SourceStatus, Untrusted
from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.core.ids import Identifier, IdentifierError, normalize_doi, parse_any
from research_mcp.core.models import CitationPage, JsonValue, WorkRecord
from research_mcp.services.works import SOURCE_PRIORITY, Answer, run_sources
from research_mcp.settings import Settings
from research_mcp.sources.base import GROUPS, Capability, SourceAdapter
from research_mcp.sources.registry import Selected, SourceRegistry

Direction = Literal["citing", "cited"]
DIRECTIONS: tuple[Direction, ...] = ("citing", "cited")
# The source whose ``get`` fills titles first (LLD-search-v4 5.7 step 4).
TITLE_SOURCE = "openalex"


class CitationLink(BaseModel):
    """One citing or cited work (LLD-search-v4 2.4); the title is fetched text (4)."""

    model_config = ConfigDict(defer_build=True)

    direction: Direction
    doi: str | None
    ids: list[Identifier]
    title: Untrusted | None
    year: int | None
    found_in: list[str]


class CitationsResult(BaseModel):
    """One page of links with exactly one status per selected source.

    [assumption] The LLD names only ``CitationLink``; this carries the page the way
    ``FederatedResult`` carries a search page.
    """

    model_config = ConfigDict(defer_build=True)

    links: list[CitationLink]
    statuses: list[SourceStatus]
    warnings: list[str] = []
    next_cursor: str | None = None


@dataclass
class _Link:
    """A link while it is merged: its identifier keys, records and sources."""

    direction: Direction
    keys: dict[tuple[str, str], Identifier] = field(default_factory=dict)
    records: list[WorkRecord] = field(default_factory=list)
    found_in: list[str] = field(default_factory=list)

    def absorb(self, other: "_Link") -> None:
        for key, ident in other.keys.items():
            self.keys.setdefault(key, ident)
        self.records.extend(other.records)
        self.found_in.extend(s for s in other.found_in if s not in self.found_in)

    def title_record(self) -> WorkRecord | None:
        return next((r for r in _by_priority(self.records) if r.title), None)


def _by_priority(records: Sequence[WorkRecord]) -> list[WorkRecord]:
    rank = {source: index for index, source in enumerate(SOURCE_PRIORITY)}
    return sorted(records, key=lambda r: rank.get(r.provenance.source, len(rank)))


def _normalized(ident: Identifier) -> Identifier:
    """``ident`` with a DOI normalized, so the same DOI from two sources is one key."""
    if ident.scheme != "doi":
        return ident
    try:
        return Identifier("doi", normalize_doi(ident.value))
    except IdentifierError:
        return ident


def _link(direction: Direction, source: str, ids: Sequence[Identifier]) -> _Link:
    link = _Link(direction, found_in=[source])
    for ident in map(_normalized, ids):
        link.keys.setdefault((ident.scheme, ident.value), ident)
    return link


def _union(links: Sequence[_Link]) -> list[_Link]:
    """Links of one direction that share any identifier, merged, in order of first appearance."""
    parent = list(range(len(links)))

    def find(item: int) -> int:
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    owner: dict[tuple[str, str, str], int] = {}
    for index, link in enumerate(links):
        for scheme, value in link.keys:
            key = (link.direction, scheme, value)
            if key in owner:
                a, b = find(owner[key]), find(index)
                parent[max(a, b)] = min(a, b)
            else:
                owner[key] = index
    merged: dict[int, _Link] = {}
    for index, link in enumerate(links):
        root = find(index)
        if root in merged:
            merged[root].absorb(link)
        else:
            merged[root] = _Link(link.direction)
            merged[root].absorb(link)
    return list(merged.values())


def _page_links(direction: Direction, source: str, page: CitationPage) -> list[_Link]:
    links = [_link(direction, source, [ident]) for ident in page.ids]
    for record in page.records:
        link = _link(direction, source, record.ids)
        link.records.append(record)
        links.append(link)
    return links


def _finished(link: _Link) -> CitationLink:
    ids = sorted(link.keys.values(), key=lambda i: i.scheme != "doi")
    titled = link.title_record()
    return CitationLink(
        direction=link.direction,
        doi=next((i.value for i in ids if i.scheme == "doi"), None),
        ids=ids,
        title=Untrusted(source=titled.provenance.source, content=titled.title)
        if titled is not None
        else None,
        year=next((r.year for r in _by_priority(link.records) if r.year is not None), None),
        found_in=link.found_in,
    )


def _shares(limit: int, count: int) -> list[int]:
    """``limit`` split over ``count`` slots as evenly as possible, earlier slots first."""
    base, extra = divmod(limit, count)
    return [base + (1 if index < extra else 0) for index in range(count)]


def _query(adapter: SourceAdapter, ident: Identifier, doi: str | None) -> Identifier | None:
    """A DOI when there is one and the source takes it (OpenCitations needs one), else
    ``ident`` when the source understands its scheme, else ``None``."""
    schemes = adapter.spec.id_schemes
    if doi is not None and "doi" in schemes:
        return Identifier("doi", doi)
    return ident if ident.scheme in schemes else None


@dataclass(frozen=True)
class _Plan:
    sizes: dict[tuple[str, Direction], int]  # (source, direction) -> links to ask for
    deferred: bool  # pending slots left for the next page

    @property
    def sources(self) -> set[str]:
        return {source for source, _ in self.sizes}


def _slot(source: str, direction: Direction) -> str:
    return f"{source}|{direction}"


def _binding(ident: Identifier, direction: str) -> str:
    """A digest of what a combined cursor belongs to: the work and the direction."""
    scope = {"id": [ident.scheme, ident.value], "direction": direction}
    body = json.dumps(scope, separators=(",", ":"), sort_keys=True).encode()
    return hashlib.sha256(body).hexdigest()[:32]


class CitationsService:
    def __init__(self, registry: SourceRegistry, settings: Settings, cursor_key: bytes) -> None:
        self._registry = registry
        self._settings = settings
        self._cursor_key = cursor_key

    def _state(
        self, cursor: str | None, binding: str
    ) -> tuple[dict[str, str | None] | None, str | None]:
        """Each pending slot's own cursor (``None`` on the first page) and the resolved DOI.

        A slot absent from the cursor is exhausted. One present with ``None`` failed or was
        skipped before it returned a page, so it starts again from its first page.
        """
        if cursor is None:
            return None, None
        payload = decode_cursor(cursor, self._cursor_key)
        slots, doi = payload.get("s"), payload.get("d")
        if (
            payload.get("q") != binding
            or not isinstance(slots, dict)
            or not (doi is None or isinstance(doi, str))
        ):
            raise ToolError(ErrorCode.INVALID_ARGUMENT, "Invalid cursor")
        own: dict[str, str | None] = {}
        for slot, value in slots.items():
            if value is not None and not isinstance(value, str):
                raise ToolError(ErrorCode.INVALID_ARGUMENT, "Invalid cursor")
            own[slot] = value
        return own, doi

    def _deadline_left(self, started: float) -> float:
        return self._settings.federation.deadline_s - (anyio.current_time() - started)

    async def _lookup(
        self, adapter: SourceAdapter, ident: Identifier, started: float
    ) -> WorkRecord | None:
        """One ``get`` under the source's timeout and what is left of the deadline; ``None``
        on any failure, because a missing title costs only a warning."""
        left = min(adapter.spec.timeout_s, self._deadline_left(started))
        if left <= 0:
            return None
        try:
            with anyio.fail_after(left):
                return await adapter.get(ident)
        except Exception:  # noqa: BLE001 - a failed lookup leaves the title missing
            return None

    async def _resolve_doi(
        self, ident: Identifier, lookups: Sequence[SourceAdapter], started: float
    ) -> str | None:
        """The DOI of the work behind a non-DOI ``ident``: each source that can look it up
        is asked in turn until one gives a DOI; ``None`` when none does."""
        for adapter in lookups:
            if ident.scheme not in adapter.spec.id_schemes:
                continue
            record = await self._lookup(adapter, ident, started)
            found = [_normalized(i) for i in record.ids if i.scheme == "doi"] if record else []
            if found:
                return found[0].value
        return None

    async def _fill_titles(
        self,
        links: list[_Link],
        lookups: Sequence[SourceAdapter],
        limit: int,
        started: float,
    ) -> None:
        """Look up the links that have no title: at most ``limit`` calls for the page.

        OpenAlex is asked first; a link it cannot address (a Semantic Scholar paper id, for
        example) goes to another selected source whose ``get`` understands one of its ids.
        """
        todo: list[tuple[_Link, SourceAdapter, Identifier]] = []
        for link in links:
            if link.title_record() is not None:
                continue
            target = self._lookup_target(link, lookups)
            if target is not None:
                todo.append((link, *target))
            if len(todo) == limit:
                break
        if not todo:
            return

        async def one(link: _Link, adapter: SourceAdapter, ident: Identifier) -> None:
            record = await self._lookup(adapter, ident, started)
            if record is not None:
                link.records.append(record)
                for found in map(_normalized, record.ids):
                    link.keys.setdefault((found.scheme, found.value), found)

        async with anyio.create_task_group() as tasks:
            for item in todo:
                tasks.start_soon(one, *item)

    @staticmethod
    def _lookup_target(
        link: _Link, lookups: Sequence[SourceAdapter]
    ) -> tuple[SourceAdapter, Identifier] | None:
        idents = sorted(link.keys.values(), key=lambda i: i.scheme != "doi")
        for adapter in lookups:
            for ident in idents:
                if ident.scheme in adapter.spec.id_schemes:
                    return adapter, ident
        return None

    def _plan(
        self,
        selected: Sequence[Selected],
        queries: dict[str, Identifier | None],
        directions: Sequence[Direction],
        slots: dict[str, str | None] | None,
        limit: int,
    ) -> _Plan:
        """The slots to read this page and the size of each.

        With more pending slots than ``limit``, the first ``limit`` run now and the rest stay
        pending, so a page never holds more than ``limit`` links and no slot is skipped.
        """
        pending = [
            (item.source, way)
            for item in selected
            if item.skip is None and queries[item.source] is not None
            for way in directions
            if slots is None or _slot(item.source, way) in slots
        ]
        now = pending[:limit]
        sizes = dict(zip(now, _shares(limit, len(now)) if now else [], strict=True))
        return _Plan(sizes=sizes, deferred=len(pending) > len(now))

    def _collect(
        self,
        selected: Sequence[Selected],
        queries: dict[str, Identifier | None],
        directions: Sequence[Direction],
        slots: dict[str, str | None] | None,
        answers: dict[str, Answer[dict[Direction, CitationPage]]],
    ) -> tuple[list[_Link], dict[str, JsonValue], dict[str, SourceStatus]]:
        """The raw links, the next cursor slots and the status of each source that answered."""
        raw: list[_Link] = []
        next_slots: dict[str, JsonValue] = {}
        statuses: dict[str, SourceStatus] = {}
        for item in selected:
            if queries[item.source] is None:
                continue
            answer = answers.get(item.source)
            pages = answer.value if answer is not None else {}
            own: list[_Link] = []
            for way in directions:
                key = _slot(item.source, way)
                if slots is not None and key not in slots:
                    continue  # exhausted on an earlier page
                page = pages.get(way)
                if page is None:
                    # Skipped, failed or deferred: still pending, from the cursor it had.
                    next_slots[key] = None if slots is None else slots[key]
                    continue
                own.extend(_page_links(way, item.source, page))
                if page.next_cursor is not None:
                    next_slots[key] = page.next_cursor
            raw.extend(own)
            if answer is not None:
                # Distinct links: a source may list a work both as an id and as a record.
                count = len(_union(own))
                statuses[item.source] = SourceStatus(
                    source=item.source,
                    state="ok" if count else "empty",
                    count=count,
                    latency_ms=answer.latency_ms,
                )
        return raw, next_slots, statuses

    # @spec SRCH-30
    async def citations(
        self,
        id: str,
        direction: Literal["citing", "cited", "both"] = "both",
        limit: int = 25,
        cursor: str | None = None,
    ) -> CitationsResult:
        """One page of the works that cite ``id`` and that ``id`` cites, merged across sources.

        Raises ``IdentifierError`` for an id that does not parse, before any call. Every
        selected source gets exactly one status. Links are deduplicated by DOI (else by
        another shared identifier) within a direction, each lists the sources that returned
        it, and a title no source supplied is looked up; one still missing is counted in a
        ``titles_missing:<n>`` warning.
        """
        started = anyio.current_time()
        ident = _normalized(parse_any(id))
        directions = DIRECTIONS if direction == "both" else (direction,)
        binding = _binding(ident, direction)
        slots, doi = self._state(cursor, binding)
        if ident.scheme == "doi":
            doi = ident.value
        # [assumption] Every registered source that declares ``Capability.CITATIONS`` is
        # selected (5.7 step 2 selects by capability); today that is OpenCitations, OpenAlex,
        # Semantic Scholar and ADS, which the LLD's list of three does not name.
        selected = self._registry.select(sorted(GROUPS), Capability.CITATIONS)
        statuses = {item.source: item.skip for item in selected if item.skip is not None}
        runnable = [item for item in selected if item.skip is None]
        # Title and DOI lookups: OpenAlex first, then the other selected sources with ``get``.
        lookups = sorted(
            (item.adapter for item in runnable if Capability.GET in item.adapter.spec.capabilities),
            key=lambda a: a.spec.id != TITLE_SOURCE,
        )
        if (
            doi is None
            and slots is None
            and any(ident.scheme not in item.adapter.spec.id_schemes for item in runnable)
        ):
            doi = await self._resolve_doi(ident, lookups, started)
        queries = {item.source: _query(item.adapter, ident, doi) for item in selected}
        warnings = [f"id_not_supported:{i.source}" for i in runnable if queries[i.source] is None]
        plan = self._plan(selected, queries, directions, slots, limit)
        calling = [item for item in runnable if item.source in plan.sources]

        async def fetch(adapter: SourceAdapter) -> dict[Direction, CitationPage]:
            source = adapter.spec.id
            target = queries[source] or ident
            pages: dict[Direction, CitationPage] = {}
            errors: list[Exception] = []

            async def one(way: Direction) -> None:
                own = None if slots is None else slots[_slot(source, way)]
                size = min(plan.sizes[(source, way)], adapter.spec.max_page_size)
                try:
                    pages[way] = await adapter.citations(target, way, own, size)
                except Exception as exc:  # noqa: BLE001 - re-raised below, unwrapped
                    errors.append(exc)

            async with anyio.create_task_group() as tasks:
                for way in directions:
                    if (source, way) in plan.sizes:
                        tasks.start_soon(one, way)
            if errors:
                # The bare error, not an ExceptionGroup, so the status keeps its class.
                raise errors[0]
            return pages

        # One deadline for the whole call: a DOI resolution already spent part of it.
        left = max(self._deadline_left(started), 0.0)
        answers, failures = await run_sources(calling, fetch, left)
        raw, next_slots, answered = self._collect(selected, queries, directions, slots, answers)
        statuses.update(failures)
        statuses.update(answered)
        for item in runnable:
            # No id it understands, exhausted on an earlier page, or deferred by the limit.
            statuses.setdefault(item.source, SourceStatus(source=item.source, state="empty"))
        links = _union(raw)
        await self._fill_titles(links, lookups, limit, started)
        # A lookup can reveal a DOI that joins two links (an OpenAlex id and a DOI).
        # [assumption] Deduplication is per page, as the merge in search is: the cursor is
        # capped at a few hundred characters and cannot carry every DOI already listed.
        merged = sorted(_union(links), key=lambda link: DIRECTIONS.index(link.direction))
        finished = [_finished(link) for link in merged[:limit]]
        missing = sum(1 for link in finished if link.title is None)
        if missing:
            warnings.append(f"titles_missing:{missing}")
        # [assumption] As in search, only a slot with more pages keeps the listing open; a
        # slot the limit deferred is still to be read, whatever its cursor.
        more = plan.deferred or any(isinstance(v, str) for v in next_slots.values())
        payload: dict[str, JsonValue] = {"q": binding, "s": next_slots, "d": doi}
        return CitationsResult(
            links=finished,
            statuses=[statuses[item.source] for item in selected],
            warnings=warnings,
            next_cursor=encode_cursor(payload, self._cursor_key) if more else None,
        )
