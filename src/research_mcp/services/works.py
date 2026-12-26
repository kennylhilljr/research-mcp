"""Grouping and merging of source records, ``get_work`` and ``to_csl`` (LLD-search-v3 5.3),
and the ``authors`` merge (LLD-search-v3 5.8).

``group`` and ``merge`` are pure. ``run_sources`` is the fan-out that ``get_work`` and the
federation service share: one task per source under its own timeout and the overall
deadline, so a slow or failing source only ever costs its own status (SRCH-FR-3).
"""

import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

import anyio
from pydantic import BaseModel

from research_mcp.core.envelope import SourceStatus, Untrusted
from research_mcp.core.errors import ErrorCode, HttpError, ToolError
from research_mcp.core.ids import Identifier, parse_any, title_key
from research_mcp.core.models import (
    Author,
    AuthorRecord,
    Conflict,
    JsonValue,
    OaLocation,
    Work,
    WorkRecord,
)
from research_mcp.platform.stores import CacheStore
from research_mcp.settings import Settings
from research_mcp.sources.base import GROUPS, Capability, SourceAdapter
from research_mcp.sources.orcid import bare_orcid
from research_mcp.sources.registry import Selected, SourceRegistry

SOURCE_PRIORITY = ("crossref", "openalex", "datacite", "semantic_scholar")
_HTTP_STATES: dict[ErrorCode, str] = {
    ErrorCode.RATE_LIMITED: "rate_limited",
    ErrorCode.BUDGET_EXHAUSTED: "budget_exhausted",
    ErrorCode.UPSTREAM_TIMEOUT: "timeout",
    ErrorCode.UNCONFIGURED: "unconfigured",
    ErrorCode.DISABLED: "disabled",
}
# The cache state each document state shows as, strongest first (LLD-search-v5 3): a work with
# several documents shows the first of these that any of them has.
_CACHE_STATES: tuple[tuple[str, frozenset[str]], ...] = (
    ("pinned", frozenset({"pinned"})),
    ("cached", frozenset({"cached", "expiring", "kept"})),
    ("archived", frozenset({"archived"})),
    ("discarded", frozenset({"discarded"})),
)
_log = logging.getLogger(__name__)


class _Document(Protocol):
    @property
    def state(self) -> str: ...


# The shape of ``LifecycleService.summaries``, which cannot be imported here: the cache
# services import this module.
Summaries = Callable[[list[str]], Awaitable[Mapping[str, Sequence[_Document]]]]


def _cache_state(documents: Iterable[_Document]) -> str:
    states = {document.state for document in documents}
    return next((shown for shown, held in _CACHE_STATES if states & held), "none")


@dataclass
class Group:
    records: list[WorkRecord]
    fuzzy: bool = False


class _UnionFind:
    def __init__(self, size: int) -> None:
        self.parent = list(range(size))

    def find(self, item: int) -> int:
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def union(self, a: int, b: int) -> None:
        a, b = self.find(a), self.find(b)
        # The lower index stays the root, so groups keep the order of first appearance.
        self.parent[max(a, b)] = min(a, b)

    def clusters(self) -> list[list[int]]:
        roots: dict[int, list[int]] = {}
        for item in range(len(self.parent)):
            roots.setdefault(self.find(item), []).append(item)
        return list(roots.values())


def _join[K](keys: Sequence[Iterable[K]]) -> list[list[int]]:
    """Clusters of the item indexes that share at least one key, transitively."""
    sets = _UnionFind(len(keys))
    owner: dict[K, int] = {}
    for index, item_keys in enumerate(keys):
        for key in item_keys:
            if key in owner:
                sets.union(owner[key], index)
            else:
                owner[key] = index
    return sets.clusters()


def _fuzzy_key(record: WorkRecord) -> tuple[str, int, str] | None:
    """Title key, year and first author's family name; ``None`` when any is missing."""
    if record.year is None or not record.authors:
        return None
    first = record.authors[0]
    # [assumption] An author without a family name falls back to the last word of the name.
    family = (first.family or "".join(first.name.split()[-1:])).casefold()
    key = title_key(record.title)
    return (key, record.year, family) if key and family else None


