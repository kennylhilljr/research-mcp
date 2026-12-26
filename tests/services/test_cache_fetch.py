"""``CacheService.fetch`` for one item (LLD-cache-v2 5.2, steps 1 to 5).

The database, the lifecycle and the downloader are real; the works lookup and the source
policies are fakes, the resolver is a fake and every upstream is an ``httpx.MockTransport``.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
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
from research_mcp.services.cache import CacheService, DocumentsRepo
from research_mcp.services.lifecycle import CollectionsRepo, Event, LifecycleService
from research_mcp.services.works import WorksService
from research_mcp.settings import Settings
from research_mcp.sources.registry import SourceRegistry
from research_mcp.testing.clock import FakeClock

NOW = datetime(2026, 12, 25, 9, tzinfo=UTC)
DOI = "10.1000/one"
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
        self.calls: list[str] = []

    async def get_work(self, id: str) -> tuple[Work, list[Any]]:
        self.calls.append(id)
        await anyio.lowlevel.checkpoint()
        work = Work(
            ids=[Identifier("doi", DOI)],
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
    async def resolve(self, host: str) -> list[str]:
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
    data_dir: Path

    def files(self) -> list[Path]:
        return [p for p in (self.data_dir / "files").rglob("*") if p.is_file()]


def _harness(db: Database, tmp_path: Path, *locations: OaLocation, pdf: bool = True) -> Harness:
    settings = Settings()
    clock = FakeClock(NOW)
    works = FakeWorks(*locations)
    upstream = Upstream()
    data_dir = tmp_path / "data"
    downloader = Downloader(
        Resolver(),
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
    return Harness(cache, lifecycle, works, upstream, data_dir)


async def _count(db: Database, table: str) -> int:
    async with db.read() as conn:
        cursor = await conn.execute(f"SELECT count(*) FROM {table}")  # noqa: S608
        row = await cursor.fetchone()
        await cursor.close()
    assert row is not None
    return int(row[0])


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
async def test_cached_work_returns_existing_and_discarded_work_refetches_from_recipe(
    db: Database, tmp_path: Path
) -> None:
    """@spec CACHE-12: reuse in a live state; a new document from the recipe after a discard."""
    harness = _harness(db, tmp_path, _location("europe_pmc"))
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
    assert harness.upstream.requests == [_location("europe_pmc").url] * 2
    assert len(harness.works.calls) == 1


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


@pytest.mark.anyio
async def test_simultaneous_fetches_of_one_work_produce_one_document(
    db: Database, tmp_path: Path
) -> None:
    """@spec CACHE-12: also under two identifiers of the work."""
    harness = _harness(db, tmp_path, _location("arxiv"))
    for ids in ((DOI, DOI), (DOI, f"https://doi.org/{DOI}")):
        results = []

        async def fetch(value: str, found: list[Any]) -> None:
            found.append(await harness.cache.fetch(value))

        async with anyio.create_task_group() as tasks:
            for value in ids:
                tasks.start_soon(fetch, value, results)
        assert len({r.doc_id for r in results}) == 1
    assert await _count(db, "documents") == 1
    assert len(harness.upstream.requests) == 1


@pytest.mark.anyio
async def test_caller_url_is_downloaded_from_any_public_host(db: Database, tmp_path: Path) -> None:
    """@spec CACHE-11: an https URL without an identifier needs no lookup."""
    harness = _harness(db, tmp_path)

    result = await harness.cache.fetch("https://anywhere.test/page")

    assert (result.source, result.kind) == ("caller", "html")
    assert harness.works.calls == []
    assert (await harness.cache.fetch("url:https://anywhere.test/page")).reused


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
