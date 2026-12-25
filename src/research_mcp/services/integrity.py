"""The integrity service: retractions, corrections and expressions of concern (LLD-search-v4 5.10).

``IntegrityService.check_integrity(ids)`` resolves each id to a DOI, asks the Crossref update
relations (the ``crossref_updates`` adapter, ``Capability.UPDATES``; Crossref folds Retraction
Watch records into them) and OpenAlex's ``is_retracted`` concurrently, and reduces the notices to
one status by the precedence of LLD-search-v4 2.4: ``retracted``, ``concern``, ``corrected``,
``ok``. A work no source could check stays ``unknown``. When a stored ``works`` row exists its
``integrity_status`` and ``integrity_checked_at`` are written, and a work that became
``retracted`` since the last check is listed in ``newly_retracted``. ``ids="cache"`` re-checks
every cached work as a resumable ``integrity_recheck`` job.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Final, Literal

import anyio
from pydantic import BaseModel, ConfigDict, JsonValue

from research_mcp.core.envelope import SourceStatus
from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.core.ids import Identifier, IdentifierError, normalize_doi, parse_any
from research_mcp.core.models import Clock, Conflict, UpdateNotice, WorkRecord
from research_mcp.platform.jobs import Job, JobContext, JobKind, JobService
from research_mcp.platform.stores import CacheStore, WorkCiteRow
from research_mcp.services.works import Answer, WorkLookupError, WorksService, run_sources
from research_mcp.settings import Settings
from research_mcp.sources.base import GROUPS, Capability, SourceAdapter
from research_mcp.sources.registry import Selected, SourceRegistry

MAX_IDS = 50
PAGE_SIZE = 50
CROSSREF_UPDATES: Final = "crossref_updates"
OPENALEX: Final = "openalex"
# How many ids are checked at once; the shared HTTP client still applies each source's rate
# limit [assumption: the LLD names no fan-out bound for check_integrity].
_ID_CONCURRENCY = 5

_BeforeWrite = Callable[[str, bool], Awaitable[None]]
Status = Literal["unknown", "ok", "corrected", "concern", "retracted"]
_KIND_STATUS: dict[str, Status] = {
    "retraction": "retracted",
    "expression_of_concern": "concern",
    "correction": "corrected",
}
_PRECEDENCE: tuple[Status, ...] = ("retracted", "concern", "corrected")


class IntegrityNotice(BaseModel):
    """One retraction, correction or expression of concern (LLD-search-v4 2.4)."""

    model_config = ConfigDict(defer_build=True)

    kind: Literal["retraction", "correction", "expression_of_concern"]
    source: Literal["crossref_updates", "openalex"]
    date: date | None
    doi: str | None
    detail_url: str | None


class IntegrityFinding(BaseModel):
    """The status of one requested id and the notices behind it (LLD-search-v4 2.4)."""

    model_config = ConfigDict(defer_build=True)

    id: str
    status: Status
    notices: list[IntegrityNotice]
    checked_at: datetime


class IntegrityReport(BaseModel):
    """What ``check_integrity`` returns in ``data``.

    [assumption] The LLD names the findings, ``newly_retracted`` (5.10 step 3), the
    ``is_retracted`` conflict (step 2) and the job summary (step 4) but no container for them:
    ``conflicts`` is keyed by the requested id, and ``job`` is set only for ``ids="cache"``.
    """

    model_config = ConfigDict(defer_build=True)

    findings: list[IntegrityFinding] = []
    newly_retracted: list[str] = []
    conflicts: dict[str, Conflict] = {}
    job: Job | None = None


@dataclass
class _Check:
    """One id's result before it is reported."""

    finding: IntegrityFinding
    conflict: Conflict | None
    newly_retracted: bool


@dataclass
class _Tally:
    """Per-source outcome across every id of one call, folded into one ``SourceStatus``."""

    hits: int = 0
    answered: int = 0
    failed: int = 0
    latency_ms: int = 0
    failure: SourceStatus | None = None
    skip: SourceStatus | None = None


@dataclass
class _Sources:
    updates: Selected | None
    openalex: Selected | None
    tallies: dict[str, _Tally] = field(default_factory=dict)

    def selected(self) -> list[Selected]:
        return [item for item in (self.updates, self.openalex) if item is not None]