# @spec SRCH-4, SRCH-5
def group(records: Sequence[WorkRecord], *, fuzzy: bool = True) -> list[Group]:
    """Union-find over every identifier, then the fuzzy merge when ``fuzzy`` is on."""
    by_id = _join([[(i.scheme, i.value) for i in record.ids] for record in records])
    if not fuzzy:
        return [Group([records[i] for i in members]) for members in by_id]
    keys = [{k for i in members if (k := _fuzzy_key(records[i])) is not None} for members in by_id]
    groups = []
    for joined in _join(keys):
        members = sorted(i for cluster in joined for i in by_id[cluster])
        groups.append(Group([records[i] for i in members], fuzzy=len(joined) > 1))
    return groups


def _by_priority(records: Sequence[WorkRecord]) -> list[WorkRecord]:
    rank = {source: index for index, source in enumerate(SOURCE_PRIORITY)}
    return sorted(records, key=lambda r: rank.get(r.provenance.source, len(rank)))


def _conflict(
    field: str,
    records: Sequence[WorkRecord],
    value: Callable[[WorkRecord], JsonValue],
    same: Callable[[JsonValue], object] = lambda v: v,
) -> Conflict | None:
    values: dict[str, JsonValue] = {}
    seen: set[object] = set()
    for record in records:
        found = value(record)
        if found is not None and record.provenance.source not in values:
            values[record.provenance.source] = found
            seen.add(same(found))
    return Conflict(field=field, values=values) if len(seen) > 1 else None


def _fetched(record: WorkRecord, text: str) -> Untrusted:
    """Text a source returned, marked untrusted with that source (PLAT-FR-25)."""
    return Untrusted(source=record.provenance.source, content=text)


def _untrusted_values(conflict: Conflict | None) -> Conflict | None:
    """The same conflict with every value wrapped as untrusted text from its source."""
    if conflict is None:
        return None
    values: dict[str, JsonValue] = {
        source: Untrusted(source=source, content=str(value)).model_dump()
        for source, value in conflict.values.items()
    }
    return Conflict(field=conflict.field, values=values)


def _unique_ids(records: Sequence[WorkRecord]) -> list[Identifier]:
    ids: dict[tuple[str, str], Identifier] = {}
    for record in records:
        for ident in record.ids:
            ids.setdefault((ident.scheme, ident.value), ident)
    return list(ids.values())


def _unique_locations(records: Sequence[WorkRecord]) -> list[OaLocation]:
    locations: dict[str, OaLocation] = {}
    for record in records:
        for location in record.oa_locations:
            locations.setdefault(location.url, location)
    return list(locations.values())


# @spec SRCH-9, PLAT-33
def merge(group: Group) -> Work:
    """One work: fields by source priority, every id, OA location and source, and conflicts.

    Every fetched title and abstract, from every source, is wrapped in ``Untrusted`` with
    the source that supplied it, and so is each title a conflict reports (PLAT-FR-25;
    LLD-search-v4 4).
    """
    ordered = _by_priority(group.records)
    conflicts = [
        # Titles that differ only in case, punctuation or stop words agree.
        _untrusted_values(
            _conflict("title", ordered, lambda r: r.title or None, lambda v: title_key(str(v)))
        ),
        _conflict("year", ordered, lambda r: r.year),
        _conflict("is_retracted", ordered, lambda r: r.is_retracted),
    ]
    titled = next((r for r in ordered if r.title), ordered[0])
    described = next((r for r in ordered if r.abstract), None)
    return Work(
        ids=_unique_ids(group.records),
        title=_fetched(titled, titled.title),
        authors=next((r.authors for r in ordered if r.authors), []),
        year=next((r.year for r in ordered if r.year is not None), None),
        venue=next((r.venue for r in ordered if r.venue), None),
        work_type=ordered[0].work_type,
        abstract=_fetched(described, described.abstract)
        if described is not None and described.abstract
        else None,
        oa_locations=_unique_locations(ordered),
        found_in=list(dict.fromkeys(r.provenance.source for r in group.records)),
        fuzzy=group.fuzzy,
        conflicts=[c for c in conflicts if c is not None],
    )


