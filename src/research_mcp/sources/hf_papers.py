"""The Hugging Face papers adapter: JSON over https, no credential (LLD-sources-v3 5.1;
PRD-sources-v5 SRC-20, catalog row 20: search, "ML papers with code; cap response size").

Hugging Face papers are arXiv papers, keyed by their arXiv id, so a record's identifier is
an ``arxiv`` one; the upvote count and any linked GitHub repository go in ``extra``. The
search endpoint has a ``limit`` but no offset, so a page never has a next cursor. The
response is capped well below the default (``max_bytes``) because every result carries
the full abstract, an AI summary and an author list with user profiles.
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel

from research_mcp.core.errors import HttpError
from research_mcp.core.ids import Identifier, normalize_arxiv
from research_mcp.core.models import (
    Author,
    CitationPage,
    FulltextCandidate,
    ProbeResult,
    Provenance,
    SearchPage,
    SearchRequest,
    WorkRecord,
)
from research_mcp.core.specs import RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"

_HOST = "huggingface.co"
_PAPERS_URL = f"https://{_HOST}/api/papers"
_PAGE_URL = f"https://{_HOST}/papers/"
_PROBE_ID = "2312.00752"


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="hf_papers",
        title="Hugging Face papers",
        group="preprints",
        capabilities=frozenset({Capability.SEARCH}),
        id_schemes=frozenset({"arxiv"}),
        hosts=frozenset({_HOST}),
        auth=None,
        # The Hub's anonymous API policy is 500 requests per 300 s fixed window (its
        # RateLimit-Policy header): about 1.7 a second, so 1 a second leaves headroom.
        rate=RateSpec(rps=1, burst=5, concurrency=2),
        max_page_size=50,
        # The catalog says to cap the response; 50 results run to about 350 kB.
        max_bytes=1_000_000,
        docs_url="https://huggingface.co/docs/hub/api",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _published(text: Any) -> date | None:
    if not text:
        return None
    return datetime.fromisoformat(str(text).replace("Z", "+00:00")).date()


def _work_record(paper: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    value, version = normalize_arxiv(str(paper["id"]))
    title = paper.get("title")
    if not title:
        raise ValueError("hf paper has no title")
    published = _published(paper.get("publishedAt"))
    summary = paper.get("summary")
    extra: dict[str, Any] = {
        "hf_url": f"{_PAGE_URL}{value}",
        "upvotes": int(paper.get("upvotes") or 0),
    }
    if paper.get("githubRepo"):
        extra["github_repo"] = str(paper["githubRepo"])
    return WorkRecord(
        ids=[Identifier("arxiv", value, version)],
        title=" ".join(str(title).split()),
        authors=[
            Author(name=str(author["name"]))
            for author in paper.get("authors") or []
            if author.get("name") and not author.get("hidden")
        ],
        year=published.year if published else None,
        published_at=published,
        work_type="preprint",
        abstract=" ".join(str(summary).split()) if summary else None,
        extra=extra,
        provenance=Provenance(
            source=source_id,
            upstream_id=value,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


def _merged(item: Any) -> Any:
    """A search result's ``paper`` with the wrapper's own fields (``title``, ``summary``,
    ``publishedAt``) as fallbacks: the official client reads them from the wrapper."""
    if not isinstance(item, dict):
        raise TypeError("hf papers search result is not an object")
    wrapper = {key: value for key, value in item.items() if key != "paper"}
    return {**wrapper, **item["paper"]}


class HfPapersAdapter:
    """Translates the Hugging Face papers API; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        data: Any = await self.ctx.http.get_json(
            f"{_PAPERS_URL}/search",
            source=self.spec.id,
            params={"q": req.query, "limit": str(limit)},
        )
        if not isinstance(data, list):
            raise TypeError("hf papers search did not return a list")
        records = [
            _work_record(_merged(item), self.spec.id, self.ctx.clock.now()) for item in data[:limit]
        ]
        return SearchPage(records=records)

    async def get(self, ident: Identifier) -> WorkRecord | None:
        return None

    async def fulltext_candidates(self, work: WorkRecord) -> list[FulltextCandidate]:
        return []

    async def citations(
        self,
        ident: Identifier,
        direction: Literal["citing", "cited"],
        cursor: str | None,
        limit: int,
    ) -> CitationPage:
        return CitationPage(ids=[])

    async def search_authors(
        self, query: str | None, orcid: str | None, limit: int
    ) -> Sequence[BaseModel]:
        return []

    async def updates(self, ident: Identifier) -> Sequence[BaseModel]:
        return []

    async def probe(self) -> ProbeResult:
        started = self.ctx.clock.now()
        try:
            data: Any = await self.ctx.http.get_json(
                f"{_PAPERS_URL}/{_PROBE_ID}", source=self.spec.id
            )
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        shape_ok = isinstance(data, dict) and bool(data.get("id")) and bool(data.get("title"))
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=shape_ok
        )


ADAPTER = HfPapersAdapter
