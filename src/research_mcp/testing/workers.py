"""A fake ``WorkerRunner`` for tests: it starts no process."""

import json
from collections.abc import Callable, Mapping
from typing import Any

from pydantic_core import to_jsonable_python

from research_mcp.platform.workers import WorkerRunner, check_task, extract_failed, resolve_task


class FakeWorkerRunner(WorkerRunner):
    """Runs tasks in process, or fails every call when ``failure`` names a reason.

    ``tasks`` replaces the real function for a task name. Input and result make the same
    JSON round trip as with a real child, and a task that raises fails as a crash does.
    """

    def __init__(
        self,
        *,
        tasks: Mapping[str, Callable[..., Any]] | None = None,
        failure: str | None = None,
    ) -> None:
        super().__init__()
        self.tasks = dict(tasks or {})
        self.failure = failure
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def run(self, task: str, payload: Mapping[str, Any]) -> Any:
        check_task(task)
        request: dict[str, Any] = json.loads(json.dumps(dict(payload)))
        self.calls.append((task, request))
        if self.failure is not None:
            raise extract_failed()
        try:
            function = self.tasks.get(task) or resolve_task(task)
            return json.loads(json.dumps(function(**request), default=to_jsonable_python))
        except Exception:  # noqa: BLE001 (a child turns any task error into this)
            raise extract_failed() from None