# Work types (as adapters and ``merge`` report them) mapped onto CSL item types; any other
# type is a CSL ``article`` [assumption: LLD-search-v3 5.3 names no mapping].
_CSL_TYPES = {
    "article": "article-journal",
    "journal-article": "article-journal",
    "proceedings-article": "paper-conference",
    "preprint": "article",
    "posted-content": "article",
    "book": "book",
    "monograph": "book",
    "edited-book": "book",
    "book-chapter": "chapter",
    "book-part": "chapter",
    "book-section": "chapter",
    "thesis": "thesis",
    "dissertation": "thesis",
    "report": "report",
    "dataset": "dataset",
    "code": "software",
    "software": "software",
    "repository": "software",
    "patent": "patent",
    "standard": "standard",
    "webpage": "webpage",
}
# Identifier schemes that CSL-JSON has a variable for.
_CSL_IDS = {"doi": "DOI", "pmid": "PMID", "pmcid": "PMCID", "isbn": "ISBN"}


def _csl_name(author: Author) -> dict[str, JsonValue]:
    """``family`` and ``given`` when the family name ends the name, else a literal."""
    name = " ".join(author.name.split())
    family = " ".join((author.family or "").split())
    if family and name.casefold().endswith(family.casefold()):
        given = name[: len(name) - len(family)].strip().rstrip(",").strip()
        return {"family": family, "given": given} if given else {"family": family}
    return {"literal": name or family}


def _work_url(work: Work) -> str | None:
    for ident in work.ids:
        if ident.scheme == "url":
            return ident.value
    landing = next((loc.url for loc in work.oa_locations if loc.kind == "landing"), None)
    return landing or next((loc.url for loc in work.oa_locations), None)


def to_csl(work: Work) -> dict[str, JsonValue]:
    """The CSL-JSON item for ``work``: what ``cite`` formats from and the cache stores as
    ``works.csl_json`` (LLD-search-v3 5.3, 5.9).

    Pure and JSON serializable. Fields with no value are left out; the title and abstract
    are the fetched text without its ``Untrusted`` wrapper, because a CSL item is plain data.
    """
    first = work.ids[0] if work.ids else None
    item: dict[str, JsonValue] = {
        "id": work.work_id or (f"{first.scheme}:{first.value}" if first else work.title.content),
        "type": _CSL_TYPES.get(work.work_type.casefold(), "article"),
        "title": work.title.content,
    }
    authors: list[JsonValue] = [_csl_name(a) for a in work.authors if a.name or a.family]
    if authors:
        item["author"] = authors
    if work.year is not None:
        item["issued"] = {"date-parts": [[work.year]]}
    if work.venue:
        item["container-title"] = work.venue
    for ident in work.ids:
        variable = _CSL_IDS.get(ident.scheme)
        if variable is not None and variable not in item:
            item[variable] = ident.value
    url = _work_url(work)
    if url:
        item["URL"] = url
    if work.abstract is not None and work.abstract.content:
        item["abstract"] = work.abstract.content
    return item


AUTHOR_PRIORITY = ("orcid", "openalex", "dblp")
# The identifiers a same-name merge may share (LLD-search-v3 5.8): an OpenAlex author id,
# an ORCID iD or a dblp pid [assumption: the dblp pid scheme is named ``dblp_pid``].
_PERSON_SCHEMES = frozenset({"openalex_author", "orcid", "dblp_pid"})
# dblp tells homonyms apart with a four digit suffix, as in "Wei Wang 0001".
_HOMONYM = re.compile(r"\s+\d{4}$")


