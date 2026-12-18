"""``check_integrity``: retractions, corrections and expressions of concern (LLD-search-v4 5.10).

The real ``crossref_updates`` and ``openalex`` adapters run against golden upstream bodies served
by an in-memory HTTP port, so the whole path from a Crossref ``update-to`` entry (including a
Retraction Watch record) and OpenAlex ``is_retracted`` to the reported status is checked.
Nothing reaches the network.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

import aiosqlite
import pytest

from research_mcp.core.errors import ErrorCode, HttpError, ToolError
from research_mcp.core.ids import IdentifierError
from research_mcp.core.models import JsonValue
from research_mcp.platform.jobs import JobService
from research_mcp.platform.stores import (
    CACHE_MIGRATIONS,
    STATE_MIGRATIONS,
    CacheStore,
    Database,
    Migrator,
    StateStore,
)
from research_mcp.services.integrity import IntegrityReport, IntegrityService
from research_mcp.settings import Settings, SourceSettings
from research_mcp.sources.base import SourceContext, SourceSpec
from research_mcp.sources.registry import SourceRegistry
from research_mcp.testing.clock import FakeClock

NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
CONTACT_EMAIL = "conformance@research-mcp.dev"
MODULES = ["research_mcp.sources.crossref_updates", "research_mcp.sources.openalex"]
CROSSREF = "https://api.crossref.org/works/"
OPENALEX = "https://api.openalex.org/works/doi:"


class OfflineSettings(Settings):
    """Settings from keyword arguments only: no config file, no environment."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


def _update(kind: str, doi: str, day: tuple[int, int, int], **extra: Any) -> dict[str, Any]:
    return {
        "DOI": doi,
        "type": kind,
        "label": kind.replace("_", " ").title(),
        "updated": {"date-parts": [list(day)]},
        **extra,
    }


def _crossref(doi: str, *updates: dict[str, Any]) -> dict[str, Any]:
    message: dict[str, Any] = {"DOI": doi, "title": ["A work"], "type": "journal-article"}
    if updates:
        message["update-to"] = list(updates)
    return {"status": "ok", "message-type": "work", "message": message}


def _openalex(doi: str, number: int, retracted: bool) -> dict[str, Any]:
    return {
        "id": f"https://openalex.org/W{number}",
        "doi": f"https://doi.org/{doi}",
        "title": "A work",
        "publication_year": 2020,
        "type": "article",
        "is_retracted": retracted,
    }


