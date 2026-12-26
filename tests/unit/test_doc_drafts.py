"""Draft documents carry no approval: only a person sets it (AGENTS.md, SDD rules)."""

import re
from pathlib import Path

DOCS = Path(__file__).parents[2] / "docs"


def _front_matter(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    return text.split("\n---", 1)[0] if text.startswith("---\n") else ""


def test_drafts_have_no_approval_fields() -> None:
    drafts = [
        path
        for path in sorted(DOCS.rglob("*.md"))
        if re.search(r"^status: *draft\b", _front_matter(path), re.MULTILINE)
    ]
    approved = [
        str(path.relative_to(DOCS))
        for path in drafts
        if re.search(r"^approved(_by)?:[ \t]*\S", _front_matter(path), re.MULTILINE)
    ]

    assert drafts
    assert approved == []
