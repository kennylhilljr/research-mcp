"""``CacheService.fetch`` for one item (LLD-cache-v2 5.2, steps 1 to 5).

The database, the lifecycle and the downloader are real; the works lookup and the source
policies are fakes, the resolver is a fake and every upstream is an ``httpx.MockTransport``.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import anyio
import anyio.lowlevel
import httpx
import pytest

from research_mcp.core.envelope import Untrusted
from research_mcp.core.errors import ErrorCode, HttpError, ToolError
from research_mcp.core.ids import Identifier
from research_mcp.core.models import OaLocation, Work
from research_mcp.platform.download import Downloader, DownloadPolicy
from research_mcp.platform.stores import CACHE_MIGRATIONS, Database, Migrator
from research_mcp.services.cache import NO_STATE, CacheService, DocumentsRepo, WorksRepo
from research_mcp.services.lifecycle import CollectionsRepo, Event, LifecycleService
from research_mcp.services.works import WorksService
from research_mcp.settings import Settings
from research_mcp.sources.registry import SourceRegistry
from research_mcp.testing.clock import FakeClock

NOW = datetime(2026, 12, 25, 9, tzinfo=UTC)
DOI = "10.1000/one"
ARXIV = "2401.00001"
PAGE = "https://anywhere.test/page"
PDF = b"%PDF-1.7\n" + b"0" * 200
HTML = b"<!doctype html><title>t</title>"
HOSTS = {"arxiv": "arxiv.org", "europe_pmc": "pmc.test", "core": "core.test"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``Settings()`` must not read the configuration of the machine."""
    monkeypatch.setenv("HOME", str(tmp_path))


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(tmp_path / "cache.db")
    await database.open(Migrator(CACHE_MIGRATIONS))
    yield database
    await database.close()


def _location(source: str, kind: str = "pdf", name: str = "paper") -> OaLocation:
    host = HOSTS.get(source, "other.test")
    return OaLocation.model_validate(
        {"url": f"https://{host}/{name}.{kind}", "source": source, "kind": kind}
    )


class FakeWorks:
    def __init__(self, *locations: OaLocation) -> None:
        self.locations = list(locations)
        self.ids = [Identifier("doi", DOI)]
        self.calls: list[str] = []

    async def get_work(self, id: str) -> tuple[Work, list[Any]]:
        self.calls.append(id)
        await anyio.lowlevel.checkpoint()
        work = Work(
            ids=self.ids,
            title=Untrusted(source="crossref", content="A Study of Things"),
            authors=[],
            year=2024,
            venue=None,
            work_type="article",
            abstract=Untrusted(source="crossref", content="An abstract."),
            oa_locations=self.locations,
            found_in=["crossref"],
        )
        return work, []


class FakeRegistry:
    def get(self, id: str) -> None:
        return None

    def policy(self, source: str) -> Any:
        if source not in HOSTS:
            raise HttpError(ErrorCode.BLOCKED_BY_POLICY)
        return SimpleNamespace(hosts=frozenset({HOSTS[source]}))


class Resolver:
    """``during`` runs in every download: after the cache lookups, before the recording."""

    def __init__(self) -> None:
        self.during: Callable[[], Awaitable[None]] | None = None

    async def resolve(self, host: str) -> list[str]:
        if self.during is not None:
            await self.during()
        return ["93.184.216.34"]


@dataclass
class Upstream:
    """Serves each URL from its path's extension unless a response is given for it."""

    responses: dict[str, tuple[int, str, bytes]] = field(default_factory=dict)
    requests: list[str] = field(default_factory=list)

    def factory(self, host: str, ip: str) -> httpx.AsyncBaseTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        is_pdf = url.endswith(".pdf")
        default = (200, "application/pdf" if is_pdf else "text/html", PDF if is_pdf else HTML)
        status, media_type, body = self.responses.get(url, default)
        # An unread stream, as a real transport gives the downloader.
        return httpx.Response(
            status, stream=httpx.ByteStream(body), headers={"Content-Type": media_type}
        )


@dataclass
class Harness:
    cache: CacheService
    lifecycle: LifecycleService
    works: FakeWorks
    upstream: Upstream
    resolver: Resolver
    data_dir: Path

    def files(self) -> list[Path]:
        return [p for p in (self.data_dir / "files").rglob("*") if p.is_file()]


