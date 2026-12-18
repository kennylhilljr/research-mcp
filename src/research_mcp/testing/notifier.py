"""A fake ``NotifierPort`` for tests: it records every argv and runs no process.

``installed`` names the tools ``which`` finds; ``codes`` maps a tool name to the exit code
its runs return (0 when absent), so a test can make ``terminal-notifier`` fail and see the
``osascript`` fallback (LLD-health-v3 5.8).
"""

from collections.abc import Iterable, Mapping, Sequence
from pathlib import PurePath


class FakeNotifier:
    def __init__(
        self,
        installed: Iterable[str] = ("terminal-notifier", "osascript"),
        codes: Mapping[str, int] | None = None,
    ) -> None:
        self.installed = set(installed)
        self.codes = dict(codes or {})
        self.runs: list[list[str]] = []

    def which(self, name: str) -> str | None:
        return f"/opt/fake/bin/{name}" if name in self.installed else None

    async def run(self, argv: Sequence[str]) -> int:
        self.runs.append(list(argv))
        return self.codes.get(PurePath(argv[0]).name, 0)

    def tools(self) -> list[str]:
        """The tool name of each run, in order."""
        return [PurePath(argv[0]).name for argv in self.runs]