def _from_update(notice: UpdateNotice) -> IntegrityNotice:
    related = notice.related
    return IntegrityNotice(
        kind=notice.kind,
        source=CROSSREF_UPDATES,
        date=notice.date,
        doi=related.value if related is not None and related.scheme == "doi" else None,
        detail_url=notice.detail_url,
    )


def _status(notices: Sequence[IntegrityNotice], checked: bool) -> Status:
    """Reduce notices to one status by the precedence of LLD-search-v4 2.4."""
    found = {_KIND_STATUS[notice.kind] for notice in notices}
    for status in _PRECEDENCE:
        if status in found:
            return status
    return "ok" if checked else "unknown"


def _doi_from_csl(row: WorkCiteRow) -> str | None:
    """The DOI in a stored work's CSL-JSON snapshot, normalized; ``None`` when absent."""
    try:
        csl = json.loads(row.csl_json)
    except ValueError:
        return None
    raw = csl.get("DOI") if isinstance(csl, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        return normalize_doi(raw)
    except IdentifierError:
        return None


class IntegrityService:
    """``check_integrity`` over the registry, the stored ``works`` rows and the job service."""

    def __init__(
        self,
        registry: SourceRegistry,
        settings: Settings,
        clock: Clock,
        *,
        cache: CacheStore | None = None,
        works: WorksService | None = None,
        jobs: JobService | None = None,
    ) -> None:
        self._registry = registry
        self._settings = settings
        self._clock = clock
        self._cache = cache
        self._works = works
        self._jobs = jobs
        if jobs is not None:
            jobs.register(JobKind.INTEGRITY_RECHECK, self._recheck_job, resumable=True)

    # @spec SRCH-33
    async def check_integrity(
        self, ids: Sequence[str] | Literal["cache"]
    ) -> tuple[IntegrityReport, list[SourceStatus], list[str]]:
        """Report retractions, corrections and expressions of concern for ``ids``.

        Returns the report, one status per selected source and the warnings. ``"cache"``
        submits the ``integrity_recheck`` job and returns its summary. More than 50 ids, or
        none, is ``invalid_argument`` before any call; an id that does not parse raises
        ``IdentifierError``.
        """
        if isinstance(ids, str):
            if ids != "cache":
                raise ToolError(ErrorCode.INVALID_ARGUMENT, 'ids must be a list or "cache"')
            return IntegrityReport(job=await self._submit_recheck()), [], []
        if not 1 <= len(ids) <= MAX_IDS:
            raise ToolError(ErrorCode.INVALID_ARGUMENT, f"ids must hold 1 to {MAX_IDS} items")
        idents = [parse_any(raw) for raw in ids]  # every id is validated before any call
        sources = self._select()
        warnings: list[str] = []
        checks: list[_Check | None] = [None] * len(ids)
        limiter = anyio.CapacityLimiter(_ID_CONCURRENCY)

        async def one(index: int) -> None:
            async with limiter:
                checks[index] = await self._check_id(ids[index], idents[index], sources, warnings)

        async with anyio.create_task_group() as tasks:
            for index in range(len(ids)):
                tasks.start_soon(one, index)
        done = [check for check in checks if check is not None]
        report = IntegrityReport(
            findings=[check.finding for check in done],
            newly_retracted=[check.finding.id for check in done if check.newly_retracted],
            conflicts={c.finding.id: c.conflict for c in done if c.conflict is not None},
        )
        return report, self._statuses(sources, warnings), warnings

    async def recheck_cache(self) -> list[str]:
        """Re-check every cached work now and return the work ids newly ``retracted``.

        The cache component's review builder calls this before building each batch when
        ``integrity.recheck_before_review`` is on (LLD-search-v4 5.10 step 4; SRCH-FR-26).
        """
        newly: list[str] = []

        async def note(work_id: str, retracted: bool) -> None:
            if retracted:
                newly.append(work_id)

        after: str | None = None
        while (after := await self._recheck_page(after, note)) is not None:
            pass
        return newly

    def _select(self) -> _Sources:
        updates = next(
            (
                item
                for item in self._registry.select(sorted(GROUPS), Capability.UPDATES)
                if item.source == CROSSREF_UPDATES
            ),
            None,
        )
        openalex = next(
            (
                item
                for item in self._registry.select(sorted(GROUPS), Capability.GET)
                if item.source == OPENALEX
            ),
            None,
        )
        sources = _Sources(updates, openalex)
        for item in sources.selected():
            sources.tallies[item.source] = _Tally(skip=item.skip)
        return sources

    async def _resolve(
        self, ident: Identifier, warnings: list[str]
    ) -> tuple[str | None, WorkCiteRow | None]:
        """The DOI to check and the stored ``works`` row, either of which may be missing."""
        row = None
        if self._cache is not None:
            row = await self._cache.work_by_identifier(ident.scheme, ident.value)
        if ident.scheme == "doi":
            return ident.value, row
        if row is not None:
            doi = _doi_from_csl(row)
            if doi is not None:
                return doi, row
        if self._works is not None:
            try:
                work, _ = await self._works.get_work(f"{ident.scheme}:{ident.value}")
            except (WorkLookupError, IdentifierError):
                work = None
            if work is not None:
                doi = next((i.value for i in work.ids if i.scheme == "doi"), None)
                if doi is not None:
                    return doi, row
        warnings.append(f"{ident.scheme}:{ident.value} has no DOI to check")
        return None, row

    async def _check_id(
        self, raw: str, ident: Identifier, sources: _Sources, warnings: list[str]
    ) -> _Check:
        doi, row = await self._resolve(ident, warnings)
        return await self._check_doi(raw, doi, row, sources)

    async def _check_doi(
        self,
        raw: str,
        doi: str | None,
        row: WorkCiteRow | None,
        sources: _Sources,
        before_write: _BeforeWrite | None = None,
    ) -> _Check:
        """Check one DOI and write the stored status. ``before_write`` gets the work id and
        whether it is newly retracted before the status is written, so a recheck job can
        store its summary first: an interruption then repeats a report, never loses one."""
        notices: list[IntegrityNotice] = []
        conflict: Conflict | None = None
        checked = False
        if doi is not None:
            notices, conflict, checked = await self._ask(Identifier("doi", doi), sources)
        status = _status(notices, checked)
        checked_at = self._clock.now()
        newly = False
        # A work no source could check keeps its stored status: an outage must never clear
        # a retraction [assumption: 5.10 step 5 says only that it "keeps unknown"].
        if row is not None and before_write is not None:
            newly = status == "retracted" and row.integrity_status != "retracted"
            await before_write(row.work_id, newly)
        if row is not None and self._cache is not None and status != "unknown":
            before = await self._cache.work_integrity_set(row.work_id, status, checked_at)
            if before_write is None:
                newly = status == "retracted" and before not in (None, "retracted")
        finding = IntegrityFinding(id=raw, status=status, notices=notices, checked_at=checked_at)
        return _Check(finding, conflict, newly)

    async def _ask(
        self, doi: Identifier, sources: _Sources
    ) -> tuple[list[IntegrityNotice], Conflict | None, bool]:
        """Crossref updates and OpenAlex for one DOI: notices, the retraction conflict, and
        whether at least one source answered."""
        runnable = [item for item in sources.selected() if item.skip is None]

        async def call(adapter: SourceAdapter) -> Sequence[BaseModel] | WorkRecord | None:
            if adapter.spec.id == CROSSREF_UPDATES:
                return await adapter.updates(doi)
            return await adapter.get(doi)

        answers, failures = await run_sources(runnable, call, self._settings.federation.deadline_s)
        for source, failure in failures.items():
            tally = sources.tallies[source]
            tally.failed += 1
            tally.failure = failure
            tally.latency_ms = max(tally.latency_ms, failure.latency_ms or 0)
        notices: list[IntegrityNotice] = []
        crossref_retracted: bool | None = None
        openalex_retracted: bool | None = None
        crossref = answers.get(CROSSREF_UPDATES)
        if crossref is not None:
            listed = crossref.value if isinstance(crossref.value, Sequence) else ()
            found = [_from_update(n) for n in listed if isinstance(n, UpdateNotice)]
            notices.extend(found)
            crossref_retracted = any(n.kind == "retraction" for n in found)
            self._tally(sources, CROSSREF_UPDATES, crossref, bool(found))
        openalex = answers.get(OPENALEX)
        if openalex is not None:
            record = openalex.value if isinstance(openalex.value, WorkRecord) else None
            openalex_retracted = record.is_retracted if record is not None else None
            if openalex_retracted:
                notices.append(
                    IntegrityNotice(
                        kind="retraction", source=OPENALEX, date=None, doi=None, detail_url=None
                    )
                )
            self._tally(sources, OPENALEX, openalex, record is not None)
        conflict = None
        if (
            crossref_retracted is not None
            and openalex_retracted is not None
            and crossref_retracted != openalex_retracted
        ):
            # The cautious reading wins (a retraction notice is enough) and the disagreement
            # is reported, not hidden (LLD-search-v4 5.10 step 2; SRCH-FR-14).
            conflict = Conflict(
                field="is_retracted",
                values={CROSSREF_UPDATES: crossref_retracted, OPENALEX: openalex_retracted},
            )
        return notices, conflict, bool(answers)

    @staticmethod
    def _tally(sources: _Sources, source: str, answer: Answer[object], hit: bool) -> None:
        tally = sources.tallies[source]
        tally.answered += 1
        tally.hits += int(hit)
        tally.latency_ms = max(tally.latency_ms, answer.latency_ms)

    @staticmethod
    def _statuses(sources: _Sources, warnings: list[str]) -> list[SourceStatus]:
        """One status per selected source (SRCH-INV-1), across every id of the call."""
        statuses: list[SourceStatus] = []
        for item in sources.selected():
            tally = sources.tallies[item.source]
            if tally.skip is not None:
                statuses.append(tally.skip)
            elif tally.answered == 0 and tally.failure is not None:
                statuses.append(tally.failure)
            else:
                if tally.failed:
                    warnings.append(
                        f"{item.source} failed for {tally.failed} of "
                        f"{tally.failed + tally.answered} checks"
                    )
                statuses.append(
                    SourceStatus(
                        source=item.source,
                        state="ok" if tally.hits else "empty",
                        count=tally.hits,
                        latency_ms=tally.latency_ms,
                    )
                )
        return statuses

    async def _submit_recheck(self) -> Job:
        if self._jobs is None:
            raise ToolError(ErrorCode.INTERNAL, "The job service is not available")
        job_id = await self._jobs.submit(JobKind.INTEGRITY_RECHECK, {})
        return await self._jobs.status(job_id)

    async def _recheck_page(
        self,
        after: str | None,
        before_write: _BeforeWrite,
        written: Callable[[str], Awaitable[None]] | None = None,
    ) -> str | None:
        """Check one page of cached works after ``after`` and return the last work id, or
        ``None`` when no page is left. ``before_write`` runs for each work before its status
        is written and ``written`` after it."""
        if self._cache is None:
            return None
        work_ids = await self._cache.cached_work_ids(after=after, limit=PAGE_SIZE)
        if not work_ids:
            return None
        sources = self._select()
        for work_id in work_ids:
            row = await self._cache.work_get(work_id)
            if row is not None:
                await self._check_doi(work_id, _doi_from_csl(row), row, sources, before_write)
            if written is not None:
                await written(work_id)
        return work_ids[-1]

    async def _recheck_job(self, ctx: JobContext) -> JsonValue:
        """The ``integrity_recheck`` handler: pages of 50, resumable from ``jobs.cursor``.

        The cursor holds the last finished work id and the summary so far. A newly retracted
        work enters the summary, still under the previous work id, before its status is
        written; the cursor moves past a work only after its write. A job stopped in between
        re-checks that work on resume, so it neither leaves the status stale nor drops the
        report.
        """
        state = _RecheckCursor.load(ctx.cursor)

        async def note(work_id: str, retracted: bool) -> None:
            if retracted and work_id not in state.newly_retracted:
                state.newly_retracted.append(work_id)
                await ctx.checkpoint(state.dump())

        async def written(work_id: str) -> None:
            state.after = work_id
            await ctx.checkpoint(state.dump())

        while (last := await self._recheck_page(state.after, note, written)) is not None:
            state.after = last
            state.pages += 1
            await ctx.checkpoint(state.dump())
        result: dict[str, JsonValue] = {
            "pages": state.pages,
            "newly_retracted": list(state.newly_retracted),
        }
        return result


@dataclass
class _RecheckCursor:
    """The resume state of an ``integrity_recheck`` job, stored as JSON in ``jobs.cursor``."""

    after: str | None = None
    pages: int = 0
    newly_retracted: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, raw: str | None) -> _RecheckCursor:
        if raw is None:
            return cls()
        data = json.loads(raw)
        return cls(
            after=data["after"],
            pages=int(data["pages"]),
            newly_retracted=[str(i) for i in data["newly_retracted"]],
        )

    def dump(self) -> str:
        return json.dumps(
            {"after": self.after, "pages": self.pages, "newly_retracted": self.newly_retracted}
        )