def _name_key(name: str) -> tuple[str, str] | None:
    """Casefolded family name and given-name initial; ``None`` without both.

    [assumption] The family name is the last word, or the part before a comma in the
    "Family, Given" form; a dblp homonym number is not part of the name.
    """
    text = _HOMONYM.sub("", " ".join(name.split()))
    if "," in text:
        family, _, given = text.partition(",")
    else:
        given, _, family = text.rpartition(" ")
    family, given = family.strip().casefold(), given.strip().casefold()
    return (family, given[0]) if family and given else None


def _author_record(source: str, found: BaseModel) -> AuthorRecord:
    """An adapter's author as an ``AuthorRecord`` from ``source``, its ORCID iD made bare.

    OpenAlex returns its own author model and an ORCID URL; every source is read through
    the same fields, so the merge never depends on the adapter's class.
    """
    raw_orcid = getattr(found, "orcid", None)
    orcid = bare_orcid(str(raw_orcid)) if raw_orcid else None
    ids = [
        Identifier("orcid", orcid) if i.scheme == "orcid" and orcid else i
        for i in getattr(found, "ids", None) or []
    ]
    if orcid is not None and not any(i.scheme == "orcid" for i in ids):
        ids.append(Identifier("orcid", orcid))
    return AuthorRecord(
        name=str(getattr(found, "name", None) or ""),
        orcid=orcid,
        ids=list(dict.fromkeys(ids)),
        affiliations=[str(a) for a in getattr(found, "affiliations", None) or []],
        works_count=getattr(found, "works_count", None),
        found_in=[source],
    )


def _merge_authors(cluster: Sequence[AuthorRecord], fuzzy: bool) -> AuthorRecord:
    """Fields and ``found_in`` by ``AUTHOR_PRIORITY`` [assumption: ORCID's own record is
    the authority on a person's name]; ids and affiliations are unions."""
    rank = {source: index for index, source in enumerate(AUTHOR_PRIORITY)}
    ordered = sorted(cluster, key=lambda r: rank.get(r.found_in[0], len(rank)))
    ids: dict[tuple[str, str], Identifier] = {}
    for record in ordered:
        for ident in record.ids:
            ids.setdefault((ident.scheme, ident.value), ident)
    return AuthorRecord(
        name=next((r.name for r in ordered if r.name), ""),
        orcid=next((r.orcid for r in ordered if r.orcid), None),
        ids=list(ids.values()),
        affiliations=list(dict.fromkeys(a for r in ordered for a in r.affiliations)),
        works_count=next((r.works_count for r in ordered if r.works_count is not None), None),
        found_in=list(dict.fromkeys(s for r in ordered for s in r.found_in)),
        fuzzy=fuzzy,
    )


# @spec SRCH-31
def merge_authors(records: Sequence[AuthorRecord]) -> list[AuthorRecord]:
    """One record per person, in order of first appearance (LLD-search-v3 5.8).

    Records with the same ORCID iD merge. A record without one merges with another only
    when the casefolded family name and given-name initial match and they share an OpenAlex
    author id, an ORCID iD or a dblp pid (no other identifier counts); such a merge is marked
    ``fuzzy``. Two different ORCID iDs never merge, and a name alone never merges.
    """
    sets = _UnionFind(len(records))
    orcids: dict[int, str | None] = {i: r.orcid for i, r in enumerate(records)}
    fuzzy: dict[int, bool] = dict.fromkeys(range(len(records)), False)

    def union(a: int, b: int, by_name: bool) -> None:
        a, b = sets.find(a), sets.find(b)
        if a == b:
            return
        if orcids[a] and orcids[b] and orcids[a] != orcids[b]:
            return
        sets.union(a, b)
        root = sets.find(a)
        orcids[root] = orcids[a] or orcids[b]
        fuzzy[root] = fuzzy[a] or fuzzy[b] or by_name

    by_orcid: dict[str, int] = {}
    for index, record in enumerate(records):
        if record.orcid is not None:
            union(by_orcid.setdefault(record.orcid, index), index, by_name=False)
    by_key: dict[tuple[tuple[str, str], str, str], int] = {}
    for index, record in enumerate(records):
        name = _name_key(record.name)
        if name is None:
            continue
        for ident in record.ids:
            if ident.scheme not in _PERSON_SCHEMES:
                continue
            key = (name, ident.scheme, ident.value)
            owner = by_key.setdefault(key, index)
            if owner != index:
                # Shared ORCID iDs already merged above; the rest is a name and id match.
                union(owner, index, by_name=records[owner].orcid is None or record.orcid is None)
    return [
        _merge_authors([records[i] for i in members], fuzzy[sets.find(members[0])])
        for members in sets.clusters()
    ]