def _harness(db: Database, tmp_path: Path, *locations: OaLocation, pdf: bool = True) -> Harness:
    settings = Settings()
    clock = FakeClock(NOW)
    works = FakeWorks(*locations)
    upstream = Upstream()
    resolver = Resolver()
    data_dir = tmp_path / "data"
    downloader = Downloader(
        resolver,
        DownloadPolicy(frozenset(), 0),
        data_dir,
        transport_factory=upstream.factory,
    )
    lifecycle = LifecycleService(db, clock=clock, settings=settings.cache)
    cache = CacheService(
        db,
        works=cast(WorksService, works),
        registry=cast(SourceRegistry, FakeRegistry()),
        downloader=downloader,
        lifecycle=lifecycle,
        clock=clock,
        settings=settings,
        has_extra=lambda extra: pdf,
    )
    return Harness(cache, lifecycle, works, upstream, resolver, data_dir)


async def _rows(db: Database, sql: str) -> list[Any]:
    async with db.read() as conn:
        cursor = await conn.execute(sql)
        rows = await cursor.fetchall()
        await cursor.close()
    return list(rows)


async def _count(db: Database, table: str) -> int:
    return int((await _rows(db, f"SELECT count(*) FROM {table}"))[0][0])  # noqa: S608


async def _store_article(db: Database) -> str:
    """A known work that has ``PAGE`` as an identifier, and no document."""
    works = FakeWorks()
    works.ids = [Identifier("url", PAGE)]
    work, _ = await works.get_work(PAGE)
    async with db.write() as conn:
        return await WorksRepo(db).upsert(conn, work, now=NOW)


async def _nothing_stored(db: Database) -> None:
    for table in ("works", "documents", "files", "outbox"):
        assert await _count(db, table) == 0, table


@pytest.mark.anyio
async def test_fetch_picks_best_oa_location_by_preference(db: Database, tmp_path: Path) -> None:
    """@spec CACHE-10: locations are tried by preference until one downloads."""
    locations = [_location("core"), _location("europe_pmc"), _location("arxiv")]
    harness = _harness(db, tmp_path, *locations)
    harness.upstream.responses[locations[2].url] = (500, "text/html", b"")

    result = await harness.cache.fetch(DOI)

    # arXiv comes first in CACHE-FR-1 and fails, so PMC is next and CORE is never asked.
    assert harness.upstream.requests == [locations[2].url, locations[1].url]
    assert (result.source, result.state, result.kind) == ("europe_pmc", "cached", "pdf")
    assert (result.extract_status, result.reused) == ("pending", False)
    assert result.summary.content == "An abstract."
    assert result.expires_at is not None
    document = await DocumentsRepo(db).get(result.doc_id)
    assert document is not None
    assert json.loads(document.fetch_recipe_json) == {
        "identifier": f"doi:{DOI}",
        "url": locations[1].url,
        "source": "europe_pmc",
        "prefer": [],
        "kind": "pdf",
        "version": None,
    }
    [file] = await DocumentsRepo(db).files(result.doc_id)
    assert (file.final_url, file.http_status, file.size_bytes) == (locations[1].url, 200, len(PDF))
    assert file.storage_path is not None
    assert await anyio.Path(file.storage_path).read_bytes() == PDF
    assert await _count(db, "outbox") == 1


@pytest.mark.anyio
async def test_prefer_overrides_the_configured_order(db: Database, tmp_path: Path) -> None:
    """@spec CACHE-10: ``prefer`` names a source or a class of CACHE-FR-1."""
    harness = _harness(db, tmp_path, _location("arxiv"), _location("core"))

    result = await harness.cache.fetch(DOI, prefer=["core"])

    assert result.source == "core"


@pytest.mark.anyio
async def test_prefer_wins_over_the_kind_of_location(db: Database, tmp_path: Path) -> None:
    """@spec CACHE-10: a preferred landing page comes before the PDF of another source."""
    locations = [_location("arxiv"), _location("core", "landing")]
    harness = _harness(db, tmp_path, *locations, pdf=False)

    result = await harness.cache.fetch(DOI, prefer=["core"])

    assert (result.source, result.kind) == ("core", "html")
    assert harness.upstream.requests == [locations[1].url]


@pytest.mark.anyio
async def test_without_prefer_a_landing_page_is_the_last_resort(
    db: Database, tmp_path: Path
) -> None:
    """@spec CACHE-10: the default order takes a file of a later source first."""
    harness = _harness(db, tmp_path, _location("arxiv", "landing"), _location("core"))

    assert (await harness.cache.fetch(DOI)).source == "core"


@pytest.mark.anyio
async def test_pdf_without_extra_is_unconfigured_before_download(
    db: Database, tmp_path: Path
) -> None:
    """@spec CACHE-10: no request, no record, and the install command."""
    harness = _harness(db, tmp_path, _location("arxiv"), pdf=False)

    with pytest.raises(ToolError) as caught:
        await harness.cache.fetch(DOI)

    assert caught.value.code is ErrorCode.UNCONFIGURED
    assert "research-mcp[pdf]" in caught.value.message
    assert harness.upstream.requests == []
    await _nothing_stored(db)


