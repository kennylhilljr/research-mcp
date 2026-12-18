"""The ORCID adapter: the anonymous public API's expanded search as JSON over https, no
credential (LLD-sources-v3 5.1; PRD-sources-v5 SRC-20, catalog row 13: "author identity").
Serves only ``Capability.AUTHORS``: ``search_authors`` finds people by name or by ORCID iD
and returns them as ``AuthorRecord``s whose ``orcid`` is the bare iD, for the ``authors``
tool to merge with OpenAlex and dblp (LLD-search v3 5.8).
"""

from __future__ import annotations

import functools
import re
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel

from research_mcp.core.errors import HttpError
from research_mcp.core.ids import Identifier
from research_mcp.core.models import (
    AuthorRecord,
    CitationPage,
    FulltextCandidate,
    ProbeResult,
    SearchPage,
    SearchRequest,
    WorkRecord,
)
from research_mcp.core.specs import RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"

_HOST = "pub.orcid.org"
_SEARCH_URL = f"https://{_HOST}/v3.0/expanded-search/"
# Without this the API answers in XML.
_ACCEPT = {"Accept": "application/json"}
# ORCID's own test record (Josiah Carberry), documented as stable for integrations.
_PROBE_ORCID = "0000-0002-1825-0097"
_ORCID = re.compile(r"\d{4}-\d{4}-\d{4}-\d{3}[\dX]")
_ORCID_PREFIXES = ("https://orcid.org/", "http://orcid.org/", "orcid.org/", "orcid:")


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="orcid",
        title="ORCID",
        group="scholarly",
        capabilities=frozenset({Capability.AUTHORS}),
        id_schemes=frozenset({"orcid"}),
        hosts=frozenset({_HOST}),
        auth=None,
        # ORCID publishes 12 requests a second, a burst of 40 and 25,000 reads a day per
        # IP address for the anonymous public API; concurrency is ours [assumption].
        rate=RateSpec(rps=12, burst=40, concurrency=4, daily_quota=25_000),
        # The expanded search serves at most 1000 rows; the authors tool asks for at most 25.
        max_page_size=100,
        docs_url="https://info.orcid.org/documentation/api-tutorials/api-tutorial-searching-the-orcid-registry/",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def bare_orcid(value: str) -> str | None:
    """The iD in ``0000-0002-1825-0097`` form from a bare or prefixed iD, or None."""
    text = value.strip()
    for prefix in _ORCID_PREFIXES:
        if text.lower().startswith(prefix):
            text = text[len(prefix) :]
            break
    text = text.upper()
    return text if _ORCID.fullmatch(text) else None


def _name(entry: Any, orcid: str) -> str:
    credit = entry.get("credit-name")
    if credit:
        return " ".join(str(credit).split())
    parts = [entry.get("given-names"), entry.get("family-names")]
    joined = " ".join(str(part).strip() for part in parts if part)
    return joined or orcid


def _author_record(entry: Any, source_id: str) -> AuthorRecord:
    if not isinstance(entry, dict):
        raise TypeError("orcid result is not an object")
    orcid = bare_orcid(str(entry["orcid-id"]))
    if orcid is None:
        raise ValueError("orcid result has no valid iD")
    institutions = entry.get("institution-name") or []
    return AuthorRecord(
        name=_name(entry, orcid),
        orcid=orcid,
        ids=[Identifier("orcid", orcid)],
        affiliations=[str(name) for name in institutions if name],
        works_count=None,
        found_in=[source_id],
    )


class OrcidAdapter:
    """Translates the ORCID public expanded search; it sleeps, retries and reads no secret."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _expanded_search(self, query: str, rows: int) -> Any:
        params = {"q": query, "rows": str(rows), "start": "0"}
        return await self.ctx.http.get_json(
            _SEARCH_URL, source=self.spec.id, params=params, headers=_ACCEPT
        )

    async def search(self, req: SearchRequest) -> SearchPage:
        return SearchPage(records=[])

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

    # @spec SRC-20
    @translate_errors
    async def search_authors(
        self, query: str | None, orcid: str | None, limit: int
    ) -> Sequence[BaseModel]:
        """By iD when ``orcid`` is given, else by name. An ``orcid`` that is not an iD
        finds nobody rather than becoming a free text query."""
        if orcid is not None:
            found = bare_orcid(orcid)
            if found is None:
                return []
            upstream = f"orcid:{found}"
        elif query and query.strip():
            upstream = query.strip()
        else:
            return []
        rows = max(1, min(limit, self.spec.max_page_size))
        data = await self._expanded_search(upstream, rows)
        results = data["expanded-result"] or []
        if not isinstance(results, list):
            raise TypeError("orcid expanded-result is not a list")
        return [_author_record(entry, self.spec.id) for entry in results[:rows]]

    async def updates(self, ident: Identifier) -> Sequence[BaseModel]:
        return []

    async def probe(self) -> ProbeResult:
        started = self.ctx.clock.now()
        try:
            data = await self._expanded_search(f"orcid:{_PROBE_ORCID}", 1)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            shape_ok = bool(data["expanded-result"][0]["orcid-id"])
        except (KeyError, TypeError, IndexError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = OrcidAdapter