@dataclass(frozen=True)
class Answer[T]:
    value: T
    latency_ms: int


def _elapsed_ms(started: float) -> int:
    return int((anyio.current_time() - started) * 1000)


def _failure(source: str, exc: Exception, latency_ms: int) -> SourceStatus:
    if isinstance(exc, TimeoutError):
        return SourceStatus(
            source=source,
            state="timeout",
            latency_ms=latency_ms,
            error_code=ErrorCode.UPSTREAM_TIMEOUT,
        )
    if isinstance(exc, HttpError):
        state = _HTTP_STATES.get(exc.code, "error")
        return SourceStatus.model_validate(
            {
                "source": source,
                "state": state,
                "latency_ms": latency_ms,
                "retry_after_ms": exc.retry_after_ms,
                "error_code": exc.code,
            }
        )
    # The type only: an adapter's message may quote an upstream body.
    _log.warning("source failed", extra={"source": source, "error": type(exc).__name__})
    return SourceStatus(
        source=source, state="error", latency_ms=latency_ms, error_code=ErrorCode.INTERNAL
    )


async def run_sources[T](
    selected: Sequence[Selected],
    call: Callable[[SourceAdapter], Awaitable[T]],
    deadline_s: float,
) -> tuple[dict[str, Answer[T]], dict[str, SourceStatus]]:
    """Run ``call`` on every source concurrently: the answers, and a status per failure.

    Each source runs under ``fail_after(spec.timeout_s)``; whatever is still running at
    ``deadline_s`` is cancelled and reported as ``timeout``.
    """
    answers: dict[str, Answer[T]] = {}
    failures: dict[str, SourceStatus] = {}
    started = anyio.current_time()

    async def one(item: Selected) -> None:
        begun = anyio.current_time()
        try:
            with anyio.fail_after(item.adapter.spec.timeout_s):
                value = await call(item.adapter)
        except Exception as exc:  # noqa: BLE001 - a failing source never fails the call
            failures[item.source] = _failure(item.source, exc, _elapsed_ms(begun))
        else:
            answers[item.source] = Answer(value, _elapsed_ms(begun))

    with anyio.move_on_after(deadline_s):
        async with anyio.create_task_group() as tasks:
            for item in selected:
                tasks.start_soon(one, item)
    for item in selected:
        if item.source not in answers and item.source not in failures:
            failures[item.source] = _failure(item.source, TimeoutError(), _elapsed_ms(started))
    return answers, failures


class WorkLookupError(ToolError):
    """``get_work`` found no record; ``statuses`` still holds one entry per source.

    [assumption] The LLD names no type for this; the statuses ride on the error so an
    outage is never reported as a work that does not exist.
    """

    def __init__(
        self, code: ErrorCode, message: str, statuses: list[SourceStatus], retryable: bool
    ) -> None:
        super().__init__(code, message, retryable=retryable)
        self.statuses = statuses