# Golden fixtures: the upstream bodies of each DOI, and the finding they must produce. The
# Retraction Watch entries carry Crossref's "source": "retraction-watch" and a "record-id".
# They sit in "update-to", the field the crossref_updates adapter reads today; a real article
# lists its notices in "updated-by" (test_recorded_retraction_watch_response, issue #75).
RW = {"source": "retraction-watch", "record-id": 41723}
GOLDEN: list[dict[str, Any]] = [
    {
        "doi": "10.1000/rw.retracted",
        "crossref": _crossref(
            "10.1000/rw.retracted",
            _update("retraction", "10.1000/rw.notice", (2024, 3, 5), **RW),
            _update("correction", "10.1000/rw.erratum", (2022, 1, 2)),
        ),
        "openalex": _openalex("10.1000/rw.retracted", 1, True),
        "status": "retracted",
        "notices": [
            ("retraction", "crossref_updates", "10.1000/rw.notice", date(2024, 3, 5)),
            ("correction", "crossref_updates", "10.1000/rw.erratum", date(2022, 1, 2)),
            ("retraction", "openalex", None, None),
        ],
        "conflict": None,
    },
    {
        "doi": "10.1000/rw.only",
        "crossref": _crossref(
            "10.1000/rw.only", _update("retraction", "10.1000/rw.only.notice", (2025, 7, 1), **RW)
        ),
        "openalex": _openalex("10.1000/rw.only", 2, False),
        "status": "retracted",
        "notices": [("retraction", "crossref_updates", "10.1000/rw.only.notice", date(2025, 7, 1))],
        "conflict": {"crossref_updates": True, "openalex": False},
    },
    {
        "doi": "10.1000/openalex.only",
        "crossref": _crossref("10.1000/openalex.only"),
        "openalex": _openalex("10.1000/openalex.only", 3, True),
        "status": "retracted",
        "notices": [("retraction", "openalex", None, None)],
        "conflict": {"crossref_updates": False, "openalex": True},
    },
    {
        "doi": "10.1000/concern",
        "crossref": _crossref(
            "10.1000/concern",
            _update("correction", "10.1000/concern.fix", (2021, 5, 6)),
            _update("expression_of_concern", "10.1000/concern.eoc", (2023, 9, 9)),
        ),
        "openalex": _openalex("10.1000/concern", 4, False),
        "status": "concern",
        "notices": [
            ("correction", "crossref_updates", "10.1000/concern.fix", date(2021, 5, 6)),
            ("expression_of_concern", "crossref_updates", "10.1000/concern.eoc", date(2023, 9, 9)),
        ],
        "conflict": None,
    },
    {
        "doi": "10.1000/corrected",
        "crossref": _crossref(
            "10.1000/corrected",
            _update("erratum", "10.1000/corrected.erratum", (2020, 2, 3)),
            _update("corrigendum", "10.1000/corrected.corrigendum", (2020, 4, 5)),
            _update("new_version", "10.1000/corrected.v2", (2021, 1, 1)),
        ),
        "openalex": _openalex("10.1000/corrected", 5, False),
        "status": "corrected",
        "notices": [
            ("correction", "crossref_updates", "10.1000/corrected.erratum", date(2020, 2, 3)),
            ("correction", "crossref_updates", "10.1000/corrected.corrigendum", date(2020, 4, 5)),
        ],
        "conflict": None,
    },
    {
        "doi": "10.1000/clean",
        "crossref": _crossref("10.1000/clean"),
        "openalex": _openalex("10.1000/clean", 6, False),
        "status": "ok",
        "notices": [],
        "conflict": None,
    },
]


class FakeHttp:
    """An in-memory ``HttpPort``: a body or an ``HttpError`` per URL, every call recorded."""

    def __init__(self, routes: Mapping[str, JsonValue | HttpError]) -> None:
        self.routes = dict(routes)
        self.calls: list[tuple[str, str]] = []

    async def get_json(self, url: str, *, source: str, **_: Any) -> JsonValue:
        self.calls.append((source, url))
        found = self.routes.get(url, HttpError(ErrorCode.NOT_FOUND, status=404))
        if isinstance(found, HttpError):
            raise found
        return found


def crossref_url(doi: str) -> str:
    return CROSSREF + quote(doi, safe="/")


def golden_routes() -> dict[str, JsonValue | HttpError]:
    routes: dict[str, JsonValue | HttpError] = {}
    for case in GOLDEN:
        routes[crossref_url(case["doi"])] = case["crossref"]
        routes[OPENALEX + case["doi"]] = case["openalex"]
    return routes


def make_registry(http: FakeHttp, clock: FakeClock) -> tuple[SourceRegistry, Settings]:
    config = OfflineSettings(contact={"email": CONTACT_EMAIL})

    def ctx(spec: SourceSpec) -> SourceContext:
        return SourceContext(
            http=cast(Any, http),
            mcp=None,
            settings=SourceSettings(),
            clock=clock,
            contact_email=CONTACT_EMAIL,
        )

    registry = SourceRegistry(
        config,
        ctx,
        has_credential=lambda name: name == "OPENALEX_API_KEY",
        clock=clock,
        modules=MODULES,
    )
    return registry, config


def make_service(
    http: FakeHttp,
    *,
    cache: CacheStore | None = None,
    jobs: JobService | None = None,
) -> IntegrityService:
    clock = FakeClock(NOW)
    registry, config = make_registry(http, clock)
    return IntegrityService(registry, config, clock, cache=cache, jobs=jobs)


def as_tuples(report: IntegrityReport, id: str) -> list[tuple[Any, ...]]:
    finding = next(f for f in report.findings if f.id == id)
    return [(n.kind, n.source, n.doi, n.date) for n in finding.notices]


