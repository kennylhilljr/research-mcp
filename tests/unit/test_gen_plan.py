"""The plan generator points each work unit at the latest approved component PRD.

AGENTS.md makes the latest approved documents the source of truth, so a newer draft
(for example a PRD version awaiting the owner's approval) must not move the plan.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]


def _load_gen_plan() -> ModuleType:
    """`tools/gen_m0_plan.py` is a script, not a package; load it by its file path."""
    path = ROOT / "tools" / "gen_m0_plan.py"
    spec = importlib.util.spec_from_file_location("gen_m0_plan", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_is_approved_reads_front_matter_only(tmp_path: Path) -> None:
    gen = _load_gen_plan()
    draft = tmp_path / "PRD-x-v2.md"
    draft.write_text("---\nversion: 2\nstatus: draft\n---\n\nstatus: approved\n")
    approved = tmp_path / "PRD-x-v1.md"
    approved.write_text("---\nversion: 1\nstatus: approved\n---\n\nBody.\n")
    assert not gen.is_approved(draft)
    assert gen.is_approved(approved)


def test_every_prefix_maps_to_an_approved_prd() -> None:
    gen = _load_gen_plan()
    assert gen.PREFIX_PRD
    for prefix, rel in gen.PREFIX_PRD.items():
        path = ROOT / rel
        assert gen.is_approved(path), f"{prefix} points at a non-approved PRD: {rel}"
        newer_approved = [
            p
            for p in path.parent.glob(path.name.rsplit("-v", 1)[0] + "-v*.md")
            if gen.is_approved(p)
            and int(p.stem.rsplit("-v", 1)[1]) > int(path.stem.rsplit("-v", 1)[1])
        ]
        assert not newer_approved, f"{prefix} skips a newer approved PRD: {newer_approved}"
