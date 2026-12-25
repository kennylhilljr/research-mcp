"""The limited worker subprocess runner (LLD-platform-v4 5.5; LLD-cache-v2 5.13).

The task modules under ``services/`` do not exist yet, so most tests start a real child
that registers a stand-in ``research_mcp.services.chunking`` and then runs the real child
entry point, ``workers.main``.
"""

from __future__ import annotations

import logging
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import psutil
import pytest

from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.platform.workers import TASKS, WorkerRunner
from research_mcp.testing.workers import FakeWorkerRunner

SECRET_TEXT = "private-document-text"

CHILD = """
import dataclasses, os, sys, time, types

@dataclasses.dataclass
class Vector:
    values: list

def chunk(mode="echo", **kwargs):
    if mode == "echo":
        print("a library writing to stdout")
        os.write(1, b"native noise")
        return kwargs
    if mode == "raise":
        raise ValueError(kwargs["text"])
    if mode == "exit":
        os._exit(3)
    if mode == "sleep":
        time.sleep(60)
    if mode == "spin":
        while True:
            pass
    if mode == "big":
        return "x" * 100_000
    if mode == "nonfinite":
        value = float(kwargs["value"])
        return Vector([value]) if kwargs["model"] else [value]
    if mode == "env":
        return sorted(os.environ)
    if mode == "gate":
        folder = kwargs["folder"]
        open(os.path.join(folder, f"started-{os.getpid()}"), "w").close()
        while not os.path.exists(os.path.join(folder, "go")):
            time.sleep(0.01)
        return "released"

module = types.ModuleType("research_mcp.services.chunking")
module.chunk = chunk
sys.modules[module.__name__] = module

from research_mcp.platform import workers

raise SystemExit(workers.main())
"""


class Sampler:
    """Records the child pids it is asked about and reports a fixed resident size."""

    def __init__(self, rss: int = 0) -> None:
        self.rss = rss
        self.pids: set[int] = set()

    def __call__(self, pid: int) -> int:
        self.pids.add(pid)
        return self.rss


def _runner(**limits: Any) -> WorkerRunner:
    return WorkerRunner(command=(sys.executable, "-c", textwrap.dedent(CHILD)), **limits)


async def _until(condition: Callable[[], bool]) -> None:
    with anyio.fail_after(30):
        while not condition():  # noqa: ASYNC110 (the condition is in another process)
            await anyio.sleep(0.01)


async def _failure(
    runner: WorkerRunner, caplog: pytest.LogCaptureFixture, payload: dict[str, Any]
) -> str:
    """Run a chunk task that must fail and return the reason code from the log."""
    caplog.set_level(logging.WARNING, logger="research_mcp.platform.workers")
    with anyio.fail_after(30), pytest.raises(ToolError) as raised:
        await runner.run("chunk", payload)
    assert raised.value.code is ErrorCode.EXTRACT_FAILED
    assert raised.value.__cause__ is None
    [record] = [r for r in caplog.records if r.name == "research_mcp.platform.workers"]
    assert record.getMessage() == "worker.failed"
    assert vars(record)["operation"] == "chunk"
    assert SECRET_TEXT not in str(vars(record)) + str(raised.value)
    reason: str = vars(record)["reason"]
    return reason


async def test_normal_result() -> None:
    """@spec CACHE-14: a task's result comes back, even if a library writes to stdout."""
    payload = {"text": "héllo \ud800", "pages": [1, 2]}

    assert await _runner().run("chunk", payload) == payload


@pytest.mark.parametrize(
    ("mode", "reason"), [("raise", "crash"), ("exit", "crash")], ids=["exception", "exit"]
)
async def test_crash(mode: str, reason: str, caplog: pytest.LogCaptureFixture) -> None:
    """@spec CACHE-14: a crashing parser ends only its task, and no text reaches the log."""
    runner = _runner()

    assert await _failure(runner, caplog, {"mode": mode, "text": SECRET_TEXT}) == reason
    assert await runner.run("chunk", {"text": "next"}) == {"text": "next"}