@pytest.fixture
async def cache_db(tmp_path: Path) -> AsyncIterator[Database]:
    (tmp_path / "cache").mkdir()
    db = Database(tmp_path / "cache" / "cache.db")
    await db.open(Migrator(CACHE_MIGRATIONS))
    yield db
    await db.close()


@pytest.fixture
async def state_db(tmp_path: Path) -> AsyncIterator[Database]:
    db = Database(tmp_path / "state.db")
    await db.open(Migrator(STATE_MIGRATIONS))
    yield db
    await db.close()


async def insert_work(
    conn: aiosqlite.Connection,
    work_id: str,
    *,
    doi: str | None,
    status: str = "unknown",
    ident: tuple[str, str] | None = None,
    document: str | None = "cached",
) -> None:
    csl: dict[str, Any] = {"id": work_id, "type": "article-journal", "title": "A work"}
    if doi is not None:
        csl["DOI"] = doi.upper()
    stamp = NOW.isoformat()
    await conn.execute(
        "INSERT INTO works (work_id, work_type, title, title_key, csl_json, integrity_status,"
        " created_at, updated_at) VALUES (?, 'article', 'A work', 'work', ?, ?, ?, ?)",
        (work_id, json.dumps(csl), status, stamp, stamp),
    )
    for scheme, value in [("doi", doi)] if doi is not None else []:
        await conn.execute(
            "INSERT INTO identifiers VALUES (?, ?, ?, ?, 'crossref', ?)",
            (scheme, value, value, work_id, stamp),
        )
    if ident is not None:
        await conn.execute(
            "INSERT INTO identifiers VALUES (?, ?, ?, ?, 'arxiv', ?)",
            (ident[0], ident[1], ident[1], work_id, stamp),
        )
    if document is not None:
        await conn.execute(
            "INSERT INTO documents (doc_id, work_id, kind, source, state, cached_at,"
            " fetch_recipe_json, archive_path) VALUES (?, ?, 'pdf', 'arxiv', ?, ?, '{}', ?)",
            (f"d-{work_id}", work_id, document, stamp, f"/a/{work_id}.pdf"),
        )


