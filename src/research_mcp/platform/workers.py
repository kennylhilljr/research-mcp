"""CPU-heavy tasks, each in its own limited subprocess (LLD-platform-v4 5.5; LLD-cache-v2 5.13).

The parent runs ``python -m research_mcp.platform.workers <task>`` and writes
``{"cpu_seconds": n, "input": {...}}`` on stdin. The child calls the task function with
``input`` as keyword arguments and writes ``{"result": ...}`` on stdout. Document text may
be in either, so the child's stderr is discarded and only a reason code is ever logged.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import logging
import math
import os
import resource
import signal
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import anyio
import psutil
from anyio.abc import ByteReceiveStream, ByteSendStream, Process
from pydantic_core import to_jsonable_python

from research_mcp.core.context import correlation_id
from research_mcp.core.errors import ErrorCode, ToolError

CPU_SECONDS = 120
WALL_SECONDS = 180.0
MAX_RSS_BYTES = 2 * 1024**3
MAX_CONCURRENT = 2
SAMPLE_SECONDS = 1.0
MAX_OUTPUT_BYTES = 64 * 1024**2
# How long to wait for a killed child's stdout to close.
DRAIN_SECONDS = 5.0
# The reasons a task may report with ``TaskFailed``. Only these reach the log, so a child
# cannot put document text there.
TASK_REASONS = ("page_cap",)

# Task name to module and function. The modules are imported only when a task runs.
TASKS: Mapping[str, tuple[str, str]] = {
    "extract_pdf": ("research_mcp.services.extract", "extract_pdf"),
    "extract_html": ("research_mcp.services.extract", "extract_html"),
    "chunk": ("research_mcp.services.chunking", "chunk"),
    "embed": ("research_mcp.services.embeddings", "embed"),
}
# An allowlist, so no credential in the daemon's environment reaches the child.
CHILD_ENV = ("HOME", "PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE")

Sampler = Callable[[int], int]

_log = logging.getLogger(__name__)


def check_task(task: str) -> None:
    if task not in TASKS:
        raise ValueError("Unknown worker task")


def resolve_task(task: str) -> Callable[..., Any]:
    check_task(task)
    module, name = TASKS[task]
    function: Callable[..., Any] = getattr(importlib.import_module(module), name)
    return function


def extract_failed() -> ToolError:
    return ToolError(
        ErrorCode.EXTRACT_FAILED,
        "The extraction worker failed",
        correlation_id=correlation_id.get() or "",
    )


class TaskFailed(ToolError):
    """``extract_failed`` with a reason code from ``TASK_REASONS`` for the log."""

    def __init__(self, reason: str) -> None:
        failed = extract_failed()
        super().__init__(failed.code, failed.message, correlation_id=failed.correlation_id)
        self.reason = reason


def sample_rss(pid: int) -> int:
    """Resident set size of the process in bytes; 0 once it has exited."""
    try:
        return int(psutil.Process(pid).memory_info().rss)
    except psutil.NoSuchProcess:  # includes ZombieProcess
        return 0


class _Failed(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Run:
    """One child process: feeds it, watches it and collects its bounded output."""

    def __init__(self, process: Process, max_output_bytes: int) -> None:
        self.process = process
        self.max_output_bytes = max_output_bytes
        self.output = bytearray()
        self.reason: str | None = None

    def kill(self, reason: str | None = None) -> None:
        self.reason = self.reason or reason
        if self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.process.kill()

    async def send(self, stream: ByteSendStream, data: bytes) -> None:
        # A child that exits early breaks the pipe; its exit status says why.
        with contextlib.suppress(OSError, anyio.BrokenResourceError, anyio.ClosedResourceError):
            await stream.send(data)
            await stream.aclose()

    async def receive(self, stream: ByteReceiveStream) -> None:
        async for piece in stream:
            if len(self.output) + len(piece) > self.max_output_bytes:
                # Keep reading so the pipe closes, but keep nothing more.
                self.kill("output_too_large")
            else:
                self.output += piece

    async def watch_memory(self, sampler: Sampler, limit: int, interval: float) -> None:
        while self.process.returncode is None:
            try:
                rss = sampler(self.process.pid)
            except (psutil.Error, OSError):
                self.kill("sampler_failed")
                return
            if rss > limit:
                self.kill("memory_limit")
                return
            await anyio.sleep(interval)

    async def reap(self) -> None:
        """Kill the child if it still runs, then collect it."""
        self.kill()
        if self.process.stdout is not None:
            # wait() returns only once the pipe has closed, which needs it read to the end.
            with anyio.move_on_after(DRAIN_SECONDS):
                async for _ in self.process.stdout:
                    pass
        await self.process.aclose()


class WorkerRunner:
    """Runs ``extract_pdf``, ``extract_html``, ``chunk`` and ``embed`` in subprocesses."""

    def __init__(
        self,
        *,
        cpu_seconds: int = CPU_SECONDS,
        wall_seconds: float = WALL_SECONDS,
        max_rss_bytes: int = MAX_RSS_BYTES,
        max_concurrent: int = MAX_CONCURRENT,
        sample_seconds: float = SAMPLE_SECONDS,
        max_output_bytes: int = MAX_OUTPUT_BYTES,
        sampler: Sampler = sample_rss,
        command: Sequence[str] | None = None,
    ) -> None:
        self.cpu_seconds = cpu_seconds
        self.wall_seconds = wall_seconds
        self.max_rss_bytes = max_rss_bytes
        self.sample_seconds = sample_seconds
        self.max_output_bytes = max_output_bytes
        self.sampler = sampler
        self.command = (
            tuple(command)
            if command is not None
            else (sys.executable, "-m", "research_mcp.platform.workers")
        )
        self._slots = anyio.CapacityLimiter(max_concurrent)

    # @spec CACHE-14
    async def run(self, task: str, payload: Mapping[str, Any]) -> Any:
        """Run one task and return its JSON result.

        Raises ``ToolError(EXTRACT_FAILED)`` on a crash, kill, timeout or invalid output,
        and ``ValueError`` for a task that is not listed.
        """
        check_task(task)
        async with self._slots:
            # Encoded only once admitted, so queued calls hold no second copy of a document.
            request = {"cpu_seconds": self.cpu_seconds, "input": dict(payload)}
            data = await anyio.to_thread.run_sync(lambda: json.dumps(request).encode())
            try:
                output = await self._run_child(task, data)
                return await anyio.to_thread.run_sync(_parse_result, output)
            except _Failed as failure:
                _log.warning(
                    "worker.failed",
                    extra={
                        "operation": task,
                        "error_code": ErrorCode.EXTRACT_FAILED.value,
                        "reason": failure.reason,
                    },
                )
                raise extract_failed() from None

    async def _run_child(self, task: str, data: bytes) -> bytearray:
        env = {name: os.environ[name] for name in CHILD_ENV if name in os.environ}
        try:
            # Shielded, so a cancellation cannot lose a child that has already started.
            with anyio.CancelScope(shield=True):
                process = await anyio.open_process(
                    [*self.command, task], stderr=subprocess.DEVNULL, env=env
                )
        except OSError:
            raise _Failed("spawn_failed") from None
        run = _Run(process, self.max_output_bytes)
        timed_out = True
        try:
            assert process.stdin is not None and process.stdout is not None  # noqa: S101
            with anyio.move_on_after(self.wall_seconds):
                async with anyio.create_task_group() as group:
                    group.start_soon(
                        run.watch_memory, self.sampler, self.max_rss_bytes, self.sample_seconds
                    )
                    group.start_soon(run.send, process.stdin, data)
                    await run.receive(process.stdout)
                    await process.wait()
                    group.cancel_scope.cancel()
                timed_out = False
        finally:
            with anyio.CancelScope(shield=True):
                await run.reap()
        if run.reason is not None:
            raise _Failed(run.reason)
        if timed_out:
            raise _Failed("timeout")
        if process.returncode == -signal.SIGXCPU:
            raise _Failed("cpu_limit")
        if process.returncode != 0:
            raise _Failed("crash")
        return run.output


def encode_result(value: Any) -> str:
    """Strict JSON: a non-finite number raises ``ValueError``."""
    return json.dumps(value, default=to_jsonable_python, allow_nan=False)


def _finite(text: str) -> float:
    """Refuse ``NaN``, ``Infinity`` and numbers too large for a float."""
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("Non-finite number")
    return number


def _parse_result(output: bytearray) -> Any:
    try:
        reply = json.loads(output, parse_float=_finite, parse_constant=_finite)
    except (ValueError, RecursionError):
        raise _Failed("invalid_output") from None
    if isinstance(reply, dict) and set(reply) == {"failed"} and reply["failed"] in TASK_REASONS:
        raise _Failed(reply["failed"])
    if not isinstance(reply, dict) or set(reply) != {"result"}:
        raise _Failed("invalid_output")
    return reply["result"]


def _limit_cpu(seconds: int) -> None:
    # The hard limit sits above the soft one: at equal values Linux sends SIGKILL, not
    # SIGXCPU, and the parent could not tell the CPU limit from a crash.
    _, ceiling = resource.getrlimit(resource.RLIMIT_CPU)
    soft, hard = seconds, seconds + 5
    if ceiling != resource.RLIM_INFINITY:
        soft, hard = min(soft, ceiling), min(hard, ceiling)
    resource.setrlimit(resource.RLIMIT_CPU, (soft, hard))


# @spec CACHE-14
def main(argv: Sequence[str] | None = None) -> int:
    """The child: limit CPU time, run one task, write its result."""
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1 or arguments[0] not in TASKS:
        return 2
    # Libraries print to stdout; keep the real one for the result alone.
    reply_fd = os.dup(1)
    null_fd = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null_fd, 1)
    request = json.loads(sys.stdin.buffer.read())
    _limit_cpu(request["cpu_seconds"])
    # Run as ``__main__``, this file is not the module the tasks import ``TaskFailed`` from.
    from research_mcp.platform.workers import TaskFailed

    try:
        reply = encode_result({"result": resolve_task(arguments[0])(**request["input"])})
    except TaskFailed as failure:
        reply = encode_result({"failed": failure.reason})
    with os.fdopen(reply_fd, "wb") as out:
        out.write(reply.encode())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
