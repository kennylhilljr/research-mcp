"""Fakes for the archive ports: they ask no File Provider and start no process."""

from collections.abc import Iterable, Mapping
from pathlib import Path


class FakeFileProvider:
    """Answers ``uploaded[path]``; a path that is not listed is unknown (None)."""

    def __init__(self, uploaded: Mapping[Path, bool | None] | None = None) -> None:
        self.uploaded = dict(uploaded or {})
        self.calls: list[Path] = []

    def is_uploaded(self, path: Path) -> bool | None:
        self.calls.append(path)
        return self.uploaded.get(path)


class FakeProcessProbe:
    """``processes`` names the processes that are running."""

    def __init__(self, processes: Iterable[str] = ()) -> None:
        self.processes = set(processes)
        self.calls: list[str] = []

    def running(self, name: str) -> bool:
        self.calls.append(name)
        return name in self.processes