async def test_hang_is_killed_at_the_wall_clock(caplog: pytest.LogCaptureFixture) -> None:
    """@spec CACHE-14: a hanging parser is killed and reaped at the wall clock limit."""
    sampler = Sampler()
    runner = _runner(wall_seconds=1.0, sample_seconds=0.05, sampler=sampler)

    assert await _failure(runner, caplog, {"mode": "sleep"}) == "timeout"
    assert [pid for pid in sampler.pids if psutil.pid_exists(pid)] == []


async def test_cpu_limit(caplog: pytest.LogCaptureFixture) -> None:
    """@spec CACHE-14: the child limits its own CPU time."""
    assert await _failure(_runner(cpu_seconds=1), caplog, {"mode": "spin"}) == "cpu_limit"


async def test_too_much_memory(caplog: pytest.LogCaptureFixture) -> None:
    """@spec CACHE-14: a child sampled above the memory limit is killed and reaped."""
    sampler = Sampler(rss=2 * 1024**3 + 1)
    runner = _runner(sampler=sampler)

    assert await _failure(runner, caplog, {"mode": "sleep"}) == "memory_limit"
    assert sampler.pids
    assert [pid for pid in sampler.pids if psutil.pid_exists(pid)] == []


async def test_sampler_failure_fails_closed(caplog: pytest.LogCaptureFixture) -> None:
    """@spec CACHE-14: a child whose memory cannot be read does not keep running."""

    def denied(pid: int) -> int:
        raise psutil.AccessDenied(pid)

    assert await _failure(_runner(sampler=denied), caplog, {"mode": "sleep"}) == "sampler_failed"


async def test_output_is_bounded(caplog: pytest.LogCaptureFixture) -> None:
    """@spec CACHE-14: a child writing more than the output limit is stopped."""
    runner = _runner(max_output_bytes=1000)

    assert await _failure(runner, caplog, {"mode": "big"}) == "output_too_large"


@pytest.mark.parametrize("output", ["", "not json", "[1]", '{"other": 1}'])
async def test_invalid_output(output: str, caplog: pytest.LogCaptureFixture) -> None:
    """@spec CACHE-14: output that is not a task result is a failure."""
    runner = WorkerRunner(command=(sys.executable, "-c", f"print({output!r}, end='')"))

    assert await _failure(runner, caplog, {}) == "invalid_output"


@pytest.mark.parametrize(
    "output",
    ['{"result":[NaN]}', '{"result":Infinity}', '{"result":{"a":-Infinity}}', '{"result":1e999}'],
    ids=["nan", "infinity", "negative-infinity", "overflow"],
)
async def test_non_finite_output_is_invalid(output: str, caplog: pytest.LogCaptureFixture) -> None:
    """@spec CACHE-14: a number that strict JSON cannot hold is not a result."""
    runner = WorkerRunner(command=(sys.executable, "-c", f"print({output!r}, end='')"))

    assert await _failure(runner, caplog, {}) == "invalid_output"