@pytest.mark.anyio
async def test_pdf_found_after_download_leaves_no_file(db: Database, tmp_path: Path) -> None:
    """@spec CACHE-10: a PDF behind a page URL is refused and removed."""
    location = _location("arxiv", "html")
    harness = _harness(db, tmp_path, location, pdf=False)
    harness.upstream.responses[location.url] = (200, "application/pdf", PDF)

    with pytest.raises(ToolError) as caught:
        await harness.cache.fetch(DOI)

    assert caught.value.code is ErrorCode.UNCONFIGURED
    assert harness.files() == []
    await _nothing_stored(db)


@pytest.mark.anyio
@pytest.mark.parametrize("shared", [True, False])
async def test_refused_pdf_is_kept_only_while_a_document_uses_the_file(
    db: Database, tmp_path: Path, shared: bool
) -> None:
    """@spec CACHE-10: a file row without a storage path does not use the file."""
    await _harness(db, tmp_path).cache.fetch("https://anywhere.test/paper.pdf")
    harness = _harness(db, tmp_path, pdf=False)
    [stored] = harness.files()
    if not shared:
        # As a purge leaves it: the row stays, the file is gone.
        stored.unlink()
        async with db.write() as conn:
            await conn.execute("UPDATE files SET storage_path = NULL")
    harness.upstream.responses[PAGE] = (200, "application/pdf", PDF)

    with pytest.raises(ToolError) as caught:
        await harness.cache.fetch(PAGE)

    assert caught.value.code is ErrorCode.UNCONFIGURED
    assert harness.files() == ([stored] if shared else [])


@pytest.mark.anyio
async def test_cached_work_returns_existing_and_discarded_work_refetches_from_recipe(
    db: Database, tmp_path: Path
) -> None:
    """@spec CACHE-12: reuse in a live state; a new document from the recipe after a discard."""
    location = _location("europe_pmc").model_copy(update={"version": "acceptedVersion"})
    harness = _harness(db, tmp_path, location)
    first = await harness.cache.fetch(DOI)

    again = await harness.cache.fetch(f"doi:{DOI}", pin=True)

    assert (again.doc_id, again.reused, again.state) == (first.doc_id, True, "pinned")
    assert len(harness.upstream.requests) == 1 and len(harness.works.calls) == 1

    await harness.lifecycle.transition(
        first.doc_id, Event.DISCARD, decided_by="owner", channel="ui"
    )
    # A better location is known now, but the recipe says where the document came from.
    harness.works.locations.insert(0, _location("arxiv"))

    refetched = await harness.cache.fetch(DOI)

    assert refetched.doc_id != first.doc_id
    assert (refetched.work_id, refetched.reused) == (first.work_id, False)
    assert (refetched.source, refetched.state) == ("europe_pmc", "cached")
    assert harness.upstream.requests == [location.url] * 2
    assert len(harness.works.calls) == 1
    for doc_id in (first.doc_id, refetched.doc_id):
        [file] = await DocumentsRepo(db).files(doc_id)
        assert file.version_label == "acceptedVersion"


@pytest.mark.anyio
async def test_recipe_without_version_still_refetches(db: Database, tmp_path: Path) -> None:
    """@spec CACHE-12: the recipe of LLD-cache-v2 5.2 names no kind or version."""
    harness = _harness(db, tmp_path, _location("arxiv"))
    first = await harness.cache.fetch(DOI)
    await harness.lifecycle.transition(
        first.doc_id, Event.DISCARD, decided_by="owner", channel="ui"
    )
    recipe = {"identifier": f"doi:{DOI}", "url": _location("arxiv").url, "source": "arxiv"}
    async with db.write() as conn:
        await conn.execute("UPDATE documents SET fetch_recipe_json = ?", (json.dumps(recipe),))

    refetched = await harness.cache.fetch(DOI)

    assert (refetched.reused, refetched.source) == (False, "arxiv")


@pytest.mark.anyio
async def test_work_in_a_pinning_collection_starts_pinned(db: Database, tmp_path: Path) -> None:
    """@spec CACHE-12: the new document of a held work is pinned."""
    harness = _harness(db, tmp_path, _location("arxiv"))
    first = await harness.cache.fetch(DOI)
    await harness.lifecycle.transition(
        first.doc_id, Event.DISCARD, decided_by="owner", channel="ui"
    )
    assert first.work_id is not None
    async with db.write() as conn:
        collections = CollectionsRepo(db)
        await collections.create(conn, "keep", pin_members=True, now=NOW)
        await collections.add(conn, "keep", first.work_id, now=NOW)

    result = await harness.cache.fetch(DOI)

    assert (result.state, result.expires_at) == ("pinned", None)


