"""The discovery tools (LLD-search-v4 2.1): ``search``, ``get_work`` and ``list_sources`` (M0),
and ``citations``, ``authors``, ``cite`` and ``check_integrity`` (M1).

Fetched titles, abstracts and snippets reach the client only as ``Untrusted`` (LLD-search-v4 4).

Tools are thin: validate arguments, call one service, wrap the result in the envelope.
The bounds live in the signatures, so the SDK emits them in each input schema
(PLAT-FR-31). This module does not use postponed annotations: the SDK reads the
signatures through ``@tool_boundary``'s wrapper and resolves them in its own globals.
"""

from typing import TYPE_CHECKING, Annotated, Any, Literal

from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from research_mcp.core.budget import MAX_CURSOR_CHARS
from research_mcp.core.envelope import ToolResult, Untrusted
from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.core.ids import Identifier
from research_mcp.core.models import Author, AuthorRecord, SearchFilters, SearchRequest, Work
from research_mcp.mcp_app.server import Services, tool_boundary
from research_mcp.services.citations import CitationLink
from research_mcp.services.cite import MAX_IDS as CITE_MAX_IDS
from research_mcp.services.cite import CiteFormat, CiteResult, CiteStyle
from research_mcp.services.federation import SITE_SET_TRUNCATED
from research_mcp.services.integrity import MAX_IDS as INTEGRITY_MAX_IDS
from research_mcp.services.integrity import IntegrityReport
from research_mcp.sources.base import GROUPS
from research_mcp.sources.registry import SourceView, unknown_group_message

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

COMPACT_AUTHORS = 3
# [assumption] SRCH-FR-7 says "a short abstract snippet" without a length.
SNIPPET_CHARS = 300
# [assumption] LLD-search-v2 2.1 writes `work_type: Literal[...]` without the values.
WorkType = Literal[
    "article",
    "preprint",
    "book",
    "book-chapter",
    "dataset",
    "thesis",
    "report",
    "repository",
    "code",
    "webpage",
]
# [assumption] The LLD gives no bounds for these strings; they only have to be generous
# enough for any real value while keeping hostile input small.
SourceId = Annotated[str, Field(min_length=1, max_length=64)]
GroupName = Annotated[str, Field(min_length=1, max_length=32)]
FilterText = Annotated[str, Field(min_length=1, max_length=200)]
# Site-set names match ``[a-z0-9_]{1,40}`` (LLD-sources-v3 3.2); any other name is unknown.
SiteSetName = Annotated[str, Field(min_length=1, max_length=40)]
# Any identifier form, bounded as ``get_work``'s ``id`` (LLD-search-v4 2.1).
WorkId = Annotated[str, Field(min_length=1, max_length=300)]
Cursor = Annotated[str, Field(min_length=1, max_length=MAX_CURSOR_CHARS)]
# [assumption] The LLD gives no bounds for these; an ORCID iD, even as a URL, is under 40
# characters, and a collection name is a short label.
OrcidText = Annotated[str, Field(min_length=1, max_length=100)]
CollectionName = Annotated[str, Field(min_length=1, max_length=200)]


def _required[T](service: T | None) -> T:
    """A service the composition root did not wire is ``unconfigured``, not a crash."""
    if service is None:
        raise ToolError(ErrorCode.UNCONFIGURED, "This tool is not configured")
    return service


def read_only(open_world: bool) -> ToolAnnotations:
    """All four hints, so no client has to guess a default (PLAT-FR-26)."""
    return ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=open_world,
    )


class CompactWork(BaseModel):
    """A work in ``compact`` detail (SRCH-FR-7). [assumption] The LLD names no model.

    The title and the abstract snippet stay ``Untrusted``, as in ``Work`` (PLAT-FR-25).
    """

    model_config = ConfigDict(defer_build=True)

    work_id: str | None
    ids: list[Identifier]
    title: Untrusted
    authors: list[Author]
    author_count: int
    year: int | None
    venue: str | None
    work_type: str
    oa: bool
    abstract: Untrusted | None
    found_in: list[str]
    fuzzy: bool = False


def snippet(text: Untrusted | None) -> Untrusted | None:
    """A short abstract snippet; it keeps the untrusted marker and its source."""
    if text is None or len(text.content) <= SNIPPET_CHARS:
        return text
    short = text.content[:SNIPPET_CHARS].rsplit(" ", 1)[0] + "..."
    return Untrusted(source=text.source, content=short)


def compact(work: Work) -> CompactWork:
    return CompactWork(
        work_id=work.work_id,
        ids=work.ids,
        title=work.title,
        authors=work.authors[:COMPACT_AUTHORS],
        author_count=len(work.authors),
        year=work.year,
        venue=work.venue,
        work_type=work.work_type,
        oa=bool(work.oa_locations),
        abstract=snippet(work.abstract),
        found_in=work.found_in,
        fuzzy=work.fuzzy,
    )


