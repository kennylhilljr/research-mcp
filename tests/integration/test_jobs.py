"""The job service over a real ``state.db`` (LLD-platform-v2 5.5)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import anyio
import pytest

from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.platform.jobs import JobContext, JobKind, JobService
from research_mcp.platform.stores import (
    STATE_MIGRATIONS,
    Database,
    JobRow,
    JobState,
    Migrator,
    StateStore,
)
from research_mcp.services.integrity import IntegrityService
from research_mcp.testing.clock import FakeClock

NOW = datetime(2026, 10, 24, 12, tzinfo=UTC)


async def open_store(path: Path) -> StateStore:
    db = Database(path)
    await db.open(Migrator(STATE_MIGRATIONS))
    return StateStore(db)


async def until(check: Callable[[], Awaitable[bool]], *, limit_s: float = 5.0) -> None:
    """Poll a row in state.db; the store has no change event to wait on."""
    with anyio.fail_after(limit_s):
        while not await check():  # noqa: ASYNC110 - polling persisted state
            await anyio.sleep(0.01)


async def test_submit_status_progress_cancel_persist(tmp_path: Path) -> None:
    """@spec PLAT-74: submit, status, progress and cancel are rows of state.db.jobs."""
    clock = FakeClock(NOW)
    store = await open_store(tmp_path / "state.db")
    go, release = anyio.Event(), anyio.Event()

    async def count(job: JobContext) -> dict[str, int]:
        await go.wait()
        await job.progress(0.5)
        await job.checkpoint("page-2")
        await release.wait()
        return {"n": job.params["n"]}

    async def forever(job: JobContext) -> None:
        await job.progress(0.25)
        await anyio.sleep_forever()

    seen: list[float] = []

    async def on_progress(value: float) -> None:
        seen.append(value)

    async with JobService(store, clock, {"count": count, "forever": forever}) as jobs:
        first = await jobs.submit("count", {"n": 3})
        row = await store.job_get(first)
        assert row is not None and row.kind == "count"
        assert json.loads(row.params_json) == {"n": 3}

        async with anyio.create_task_group() as tasks:
            waited: list[object] = []

            async def wait_first() -> None:
                waited.append(await jobs.wait(first, on_progress=on_progress))

            tasks.start_soon(wait_first)
            await anyio.sleep(0.05)
            go.set()

            async def checkpointed() -> bool:
                found = await store.job_get(first)
                return found is not None and found.cursor == "page-2"

            await until(checkpointed)
            running = await jobs.status(first)
            assert (running.state, running.progress, running.cursor) == ("running", 0.5, "page-2")
            release.set()

        done = waited[0]
        assert done == await jobs.status(first)
        assert (done.state, done.result, done.progress) == ("succeeded", {"n": 3}, 1.0)  # type: ignore[attr-defined]
        assert seen[0] == 0.5 and seen[-1] == 1.0

        second = await jobs.submit("forever", {})

        async def started() -> bool:
            return (await jobs.status(second)).progress == 0.25

        await until(started)
        cancelled = await jobs.cancel(second)
        assert cancelled.state == "cancelled"
        assert [job.job_id for job in await jobs.list("cancelled")] == [second]
        assert (await jobs.cancel(first)).state == "succeeded"  # a final job stays final

        with pytest.raises(ToolError) as unknown:
            await jobs.submit("no_such_kind", {})
        assert unknown.value.code is ErrorCode.INVALID_ARGUMENT
        with pytest.raises(ToolError) as missing:
            await jobs.status("01NOTAJOB")
        assert missing.value.code is ErrorCode.NOT_FOUND
    await store.db.close()

    # Everything above is in state.db, so a new service over a new connection reads it back.
    reopened = await open_store(tmp_path / "state.db")
    async with JobService(reopened, clock) as again:
        assert (await again.status(first)).state == "succeeded"
        assert (await again.status(second)).state == "cancelled"
        assert {job.job_id for job in await again.list()} == {first, second}
    await reopened.db.close()


async def test_failed_job_records_its_code(tmp_path: Path) -> None:
    """@spec PLAT-74: a job that raises ends failed, with a code and no exception text."""
    store = await open_store(tmp_path / "state.db")

    async def broken(job: JobContext) -> None:
        raise RuntimeError("secret-looking detail")

    async def tool_error(job: JobContext) -> None:
        raise ToolError(ErrorCode.UPSTREAM_ERROR, "upstream failed")

    async with JobService(store, FakeClock(NOW), {"broken": broken, "tool": tool_error}) as jobs:
        first = await jobs.wait(await jobs.submit("broken", {}))
        second = await jobs.wait(await jobs.submit("tool", {}))
    assert (first.state, first.error_code, first.result) == ("failed", "internal", None)
    assert (second.state, second.error_code) == ("failed", "upstream_error")
    row = await store.job_get(first.job_id)
    assert row is not None and "secret-looking" not in row.model_dump_json()
    await store.db.close()


@pytest.mark.parametrize(
    "kind",
    [
        JobKind.REBUILD_FTS,
        JobKind.REEMBED_MISSING,
        JobKind.CLEAN_ORPHANS,
        JobKind.BACKUP_STATE,
    ],
)
async def test_maintenance_kinds_need_confirmation(tmp_path: Path, kind: JobKind) -> None:
    """@spec CACHE-47: a maintenance fix job is refused, and leaves no row, unless
    confirmed_by is ui or cli (LLD-cache-v2 4)."""
    store = await open_store(tmp_path / "state.db")
    ran: list[object] = []

    async def fix(job: JobContext) -> None:
        ran.append(job.params["confirmed_by"])

    async with JobService(store, FakeClock(NOW), {kind: fix, "count": fix}) as jobs:
        for params in ({}, {"confirmed_by": "mcp"}, {"confirmed_by": True}, {"confirmed_by": []}):
            with pytest.raises(ToolError) as refused:
                await jobs.submit(kind, params)
            assert refused.value.code is ErrorCode.INVALID_ARGUMENT
        assert await jobs.list() == []
        for who in ("ui", "cli"):
            job = await jobs.wait(await jobs.submit(kind, {"confirmed_by": who}))
            assert job.state == "succeeded"
    assert ran == ["ui", "cli"]
    await store.db.close()


def job_row(job_id: str, kind: str, state: JobState, cursor: str | None = None) -> JobRow:
    """A row as an earlier daemon process left it."""
    return JobRow(
        job_id=job_id,
        kind=kind,
        state=state,
        params_json='{"n": 3}',
        cursor=cursor,
        created_at=NOW,
        updated_at=NOW,
    )


async def test_interrupted_job_resumes_from_its_cursor(tmp_path: Path) -> None:
    """@spec CACHE-13: a job cut off by a restart runs again under the same id with its stored
    params and cursor, and a second resume call does not start it twice."""
    store = await open_store(tmp_path / "state.db")
    started: list[tuple[str, object, str | None]] = []
    release = anyio.Event()

    async def crawl(job: JobContext) -> str:
        started.append((job.job_id, job.params["n"], job.cursor))
        if job.cursor is None:
            await job.checkpoint("page-2")
            await anyio.sleep_forever()
        await release.wait()
        return "done"

    async with JobService(store, FakeClock(NOW)) as jobs:
        jobs.register("crawl", crawl, resumable=True)
        job_id = await jobs.submit("crawl", {"n": 3})

        async def checkpointed() -> bool:
            return (await jobs.status(job_id)).cursor == "page-2"

        await until(checkpointed)
        await jobs.resume_interrupted()  # this service already runs it
    assert (await store.job_get(job_id)).state == "running"  # type: ignore[union-attr]
    await store.db.close()

    reopened = await open_store(tmp_path / "state.db")
    await reopened.job_insert(job_row("queued", "crawl", "pending", "page-7"))
    async with JobService(reopened, FakeClock(NOW)) as again:
        again.register("crawl", crawl, resumable=True)
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(again.resume_interrupted)
            tasks.start_soon(again.resume_interrupted)
        await again.resume_interrupted()
        release.set()
        resumed = await again.wait(job_id)
        queued = await again.wait("queued")
        await again.resume_interrupted()
    assert (resumed.state, resumed.result) == ("succeeded", "done")
    assert queued.state == "succeeded"
    assert sorted(started[1:]) == sorted([(job_id, 3, "page-2"), ("queued", 3, "page-7")])
    await reopened.db.close()


async def test_resume_does_not_start_a_job_being_submitted(tmp_path: Path) -> None:
    """@spec CACHE-13: a resume that runs while jobs are submitted starts none of them twice."""
    store = await open_store(tmp_path / "state.db")
    ran: list[str] = []

    async def crawl(job: JobContext) -> None:
        ran.append(job.job_id)

    async with JobService(store, FakeClock(NOW)) as jobs:
        jobs.register("crawl", crawl, resumable=True)
        ids: list[str] = []

        async def submit() -> None:
            ids.append(await jobs.submit("crawl", {}))

        async with anyio.create_task_group() as tasks:
            for _ in range(10):
                tasks.start_soon(submit)
                tasks.start_soon(jobs.resume_interrupted)
        for job_id in ids:
            await jobs.wait(job_id)
    assert sorted(ran) == sorted(ids)
    await store.db.close()


@pytest.mark.parametrize("state", ["pending", "running"])
async def test_resume_fails_a_job_that_cannot_resume(tmp_path: Path, state: JobState) -> None:
    """@spec CACHE-13: an unfinished job whose kind is not resumable, or has no handler, ends
    failed with code internal instead of staying unfinished."""
    store = await open_store(tmp_path / "state.db")
    ran: list[str] = []

    async def once(job: JobContext) -> None:
        ran.append(job.job_id)

    await store.job_insert(job_row("plain", "once", state))
    await store.job_insert(job_row("unknown", "gone", state))
    async with JobService(store, FakeClock(NOW), {"once": once}) as jobs:
        await jobs.resume_interrupted()
        for job_id in ("plain", "unknown"):
            job = await jobs.status(job_id)
            assert (job.state, job.error_code) == ("failed", "internal")
    assert ran == []
    await store.db.close()


async def test_resume_leaves_finished_jobs_alone(tmp_path: Path) -> None:
    """@spec CACHE-13: succeeded, failed and cancelled jobs are neither restarted nor changed."""
    store = await open_store(tmp_path / "state.db")
    ran: list[str] = []

    async def crawl(job: JobContext) -> None:
        ran.append(job.job_id)

    states: tuple[JobState, ...] = ("succeeded", "failed", "cancelled")
    for state in states:
        await store.job_insert(job_row(state, "crawl", state))
    await store.job_insert(job_row("cancelled-now", "crawl", "running"))
    before = [row for row in await store.job_list() if row.state in states]
    async with JobService(store, FakeClock(NOW)) as jobs:
        jobs.register("crawl", crawl, resumable=True)
        await jobs.cancel("cancelled-now")
        await jobs.resume_interrupted()
    assert ran == []
    assert [row for row in await store.job_list() if row.job_id in states] == before
    cancelled = await store.job_get("cancelled-now")
    assert cancelled is not None and cancelled.state == "cancelled"
    await store.db.close()


async def test_integrity_recheck_resumes_after_a_restart(tmp_path: Path) -> None:
    """@spec CACHE-13: the integrity service registers integrity_recheck as resumable, and the
    restarted job keeps the summary its cursor holds."""
    store = await open_store(tmp_path / "state.db")
    summary = {"after": "w9", "pages": 2, "newly_retracted": ["w1"]}
    await store.job_insert(
        job_row("recheck", JobKind.INTEGRITY_RECHECK, "running", json.dumps(summary))
    )
    async with JobService(store, FakeClock(NOW)) as jobs:
        # With no cache store no page is left, so the registry and settings are never read.
        IntegrityService(cast(Any, None), cast(Any, None), FakeClock(NOW), jobs=jobs)
        await jobs.resume_interrupted()
        job = await jobs.wait("recheck")
    assert (job.state, job.result) == ("succeeded", {"pages": 2, "newly_retracted": ["w1"]})
    await store.db.close()