async def stored_status(db: Database, work_id: str) -> tuple[str, str | None]:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT integrity_status, integrity_checked_at FROM works WHERE work_id = ?",
            (work_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
    assert row is not None
    return row[0], row[1]


# @spec SRCH-33
async def test_retractions_golden_fixtures() -> None:
    """@spec SRCH-33: check_integrity reports retractions, corrections and expressions of
    concern, including Retraction Watch records, as the golden fixtures expect."""
    http = FakeHttp(golden_routes())
    service = make_service(http)
    ids = [f"https://doi.org/{case['doi']}" for case in GOLDEN]

    report, statuses, warnings = await service.check_integrity(ids)

    assert [finding.id for finding in report.findings] == ids
    for raw, case in zip(ids, GOLDEN, strict=True):
        finding = next(f for f in report.findings if f.id == raw)
        assert finding.status == case["status"], case["doi"]
        assert finding.checked_at == NOW
        assert as_tuples(report, raw) == case["notices"], case["doi"]
        conflict = report.conflicts.get(raw)
        if case["conflict"] is None:
            assert conflict is None, case["doi"]
        else:
            assert conflict is not None
            assert conflict.field == "is_retracted"
            assert conflict.values == case["conflict"]
    rw = next(f for f in report.findings if f.id.endswith("rw.retracted"))
    assert rw.notices[0].detail_url == "https://doi.org/10.1000/rw.notice"
    assert report.newly_retracted == []  # no stored works: nothing to compare against
    assert report.job is None
    assert warnings == []
    assert [(s.source, s.state, s.count) for s in statuses] == [
        ("crossref_updates", "ok", 4),  # the DOIs with a notice
        ("openalex", "ok", len(GOLDEN)),
    ]
    # Each DOI was asked of both sources exactly once, through their own hosts.
    assert sorted(url for _, url in http.calls) == sorted(golden_routes())
    assert {source for source, _ in http.calls} == {"crossref_updates", "openalex"}


async def test_stored_work_written_and_newly_retracted(cache_db: Database) -> None:
    """@spec SRCH-33: a stored work's integrity_status and integrity_checked_at are written,
    a non-DOI id resolves through its stored CSL DOI, and a change to retracted is reported
    once in newly_retracted."""
    async with cache_db.write() as conn:
        await insert_work(conn, "w-rw", doi="10.1000/rw.only", status="ok")
        await insert_work(conn, "w-arx", doi="10.1000/corrected", ident=("arxiv", "2101.00001"))
    http = FakeHttp(golden_routes())
    service = make_service(http, cache=CacheStore(cache_db))

    report, _, warnings = await service.check_integrity(["doi:10.1000/rw.only", "arXiv:2101.00001"])

    assert [(f.id, f.status) for f in report.findings] == [
        ("doi:10.1000/rw.only", "retracted"),
        ("arXiv:2101.00001", "corrected"),
    ]
    assert report.newly_retracted == ["doi:10.1000/rw.only"]
    assert warnings == []
    assert await stored_status(cache_db, "w-rw") == ("retracted", NOW.isoformat())
    assert await stored_status(cache_db, "w-arx") == ("corrected", NOW.isoformat())

    again, _, _ = await service.check_integrity(["doi:10.1000/rw.only"])
    assert again.newly_retracted == []


async def test_failing_sources_keep_unknown_and_report_status(cache_db: Database) -> None:
    """@spec SRCH-33: when no source can check a work it is unknown, its stored status is kept,
    and every selected source reports a status with the error."""
    async with cache_db.write() as conn:
        await insert_work(conn, "w1", doi="10.1000/down", status="retracted")
    down = HttpError(ErrorCode.UPSTREAM_ERROR, status=503)
    http = FakeHttp({crossref_url("10.1000/down"): down, OPENALEX + "10.1000/down": down})
    service = make_service(http, cache=CacheStore(cache_db))

    report, statuses, _ = await service.check_integrity(["10.1000/down"])

    assert [(f.status, f.notices) for f in report.findings] == [("unknown", [])]
    assert [(s.source, s.state, s.error_code) for s in statuses] == [
        ("crossref_updates", "error", ErrorCode.UPSTREAM_ERROR),
        ("openalex", "error", ErrorCode.UPSTREAM_ERROR),
    ]
    assert await stored_status(cache_db, "w1") == ("retracted", None)


async def test_one_failing_source_still_checks_and_warns() -> None:
    """@spec SRCH-33: a failing source costs only its own answer; the other source still
    decides the status and the partial failure is a warning."""
    routes = golden_routes()
    routes[OPENALEX + "10.1000/concern"] = HttpError(ErrorCode.UPSTREAM_TIMEOUT)
    service = make_service(FakeHttp(routes))

    report, statuses, warnings = await service.check_integrity(["10.1000/concern", "10.1000/clean"])

    assert [f.status for f in report.findings] == ["concern", "ok"]
    assert report.conflicts == {}
    assert [(s.source, s.state) for s in statuses] == [
        ("crossref_updates", "ok"),
        ("openalex", "ok"),
    ]
    assert warnings == ["openalex failed for 1 of 2 checks"]


async def test_id_without_doi_stays_unknown_with_warning() -> None:
    """@spec SRCH-33: an id that resolves to no DOI is reported unknown with a warning and
    no source is called for it."""
    http = FakeHttp({})
    service = make_service(http)

    report, statuses, warnings = await service.check_integrity(["arxiv:2101.00002"])

    assert [(f.id, f.status) for f in report.findings] == [("arxiv:2101.00002", "unknown")]
    assert warnings == ["arxiv:2101.00002 has no DOI to check"]
    assert http.calls == []
    assert [(s.source, s.state) for s in statuses] == [
        ("crossref_updates", "empty"),
        ("openalex", "empty"),
    ]


async def test_bad_arguments_rejected_before_any_call() -> None:
    """@spec SRCH-33: no ids, more than 50, an unparseable id or an unknown string is rejected
    before any source is called."""
    http = FakeHttp(golden_routes())
    service = make_service(http)

    with pytest.raises(ToolError) as empty:
        await service.check_integrity([])
    assert empty.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(ToolError) as many:
        await service.check_integrity([f"10.1000/x{i}" for i in range(51)])
    assert many.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(IdentifierError):
        await service.check_integrity(["10.1000/clean", "doi_10.1145_x"])
    with pytest.raises(ToolError) as word:
        await service.check_integrity(cast(Any, "everything"))
    assert word.value.code is ErrorCode.INVALID_ARGUMENT
    assert http.calls == []


async def test_cache_recheck_is_a_resumable_job(cache_db: Database, state_db: Database) -> None:
    """@spec SRCH-33: ids="cache" re-checks every cached work as an integrity_recheck job in
    pages, stores the cursor, and lists the works that became retracted; recheck_cache does
    the same inline for the review builder."""
    async with cache_db.write() as conn:
        await insert_work(conn, "w1", doi="10.1000/rw.retracted", status="ok")
        await insert_work(conn, "w2", doi="10.1000/clean")
        await insert_work(conn, "w3", doi="10.1000/openalex.only", document="archived")
        await insert_work(conn, "w4", doi="10.1000/concern", document=None)  # not cached
        await insert_work(conn, "w5", doi=None)
    cache = CacheStore(cache_db)
    http = FakeHttp(golden_routes())
    clock = FakeClock(NOW)
    async with JobService(StateStore(state_db), clock) as jobs:
        service = make_service(http, cache=cache, jobs=jobs)
        submitted, statuses, _ = await service.check_integrity("cache")
        assert submitted.job is not None
        assert submitted.job.kind == "integrity_recheck"
        assert submitted.findings == [] and statuses == []
        job = await jobs.wait(submitted.job.job_id)

    assert job.state == "succeeded"
    assert job.result == {"pages": 1, "newly_retracted": ["w1", "w3"]}
    assert job.cursor is not None and json.loads(job.cursor)["after"] == "w5"
    assert await stored_status(cache_db, "w1") == ("retracted", NOW.isoformat())
    assert await stored_status(cache_db, "w2") == ("ok", NOW.isoformat())
    assert await stored_status(cache_db, "w4") == ("unknown", None)
    assert await stored_status(cache_db, "w5") == ("unknown", None)
    assert not any("10.1000/concern" in url for _, url in http.calls)

    # The review builder's inline re-check finds nothing new the second time.
    assert await make_service(http, cache=cache).recheck_cache() == []


async def test_cache_recheck_needs_the_job_service() -> None:
    """@spec SRCH-33: without a job service ids="cache" is an internal error, not a silent
    empty result."""
    service = make_service(FakeHttp({}))
    with pytest.raises(ToolError) as missing:
        await service.check_integrity("cache")
    assert missing.value.code is ErrorCode.INTERNAL


class ResumedContext:
    """The parts of ``JobContext`` the recheck handler uses, starting from a stored cursor."""

    def __init__(self, cursor: str | None) -> None:
        self.cursor = cursor
        self.checkpoints: list[str] = []

    async def checkpoint(self, cursor: str) -> None:
        self.cursor = cursor
        self.checkpoints.append(cursor)


async def test_resumed_recheck_keeps_the_earlier_summary(cache_db: Database) -> None:
    """@spec SRCH-33: a recheck job resumed from its cursor continues after the stored work id
    and still reports the works found newly retracted before it stopped."""
    async with cache_db.write() as conn:
        await insert_work(conn, "w1", doi="10.1000/rw.retracted", status="retracted")
        await insert_work(conn, "w2", doi="10.1000/rw.only", status="ok")
    http = FakeHttp(golden_routes())
    service = make_service(http, cache=CacheStore(cache_db))
    ctx = ResumedContext(json.dumps({"after": "w1", "pages": 1, "newly_retracted": ["w1"]}))

    result = await service._recheck_job(cast(Any, ctx))

    assert result == {"pages": 2, "newly_retracted": ["w1", "w2"]}
    assert not any("rw.retracted" in url for _, url in http.calls)  # w1 is not re-checked
    assert json.loads(ctx.checkpoints[-1]) == {
        "after": "w2",
        "pages": 2,
        "newly_retracted": ["w1", "w2"],
    }


class CrashingContext(ResumedContext):
    """Stores the first checkpoint, then fails as if the daemon stopped right after it."""

    async def checkpoint(self, cursor: str) -> None:
        await super().checkpoint(cursor)
        if len(self.checkpoints) == 1:
            raise RuntimeError("stopped")


async def test_recheck_interrupted_mid_page_loses_no_retraction(cache_db: Database) -> None:
    """@spec SRCH-33: a job stopped after a newly retracted work enters its summary but before
    the status is written re-checks that work on resume: the status is written and the work
    is reported once."""
    async with cache_db.write() as conn:
        await insert_work(conn, "w1", doi="10.1000/rw.only", status="ok")
        await insert_work(conn, "w2", doi="10.1000/clean")
    http = FakeHttp(golden_routes())
    service = make_service(http, cache=CacheStore(cache_db))
    crashed = CrashingContext(None)

    with pytest.raises(RuntimeError):
        await service._recheck_job(cast(Any, crashed))
    assert json.loads(crashed.checkpoints[0]) == {
        "after": None,
        "pages": 0,
        "newly_retracted": ["w1"],
    }
    assert await stored_status(cache_db, "w1") == ("ok", None)  # stopped before the write

    resumed = ResumedContext(crashed.cursor)
    result = await service._recheck_job(cast(Any, resumed))

    assert result == {"pages": 1, "newly_retracted": ["w1"]}
    assert await stored_status(cache_db, "w1") == ("retracted", NOW.isoformat())
    assert await stored_status(cache_db, "w2") == ("ok", NOW.isoformat())


# A real Crossref response for a retracted article, trimmed to the fields that matter and
# recorded 2026-12-17 (public bibliographic metadata; no credential was used). Crossref puts
# the article's notices, Retraction Watch records included, in "updated-by".
RECORDED_DOI = "10.1016/s0140-6736(97)11096-0"
RECORDED_CROSSREF: dict[str, Any] = {
    "status": "ok",
    "message-type": "work",
    "message": {
        "DOI": RECORDED_DOI,
        "type": "journal-article",
        "title": [
            "RETRACTED: Ileal-lymphoid-nodular hyperplasia, non-specific colitis, and"
            " pervasive developmental disorder in children"
        ],
        "updated-by": [
            {
                "DOI": "10.1016/s0140-6736(04)15715-2",
                "type": "correction",
                "label": "Correction",
                "source": "retraction-watch",
                "record-id": "17269",
                "updated": {"date-parts": [[2004, 3, 6]]},
            },
            {
                "DOI": "10.1016/s0140-6736(10)60175-4",
                "type": "retraction",
                "label": "Retraction",
                "source": "retraction-watch",
                "record-id": "4036",
                "updated": {"date-parts": [[2010, 2, 6]]},
            },
        ],
    },
}


@pytest.mark.xfail(
    strict=True,
    reason="crossref_updates reads update-to, not updated-by (issue #75, M1-13 scope)",
)
async def test_recorded_retraction_watch_response() -> None:
    """@spec SRCH-33: a recorded Crossref response whose Retraction Watch records sit in
    updated-by is reported as retracted with both notices."""
    http = FakeHttp({crossref_url(RECORDED_DOI): RECORDED_CROSSREF})
    service = make_service(http)

    report, _, _ = await service.check_integrity([RECORDED_DOI])

    assert report.findings[0].status == "retracted"
    assert as_tuples(report, RECORDED_DOI) == [
        ("correction", "crossref_updates", "10.1016/s0140-6736(04)15715-2", date(2004, 3, 6)),
        ("retraction", "crossref_updates", "10.1016/s0140-6736(10)60175-4", date(2010, 2, 6)),
    ]