# @spec PLAT-60
def register(mcp: "MCPServer[Any]", services: Services) -> None:
    """Register the discovery tools, each with all four annotations and ``@tool_boundary``."""
    boundary = tool_boundary(services)

    # @spec SRCH-20, SRCH-22, SRC-31
    @mcp.tool(annotations=read_only(open_world=True))
    @boundary
    async def search(
        query: Annotated[str, Field(min_length=1, max_length=500)],
        sources: Literal["auto"] | Annotated[list[SourceId], Field(max_length=20)] = "auto",
        groups: Annotated[list[GroupName], Field(max_length=len(GROUPS))] = [],  # noqa: B006 - the SDK validates into a new list per call
        site_set: SiteSetName | None = None,
        year_from: Annotated[int, Field(ge=1800, le=2100)] | None = None,
        year_to: Annotated[int, Field(ge=1800, le=2100)] | None = None,
        work_type: WorkType | None = None,
        oa_only: bool = False,
        provider: FilterText | None = None,
        repository: FilterText | None = None,
        limit: Annotated[int, Field(ge=1, le=50)] = 20,
        per_source_limit: Annotated[int, Field(ge=1, le=25)] = 10,
        cursor: Cursor | None = None,
        detail: Literal["compact", "full"] = "compact",
    ) -> ToolResult[list[CompactWork] | list[Work]]:
        """Search many sources at once; one merged, ranked page with a status per source."""
        try:
            filters = SearchFilters(
                year_from=year_from,
                year_to=year_to,
                work_type=work_type,
                oa_only=oa_only,
                provider=provider,
                repository=repository,
            )
        except ValidationError as exc:
            raise ToolError(ErrorCode.INVALID_ARGUMENT, "Invalid search filters") from exc
        request = SearchRequest(
            query=query, filters=filters, limit=limit, cursor=cursor, site_set=site_set
        )
        result = await services.federation.search(
            request, sources, groups, per_source_limit=per_source_limit
        )
        works = result.works if detail == "full" else [compact(w) for w in result.works]
        return ToolResult[list[CompactWork] | list[Work]](
            data=works,
            source_status=result.statuses,
            warnings=result.warnings,
            next_cursor=result.next_cursor,
            # A web source that dropped site-set domains truncates the answer (5.8).
            truncated=any(w.startswith(f"{SITE_SET_TRUNCATED}:") for w in result.warnings),
        )

    # @spec SRCH-23, SEC-22
    @mcp.tool(annotations=read_only(open_world=True))
    @boundary
    async def get_work(
        id: Annotated[str, Field(min_length=1, max_length=300)],
    ) -> ToolResult[Work]:
        """One work by any identifier form, merged from every source that understands it."""
        work, statuses = await services.works.get_work(id)
        return ToolResult[Work](data=work, source_status=statuses)

    # @spec SRC-8
    @mcp.tool(annotations=read_only(open_world=False))
    @boundary
    async def list_sources(
        group: GroupName | None = None,
        state: Annotated[str, Field(min_length=1, max_length=32)] | None = None,
    ) -> ToolResult[list[SourceView]]:
        """Every source with its state and, when it cannot run, the exact fix."""
        if group is not None and group not in GROUPS:
            raise ToolError(ErrorCode.INVALID_ARGUMENT, unknown_group_message())
        views = [
            view
            for view in services.registry.view()
            if (group is None or view.group == group)
            and (state is None or view.state.partition("(")[0] == state)
        ]
        return ToolResult[list[SourceView]](data=views)

    # @spec SRCH-20, SRCH-21
    @mcp.tool(annotations=read_only(open_world=True))
    @boundary
    async def citations(
        id: WorkId,
        direction: Literal["citing", "cited", "both"] = "both",
        limit: Annotated[int, Field(ge=1, le=100)] = 25,
        cursor: Cursor | None = None,
    ) -> ToolResult[list[CitationLink]]:
        """Works that cite this work and works it cites, merged across citation sources."""
        result = await _required(services.citations).citations(id, direction, limit, cursor)
        return ToolResult[list[CitationLink]](
            data=result.links,
            source_status=result.statuses,
            warnings=result.warnings,
            next_cursor=result.next_cursor,
        )

    # @spec SRCH-20, SRCH-21
    @mcp.tool(annotations=read_only(open_world=True))
    @boundary
    async def authors(
        query: Annotated[str, Field(min_length=1, max_length=500)] | None = None,
        orcid: OrcidText | None = None,
        limit: Annotated[int, Field(ge=1, le=25)] = 10,
    ) -> ToolResult[list[AuthorRecord]]:
        """Author records with identifiers, merged across sources; give a query or an ORCID."""
        records, statuses = await services.works.authors(query, orcid, limit)
        return ToolResult[list[AuthorRecord]](data=records, source_status=statuses)

    # @spec SRCH-20, SRCH-21
    @mcp.tool(annotations=read_only(open_world=True))
    @boundary
    async def cite(
        ids: Annotated[list[WorkId], Field(max_length=CITE_MAX_IDS)] = [],  # noqa: B006 - the SDK validates into a new list per call
        collection: CollectionName | None = None,
        # Closed sets: an unknown format or style is rejected before any lookup (SRCH-INV-3).
        format: CiteFormat = "bibtex",
        style: CiteStyle = "apa",
    ) -> ToolResult[CiteResult]:
        """Citations for works by id or collection, in BibTeX, CSL-JSON, RIS or styled text."""
        result, warnings = await _required(services.cite).cite(ids, collection, format, style)
        return ToolResult[CiteResult](data=result, warnings=warnings)

    # @spec SRCH-20, SRCH-21
    @mcp.tool(annotations=read_only(open_world=True))
    @boundary
    async def check_integrity(
        ids: Literal["cache"]
        | Annotated[list[WorkId], Field(min_length=1, max_length=INTEGRITY_MAX_IDS)],
    ) -> ToolResult[IntegrityReport]:
        """Retractions, corrections and expressions of concern; "cache" re-checks the cache."""
        service = _required(services.integrity)
        report, statuses, warnings = await service.check_integrity(ids)
        return ToolResult[IntegrityReport](data=report, source_status=statuses, warnings=warnings)
