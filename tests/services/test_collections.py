"""Collections and collection pins (LLD-cache-v2 5.9) against the real ``cache.db`` schema."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.platform.stores import CACHE_MIGRATIONS, Database, Migrator
from research_mcp.services.cache import DocumentRow, DocumentsRepo, DocumentState, FileRow
from research_mcp.services.lifecycle import (
    CollectionActionResult,
    CollectionList,
    CollectionsRepo,
    CollectionView,
    LifecycleService,
)
from research_mcp.settings import CacheSettings
from research_mcp.testing.clock import FakeClock

NOW = datetime(2026, 12, 25, 9, tzinfo=UTC)
FRESH = NOW + timedelta(days=120)
OLD = NOW + timedelta(days=50)


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(tmp_path / "cache.db")
    await database.open(Migrator(CACHE_MIGRATIONS))
    async with database.write() as conn:
        for work_id in ("work-1", "work-2"):
            await conn.execute(
                "INSERT INTO works (work_id, work_type, title, title_key, csl_json, created_at, "
                "updated_at) VALUES (?, 'article', ?, 't', '{}', ?, ?)",
                (work_id, f"Title of {work_id}", NOW.isoformat(), NOW.isoformat()),
            )
        await conn.execute(
            "INSERT INTO identifiers (scheme, value, raw, work_id, source, first_seen_at) "
            "VALUES ('doi', '10.1234/abc', '10.1234/abc', 'work-2', 'crossref', ?)",
            (NOW.isoformat(),),
        )
    yield database
    await database.close()


def lifecycle(db: Database, *, enabled: bool = True) -> LifecycleService:
    settings = CacheSettings(collections_enabled=enabled)
    return LifecycleService(db, clock=FakeClock(NOW), settings=settings)


async def store(db: Database, doc_id: str, work_id: str, state: DocumentState = "cached") -> None:
    document = DocumentRow(
        doc_id=doc_id,
        work_id=work_id,
        kind="pdf",
        source="arxiv",
        state=state,
        cached_at=NOW - timedelta(days=1),
        expires_at=OLD if state == "cached" else None,
        archive_path="/drive/a.pdf" if state == "archived" else None,
        fetch_recipe_json="{}",
    )
    file = FileRow(
        file_id=f"file-{doc_id}",
        doc_id=doc_id,
        sha256="a" * 64,
        size_bytes=1,
        media_type="application/pdf",
        fetched_at=NOW,
    )
    async with db.write() as conn:
        await DocumentsRepo(db).insert(conn, document, file)


async def state_of(db: Database, doc_id: str) -> tuple[str, datetime | None]:
    found = await DocumentsRepo(db).get(doc_id)
    assert found is not None
    return found.state, found.expires_at


async def test_create_add_remove_list_show_and_pinning_collections(db: Database) -> None:
    """@spec CACHE-45: the five actions; only a pinning collection pins and unpins."""
    service = lifecycle(db)
    await store(db, "doc-1", "work-1")
    await store(db, "doc-2", "work-2")
    await store(db, "doc-3", "work-2", "kept")
    await store(db, "doc-4", "work-2", "expiring")
    await store(db, "doc-5", "work-2", "archived")

    created = await service.collections("create", "plain")
    assert created == CollectionActionResult(name="plain", pin_members=False, results=[])
    # ``pin_members`` is fixed at creation: ``add`` does not honor it.
    added = await service.collections("add", "plain", ["work-1", "nope", "???"], pin_members=True)
    assert isinstance(added, CollectionActionResult)
    assert [(r.id, r.ok, r.work_id, r.code) for r in added.results] == [
        ("work-1", True, "work-1", None),
        ("nope", False, None, ErrorCode.INVALID_ARGUMENT),
        ("???", False, None, ErrorCode.INVALID_ARGUMENT),
    ]
    assert not added.pin_members
    assert await state_of(db, "doc-1") == ("cached", OLD)

    pinning = await service.collections(
        "create", "thesis", ["doi:10.1234/ABC", "doi:10.9999/none"], pin_members=True
    )
    assert isinstance(pinning, CollectionActionResult)
    assert [(r.ok, r.work_id, r.code) for r in pinning.results] == [
        (True, "work-2", None),
        (False, None, ErrorCode.NOT_FOUND),
    ]
    for doc_id in ("doc-2", "doc-3", "doc-4"):
        assert await state_of(db, doc_id) == ("pinned", None)
    assert (await state_of(db, "doc-5"))[0] == "archived"
    (held,) = await service.set_pin(["doc-2"], False, decided_by="owner", channel="ui")
    assert (held.state, held.kept_by_collection) == ("pinned", True)

    await service.collections("add", "thesis", ["work-1"])
    assert await state_of(db, "doc-1") == ("pinned", None)
    assert await CollectionsRepo(db).members("thesis") == ["work-2", "work-1"]

    listed = await service.collections("list")
    assert isinstance(listed, CollectionList)
    assert [(c.name, c.pin_members, c.size) for c in listed.collections] == [
        ("plain", False, 1),
        ("thesis", True, 2),
    ]
    shown = await service.collections("show", "thesis")
    assert isinstance(shown, CollectionView)
    assert [(m.work_id, m.title.content) for m in shown.members] == [
        ("work-2", "Title of work-2"),
        ("work-1", "Title of work-1"),
    ]

    # Leaving a collection that does not pin changes no document.
    await service.collections("remove", "plain", ["work-1"])
    assert await state_of(db, "doc-1") == ("pinned", None)

    # A second pinning collection holds the work, so leaving the first changes nothing.
    await service.collections("create", "second", ["work-2"], pin_members=True)
    await service.collections("remove", "thesis", ["work-2"])
    assert await state_of(db, "doc-2") == ("pinned", None)
    removed = await service.collections("remove", "second", ["work-2", "work-1"])
    assert isinstance(removed, CollectionActionResult)
    assert [(r.ok, r.code) for r in removed.results] == [
        (True, None),
        (False, ErrorCode.NOT_FOUND),
    ]
    for doc_id in ("doc-2", "doc-3", "doc-4"):
        assert await state_of(db, doc_id) == ("cached", FRESH)
    assert await CollectionsRepo(db).members("thesis") == ["work-1"]


async def test_direct_pin_survives_collection_removal(db: Database) -> None:
    """@spec CACHE-45: a document pinned directly stays pinned when its collection lets go."""
    service = lifecycle(db)
    await store(db, "doc-1", "work-1")
    await store(db, "doc-2", "work-1")
    await service.collections("create", "thesis", ["work-1"], pin_members=True)
    await service.set_pin(["doc-1"], True, decided_by="owner", channel="ui")

    await service.collections("remove", "thesis", ["work-1"])

    assert await state_of(db, "doc-1") == ("pinned", None)
    assert await state_of(db, "doc-2") == ("cached", FRESH)


@pytest.mark.parametrize(
    ("action", "name", "ids", "code"),
    [
        ("show", "nope", [], ErrorCode.NOT_FOUND),
        ("add", "nope", ["work-1"], ErrorCode.NOT_FOUND),
        ("remove", "nope", ["work-1"], ErrorCode.NOT_FOUND),
        ("create", "taken", [], ErrorCode.INVALID_ARGUMENT),
        ("create", None, [], ErrorCode.INVALID_ARGUMENT),
        ("create", " ", [], ErrorCode.INVALID_ARGUMENT),
        ("create", "x" * 201, [], ErrorCode.INVALID_ARGUMENT),
        ("create", "big", ["work-1"] * 201, ErrorCode.INVALID_ARGUMENT),
        ("drop", "taken", [], ErrorCode.INVALID_ARGUMENT),
    ],
)
async def test_collection_arguments_are_rejected(
    db: Database, action: str, name: str | None, ids: list[str], code: ErrorCode
) -> None:
    """@spec CACHE-45: an unknown collection or a bad argument fails the call."""
    service = lifecycle(db)
    await service.collections("create", "taken")

    with pytest.raises(ToolError) as caught:
        await service.collections(action, name, ids)

    assert caught.value.code is code


@pytest.mark.parametrize("action", ["create", "add", "remove", "list", "show"])
async def test_collections_off_is_disabled(db: Database, action: str) -> None:
    """@spec CACHE-45: ``cache.collections_enabled = false`` disables every action."""
    with pytest.raises(ToolError) as caught:
        await lifecycle(db, enabled=False).collections(action, "thesis")

    assert caught.value.code is ErrorCode.DISABLED