class WorksService:
    def __init__(
        self,
        registry: SourceRegistry,
        settings: Settings,
        *,
        cache: CacheStore | None = None,
        summaries: Summaries | None = None,
    ) -> None:
        self._registry = registry
        self._settings = settings
        self._cache = cache
        self._summaries = summaries

    # @spec SRCH-17, SRCH-36
    async def get_work(self, id: str) -> tuple[Work, list[SourceStatus]]:
        """The work behind ``id``, merged from every source that understands its scheme.

        Raises ``IdentifierError`` for an id that does not parse, before any call. With no
        record, raises ``WorkLookupError``: ``not_found`` when at least one source answered,
        otherwise ``upstream_error``.
        """
        ident = parse_any(id)
        selected = [
            item
            for item in self._registry.select(sorted(GROUPS), Capability.GET)
            if ident.scheme in item.adapter.spec.id_schemes
        ]
        statuses = {item.source: item.skip for item in selected if item.skip is not None}
        runnable = [item for item in selected if item.skip is None]

        async def get(adapter: SourceAdapter) -> WorkRecord | None:
            return await adapter.get(ident)

        answers, failures = await run_sources(runnable, get, self._settings.federation.deadline_s)
        statuses.update(failures)
        records: list[WorkRecord] = []
        for source, answer in answers.items():
            found = answer.value is not None
            if answer.value is not None:
                records.append(answer.value)
            statuses[source] = SourceStatus(
                source=source,
                state="ok" if found else "empty",
                count=int(found),
                latency_ms=answer.latency_ms,
            )
        ordered = [statuses[item.source] for item in selected]
        if not records and answers:
            raise WorkLookupError(
                ErrorCode.NOT_FOUND,
                "No source has a record for this identifier",
                ordered,
                retryable=False,
            )
        if not records:
            raise WorkLookupError(
                ErrorCode.UPSTREAM_ERROR, "No source could be reached", ordered, retryable=True
            )
        # Keep the selection order, so source priority ties break the same way every time.
        rank = {item.source: index for index, item in enumerate(selected)}
        records.sort(key=lambda r: rank.get(r.provenance.source, len(rank)))
        return await self._with_cache(ident, merge(Group(records))), ordered

    async def _with_cache(self, ident: Identifier, work: Work) -> Work:
        """``work`` with the ``integrity_status`` and ``cache_state`` of its stored work, if
        the cache holds one under ``ident`` or else under one of ``work.ids``. Reads only."""
        if self._cache is None:
            return work
        for known in (ident, *work.ids):
            row = await self._cache.work_by_identifier(known.scheme, known.value)
            if row is None:
                continue
            update = {"integrity_status": row.integrity_status}
            if self._summaries is not None:
                documents = await self._summaries([row.work_id])
                update["cache_state"] = _cache_state(documents.get(row.work_id, ()))
            return work.model_copy(update=update)
        return work

    # @spec SRCH-31
    async def authors(
        self, query: str | None = None, orcid: str | None = None, limit: int = 10
    ) -> tuple[list[AuthorRecord], list[SourceStatus]]:
        """Authors from every source with ``Capability.AUTHORS``, merged (LLD-search-v3 5.8).

        ``query`` or ``orcid`` is required; with neither, ``invalid_argument`` before any
        call. Every selected source gets one status, as in search.
        """
        query = query.strip() if query else None
        orcid = orcid.strip() if orcid else None
        if not query and not orcid:
            raise ToolError(ErrorCode.INVALID_ARGUMENT, "authors needs a query or an orcid")
        selected = self._registry.select(sorted(GROUPS), Capability.AUTHORS)
        statuses = {item.source: item.skip for item in selected if item.skip is not None}
        runnable = [item for item in selected if item.skip is None]

        async def search(adapter: SourceAdapter) -> list[AuthorRecord]:
            # Converted here, so a malformed entry costs only its source's status.
            found: Sequence[BaseModel] = await adapter.search_authors(query, orcid, limit)
            return [_author_record(adapter.spec.id, entry) for entry in found]

        answers, failures = await run_sources(
            runnable, search, self._settings.federation.deadline_s
        )
        statuses.update(failures)
        records: list[AuthorRecord] = []
        for item in runnable:
            answer = answers.get(item.source)
            if answer is None:
                continue
            found = answer.value
            records.extend(found)
            statuses[item.source] = SourceStatus(
                source=item.source,
                state="ok" if found else "empty",
                count=len(found),
                latency_ms=answer.latency_ms,
            )
        merged = merge_authors(records)[:limit]
        return merged, [statuses[item.source] for item in selected]