@pytest.mark.parametrize("model", [False, True], ids=["list", "dataclass"])
@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
async def test_child_does_not_write_non_finite_numbers(
    value: str, model: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """@spec CACHE-14: a task returning a non-finite number fails in the child."""
    payload = {"mode": "nonfinite", "value": value, "model": model}

    assert await _failure(_runner(), caplog, payload) == "crash"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
async def test_fake_rejects_non_finite_results(value: float) -> None:
    """@spec CACHE-14: the fake refuses the results a real child cannot send."""
    fake = FakeWorkerRunner(tasks={"embed": lambda: [value]})

    with pytest.raises(ToolError) as raised:
        await fake.run("embed", {})
    assert raised.value.code is ErrorCode.EXTRACT_FAILED


async def test_child_that_cannot_start(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """@spec CACHE-14: a failure to start the child is an extraction failure."""
    runner = WorkerRunner(command=(str(tmp_path / "missing"),))

    assert await _failure(runner, caplog, {}) == "spawn_failed"


async def test_large_input_to_a_child_that_never_reads_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """@spec CACHE-14: a child that exits without reading its input does not hang the caller."""
    runner = WorkerRunner(command=(sys.executable, "-c", "raise SystemExit(1)"))

    assert await _failure(runner, caplog, {"text": "x" * 5_000_000}) == "crash"


async def test_child_environment_has_no_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """@spec CACHE-14: the child gets an allowlisted environment only."""
    monkeypatch.setenv("BRAVE_API_KEY", "not-a-real-key")

    names = await _runner().run("chunk", {"mode": "env"})

    assert "BRAVE_API_KEY" not in names


async def test_at_most_two_run_at_once(tmp_path: Path) -> None:
    """@spec CACHE-14: a third task waits for one of the two slots."""
    runner = _runner()
    results: list[str] = []

    async def run() -> None:
        results.append(await runner.run("chunk", {"mode": "gate", "folder": str(tmp_path)}))

    def started() -> int:
        return len(list(tmp_path.glob("started-*")))

    async with anyio.create_task_group() as group:
        for _ in range(3):
            group.start_soon(run)
        await _until(lambda: started() == 2)
        await anyio.sleep(0.5)
        assert started() == 2
        (tmp_path / "go").touch()

    assert results == ["released"] * 3
    assert started() == 3


async def test_a_queued_call_is_not_serialized(tmp_path: Path) -> None:
    """@spec CACHE-14: a call waiting for a slot holds no encoded copy of its input."""
    runner = _runner()
    serialized: list[bool] = []
    results: list[Any] = []

    class Document(dict[str, str]):
        def items(self) -> Any:  # the JSON encoder reads a dict subclass through this
            serialized.append(True)
            return super().items()

    async def run(payload: dict[str, Any]) -> None:
        results.append(await runner.run("chunk", payload))

    gate = {"mode": "gate", "folder": str(tmp_path)}
    async with anyio.create_task_group() as group:
        group.start_soon(run, gate)
        group.start_soon(run, gate)
        await _until(lambda: len(list(tmp_path.glob("started-*"))) == 2)
        group.start_soon(run, {"document": Document(text="queued")})
        await anyio.sleep(0.5)
        assert serialized == []
        (tmp_path / "go").touch()

    assert serialized
    assert {"document": {"text": "queued"}} in results


async def test_cancelling_the_caller_kills_and_reaps_the_child() -> None:
    """@spec CACHE-14: cancellation leaves no child behind and frees its slot."""
    sampler = Sampler()
    runner = _runner(max_concurrent=1, sample_seconds=0.05, sampler=sampler)

    async with anyio.create_task_group() as group:
        group.start_soon(runner.run, "chunk", {"mode": "sleep"})
        await _until(lambda: bool(sampler.pids))
        group.cancel_scope.cancel()

    assert [pid for pid in sampler.pids if psutil.pid_exists(pid)] == []
    with anyio.fail_after(30):
        assert await runner.run("chunk", {}) == {}


async def test_unknown_task_is_refused() -> None:
    """@spec CACHE-14: only the four listed tasks run."""
    assert set(TASKS) == {"extract_pdf", "extract_html", "chunk", "embed"}
    with pytest.raises(ValueError, match="Unknown worker task"):
        await _runner().run("os.system", {})
    with pytest.raises(ValueError, match="Unknown worker task"):
        await FakeWorkerRunner().run("os.system", {})


async def test_default_command_runs_the_module(caplog: pytest.LogCaptureFixture) -> None:
    """@spec CACHE-14: the runner starts this module, and a task that cannot run is a crash."""
    runner = WorkerRunner()

    assert runner.command == (sys.executable, "-m", "research_mcp.platform.workers")
    assert await _failure(runner, caplog, {"no_such_argument": 1}) == "crash"


async def test_fake_runs_the_task_in_process() -> None:
    """@spec CACHE-14: the fake round-trips input and result through JSON."""
    fake = FakeWorkerRunner(tasks={"chunk": lambda text: (text, 1)})

    assert await fake.run("chunk", {"text": "a"}) == ["a", 1]
    assert fake.calls == [("chunk", {"text": "a"})]


async def test_fake_raises_a_chosen_failure() -> None:
    """@spec CACHE-14: the fake fails as the runner does, by choice or when the task raises."""

    def broken() -> None:
        raise RuntimeError(SECRET_TEXT)

    for fake, task in (
        (FakeWorkerRunner(failure="timeout"), "embed"),
        (FakeWorkerRunner(tasks={"chunk": broken}), "chunk"),
    ):
        with pytest.raises(ToolError) as raised:
            await fake.run(task, {})
        assert raised.value.code is ErrorCode.EXTRACT_FAILED
        assert SECRET_TEXT not in str(raised.value)