async def _fetch_together(harness: Harness, *values: str) -> list[Any]:
    found: list[Any] = []

    async def fetch(value: str) -> None:
        found.append(await harness.cache.fetch(value))

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            for value in values:
                tasks.start_soon(fetch, value)
    return found


async def _one_document(db: Database, results: list[Any]) -> None:
    assert len({r.doc_id for r in results}) == 1
    assert sorted(r.reused for r in results) == [False, True]
    assert await _count(db, "documents") == 1
    events = [json.loads(row[0]) for row in await _rows(db, "SELECT payload_json FROM outbox")]
    assert [(e["from_state"], e["doc_id"]) for e in events] == [(NO_STATE, results[0].doc_id)]


@pytest.mark.anyio
async def test_simultaneous_fetches_of_one_identifier_download_once(
    db: Database, tmp_path: Path
) -> None:
    """@spec CACHE-12: the second fetch waits and finds the document of the first."""
    harness = _harness(db, tmp_path, _location("arxiv"))

    results = await _fetch_together(harness, DOI, f"https://doi.org/{DOI}")

    await _one_document(db, results)
    assert len(harness.upstream.requests) == 1


@pytest.mark.anyio
async def test_simultaneous_fetches_of_one_work_produce_one_document(
    db: Database, tmp_path: Path
) -> None:
    """@spec CACHE-12: two identifiers of one work, both past the lookup before a recording."""
    harness = _harness(db, tmp_path, _location("arxiv"))
    harness.works.ids = [Identifier("doi", DOI), Identifier("arxiv", ARXIV)]
    arrived: list[None] = []
    both = anyio.Event()

    async def meet() -> None:
        arrived.append(None)
        if len(arrived) == 2:
            both.set()
        await both.wait()

    harness.resolver.during = meet

    results = await _fetch_together(harness, DOI, ARXIV)

    assert len(harness.upstream.requests) == 2
    await _one_document(db, results)


@pytest.mark.anyio
async def test_caller_url_is_downloaded_from_any_public_host(db: Database, tmp_path: Path) -> None:
    """@spec CACHE-11: an https URL without an identifier needs no lookup."""
    harness = _harness(db, tmp_path)

    result = await harness.cache.fetch(PAGE)

    assert (result.source, result.kind) == ("caller", "html")
    assert harness.works.calls == []
    assert (await harness.cache.fetch(f"url:{PAGE}")).reused


@pytest.mark.anyio
@pytest.mark.parametrize("appears_during_download", [False, True])
async def test_caller_url_keeps_the_metadata_of_a_known_work(
    db: Database, tmp_path: Path, appears_during_download: bool
) -> None:
    """@spec CACHE-10: the document joins the work and the work stays as it is."""
    harness = _harness(db, tmp_path)
    work_ids: list[str] = []

    async def store() -> None:
        work_ids.append(await _store_article(db))

    if appears_during_download:
        harness.resolver.during = store
    else:
        await store()

    result = await harness.cache.fetch(PAGE)

    assert [result.work_id] == work_ids
    assert result.title.content == "A Study of Things"
    row = await WorksRepo(db).get(work_ids[0])
    assert row is not None
    assert (row.title_key, row.work_type, row.year) == ("study things", "article", 2024)
    assert json.loads(row.csl_json)["title"] == "A Study of Things"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "value",
    [
        "/etc/passwd",
        "~/paper.pdf",
        "file:///etc/passwd",
        "http://anywhere.test/page",
        "http://arxiv.org/abs/2401.00001",
        "arxiv:http://arxiv.org/abs/2401.00001",
    ],
)
async def test_paths_and_other_schemes_are_invalid(
    db: Database, tmp_path: Path, value: str
) -> None:
    """@spec CACHE-11: nothing is looked up or downloaded."""
    harness = _harness(db, tmp_path)

    with pytest.raises(ToolError) as caught:
        await harness.cache.fetch(value)

    assert caught.value.code is ErrorCode.INVALID_ARGUMENT
    assert harness.works.calls == [] and harness.upstream.requests == []


@pytest.mark.anyio
async def test_a_location_outside_its_source_hosts_is_blocked(db: Database, tmp_path: Path) -> None:
    """@spec CACHE-10: the host policy of the location's source applies."""
    location = OaLocation(url="https://evil.test/a.pdf", source="arxiv", kind="pdf")
    harness = _harness(db, tmp_path, location)

    with pytest.raises(ToolError) as caught:
        await harness.cache.fetch(DOI)

    assert caught.value.code is ErrorCode.BLOCKED_BY_POLICY
    assert harness.upstream.requests == []
    await _nothing_stored(db)
