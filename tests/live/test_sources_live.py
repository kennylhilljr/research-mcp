"""The opt-in live check against real upstreams (``pytest -m live``; deselected by default).

LLD-sources-v3 5.4 (SRC-25; NFR-9). It drives ``testing.livecheck.run`` exactly as
``research-mcp sources check --live --refresh-fixtures`` does, against free sources that
need no credential, into a temporary copy of the ``tests/sources`` layout, and proves the
refreshed fixtures land in ``_review/`` only while the committed fixtures are untouched.
No Keychain is read: credentials come from an empty ``FakeProvider``, so keyed sources are
reported as skipped. Set ``RESEARCH_MCP_LIVE_IDS`` (comma separated) to choose the sources.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from research_mcp.platform.secrets import FakeProvider
from research_mcp.settings import Settings
from research_mcp.testing import livecheck

pytestmark = pytest.mark.live

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_IDS = ("arxiv", "crossref", "datacite", "europe_pmc")


class LiveSettings(Settings):
    """Defaults plus a contact address for the polite pools; no config file is read."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


def digest_tree(folder: Path) -> dict[str, str]:
    return {
        str(p.relative_to(folder)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(folder.rglob("*"))
        if p.is_file() and "_review" not in p.parts
    }


async def test_live_check_writes_only_under_review(tmp_path: Path) -> None:
    """@spec SRC-25: the live check writes refreshed fixtures to ``_review/`` only."""
    ids = [i for i in os.environ.get("RESEARCH_MCP_LIVE_IDS", "").split(",") if i]
    ids = ids or list(DEFAULT_IDS)
    for sid in ids:
        source = ROOT / "tests" / "sources" / sid
        shutil.copytree(source / "fixtures", tmp_path / "tests" / "sources" / sid / "fixtures")
    before = digest_tree(tmp_path)
    contact = os.environ.get("RESEARCH_MCP_LIVE_CONTACT", "live-check@research-mcp.dev")

    async with livecheck.open_live_check(
        LiveSettings(contact={"email": contact}), FakeProvider({})
    ) as (registry, http):
        results = await livecheck.run(
            registry, http, root=tmp_path, ids=ids, refresh=True, out=print
        )

    assert digest_tree(tmp_path) == before
    written = [path for result in results for path in result.written]
    for path in written:
        assert path.parent.name == "_review" and path.parent.parent.name == "fixtures"
    assert any(result.state == "ok" for result in results), [r.line() for r in results]
    assert written, "no source returned a body to record"
