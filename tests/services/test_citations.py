"""The ``citations`` service (LLD-search-v4 5.7).

Every source is a scripted in-memory adapter registered through ``extra_adapters``; no
adapter module is discovered and nothing reaches the network.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal, cast

import anyio
import pytest

from research_mcp.core.errors import ErrorCode, HttpError, ToolError
from research_mcp.core.ids import Identifier, IdentifierError
from research_mcp.core.models import CitationPage, Provenance, WorkRecord
from research_mcp.core.specs import RateSpec
from research_mcp.services.citations import CitationLink, CitationsService
from research_mcp.settings import Settings, SourceSettings
from research_mcp.sources.base import Capability, SourceContext, SourceSpec
from research_mcp.sources.registry import SourceRegistry
from research_mcp.testing.clock import FakeClock

NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
KEY = b"k" * 32
WORK = "10.1000/root"
Way = Literal["citing", "cited"]
CITES = frozenset({Capability.CITATIONS})
CITES_AND_GETS = frozenset({Capability.CITATIONS, Capability.GET})


class OfflineSettings(Settings):
    """Settings from keyword arguments only: no config file, no environment."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


def rec(source: str, title: str, *ids: tuple[str, str], year: int | None = None) -> WorkRecord:
    return WorkRecord(
        ids=[Identifier(scheme, value) for scheme, value in ids],
        title=title,
        year=year,
        provenance=Provenance(
            source=source, upstream_id=ids[0][1], adapter_version="1", retrieved_at=NOW
        ),
    )


def spec(id: str, *schemes: str, capabilities: frozenset[Capability] = CITES) -> SourceSpec:
    return SourceSpec(
        id=id,
        title=f"{id} source",
        group="scholarly",
        capabilities=capabilities,
        id_schemes=frozenset(schemes),
        hosts=frozenset({f"api.{id.replace('_', '-')}.org"}),
        auth=None,
        rate=RateSpec(rps=5.0),
    )


def ids(scheme: str, *values: str) -> list[Identifier]:
    return [Identifier(scheme, value) for value in values]


class Harness:
    """Scripted citation sources that page by offset and record every call they receive."""

    def __init__(self) -> None:
        self.adapters: list[tuple[SourceSpec, type[Any]]] = []
        self.calls: list[tuple[str, str, Identifier, str | None, int]] = []
        self.gets: list[tuple[str, Identifier]] = []

    def add(
        self,
        source: SourceSpec,
        links: dict[Way, list[Identifier]] | None = None,
        records: Sequence[WorkRecord] = (),
        *,
        fail: Exception | None = None,
        page_records: dict[Way, list[WorkRecord]] | None = None,
    ) -> None:
        calls, gets = self.calls, self.gets
        known = {(i.scheme, i.value): r for r in records for i in r.ids}

        class Scripted:
            def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
                self.spec = spec

            async def citations(
                self, ident: Identifier, direction: Way, cursor: str | None, limit: int
            ) -> CitationPage:
                calls.append((self.spec.id, direction, ident, cursor, limit))
                if fail is not None:
                    raise fail
                every = (links or {}).get(direction, [])
                start = int(cursor) if cursor else 0
                end = start + limit
                return CitationPage(
                    ids=every[start:end],
                    records=(page_records or {}).get(direction, []) if start == 0 else [],
                    next_cursor=str(end) if end < len(every) else None,
                )

            async def get(self, ident: Identifier) -> WorkRecord | None:
                gets.append((self.spec.id, ident))
                return known.get((ident.scheme, ident.value))

        self.adapters.append((source, Scripted))

    def service(self, **settings: Any) -> CitationsService:
        config = OfflineSettings(**settings)
        ctx = SourceContext(
            http=cast(Any, None),
            mcp=None,
            settings=SourceSettings(),
            clock=FakeClock(NOW),
            contact_email=None,
        )
        registry = SourceRegistry(
            config,
            lambda spec: ctx,
            has_credential=lambda name: False,
            modules=[],
            extra_adapters=self.adapters,
        )
        return CitationsService(registry, config, KEY)


def three_sources(harness: Harness) -> None:
    """OpenCitations answers with DOIs, OpenAlex with its ids, Semantic Scholar with its ids."""
    harness.add(
        spec("opencitations", "doi"),
        {"citing": ids("doi", "10.1234/A", "10.1234/b"), "cited": ids("doi", "10.1234/c")},
    )
    harness.add(
        spec("openalex", "doi", "openalex", capabilities=CITES_AND_GETS),
        {"citing": ids("openalex", "W1"), "cited": ids("openalex", "W3")},
        [
            rec("openalex", "Paper A", ("openalex", "W1"), ("doi", "10.1234/a"), year=2020),
            rec("openalex", "Paper B", ("doi", "10.1234/b"), year=2021),
            rec("openalex", "Paper C", ("openalex", "W3"), ("doi", "10.1234/c"), year=2019),
        ],
    )
    harness.add(
        spec("semantic_scholar", "s2", "doi", "arxiv", capabilities=CITES_AND_GETS),
        {"citing": ids("s2", "abc")},
        [rec("semantic_scholar", "Paper B (S2)", ("s2", "abc"), ("doi", "10.1234/B"))],
    )


def summary(links: Sequence[CitationLink]) -> list[tuple[str, str | None, str | None, list[str]]]:
    return [
        (
            link.direction,
            link.doi,
            link.title.content if link.title is not None else None,
            link.found_in,
        )
        for link in links
    ]


async def test_citations_merge_dedupe_titles() -> None:
    """@spec SRCH-30: citations merges OpenCitations, OpenAlex and Semantic Scholar, dedupes by
    DOI and fills in titles."""
    harness = Harness()
    three_sources(harness)

    result = await harness.service().citations(f"https://doi.org/{WORK.upper()}")

    assert summary(result.links) == [
        ("citing", "10.1234/a", "Paper A", ["openalex", "opencitations"]),
        ("citing", "10.1234/b", "Paper B", ["opencitations", "semantic_scholar"]),
        ("cited", "10.1234/c", "Paper C", ["openalex", "opencitations"]),
    ]
    first = result.links[0]
    assert (first.year, first.title and first.title.source) == (2020, "openalex")
    assert {(i.scheme, i.value) for i in first.ids} == {("doi", "10.1234/a"), ("openalex", "W1")}
    assert first.ids[0].scheme == "doi"
    # Every source is asked with the normalized DOI, once per direction.
    assert {(c[0], c[1], c[2].value) for c in harness.calls} == {
        (source, way, WORK)
        for source in ("opencitations", "openalex", "semantic_scholar")
        for way in ("citing", "cited")
    }
    assert [(s.source, s.state, s.count) for s in result.statuses] == [
        ("openalex", "ok", 2),
        ("opencitations", "ok", 3),
        ("semantic_scholar", "ok", 1),
    ]
    assert result.warnings == []
    assert result.next_cursor is None


async def test_citations_direction_kept_apart() -> None:
    """@spec SRCH-30: one work that both cites and is cited by the work is two links, and a
    single direction asks only that direction."""
    harness = Harness()
    harness.add(
        spec("opencitations", "doi"),
        {"citing": ids("doi", "10.1234/x"), "cited": ids("doi", "10.1234/x")},
    )
    both = await harness.service().citations(WORK)
    assert [(link.direction, link.doi) for link in both.links] == [
        ("citing", "10.1234/x"),
        ("cited", "10.1234/x"),
    ]
    harness.calls.clear()
    cited = await harness.service().citations(WORK, direction="cited")
    assert [(link.direction, link.doi) for link in cited.links] == [("cited", "10.1234/x")]
    assert [c[1] for c in harness.calls] == ["cited"]


async def test_citations_titles_from_records_and_missing_warning() -> None:
    """@spec SRCH-30: a title a source returned is used without a lookup; a title that cannot
    be found stays empty and the page warns with the count."""
    harness = Harness()
    harness.add(
        spec("semantic_scholar", "doi", "s2", capabilities=CITES_AND_GETS),
        {"citing": ids("doi", "10.1234/none", "10.1234/gone")},
        page_records={"citing": [rec("semantic_scholar", "Given", ("doi", "10.1234/given"))]},
    )

    result = await harness.service().citations(WORK, direction="citing")

    assert summary(result.links) == [
        ("citing", "10.1234/none", None, ["semantic_scholar"]),
        ("citing", "10.1234/gone", None, ["semantic_scholar"]),
        ("citing", "10.1234/given", "Given", ["semantic_scholar"]),
    ]
    assert result.warnings == ["titles_missing:2"]
    # Only the two untitled links were looked up.
    assert sorted(g[1].value for g in harness.gets) == ["10.1234/gone", "10.1234/none"]


async def test_citations_title_lookups_bounded_by_page() -> None:
    """@spec SRCH-30: title lookups for a page are bounded by the page size, and a failing
    lookup costs only the title."""
    harness = Harness()
    many = [f"10.1234/{n}" for n in range(30)]
    harness.add(spec("opencitations", "doi"), {"citing": ids("doi", *many)})

    class Flaky:
        def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
            self.spec = spec

        async def citations(
            self, ident: Identifier, direction: Way, cursor: str | None, limit: int
        ) -> CitationPage:
            # Over-returns, ignoring the limit, so the lookup bound is what holds.
            return CitationPage(ids=ids("doi", *(f"10.1234/x{n}" for n in range(20))))

        async def get(self, ident: Identifier) -> WorkRecord | None:
            harness.gets.append(("zlookup", ident))
            if ident.value.endswith("3"):
                raise HttpError(ErrorCode.UPSTREAM_ERROR, status=502)
            if ident.value.endswith("4"):
                await anyio.sleep(60)
            return rec("zlookup", f"T{ident.value}", ("doi", ident.value))

    # Named to sort after OpenCitations, so its over-long page comes second.
    harness.adapters.append((spec("zlookup", "doi", capabilities=CITES_AND_GETS), Flaky))
    service = harness.service(federation={"deadline_s": 0.5})

    result = await service.citations(WORK, direction="citing", limit=10)

    expected = many[:5] + [f"10.1234/x{n}" for n in range(5)]
    assert [link.doi for link in result.links] == expected
    assert sorted(g[1].value for g in harness.gets) == sorted(expected)
    missing = [link.doi for link in result.links if link.title is None]
    assert missing == ["10.1234/3", "10.1234/4", "10.1234/x3", "10.1234/x4"]
    assert result.warnings == ["titles_missing:4"]


async def test_citations_pages_with_combined_cursor() -> None:
    """@spec SRCH-30: citations returns its links in pages through one combined cursor that
    keeps a slot per source and direction."""
    harness = Harness()
    harness.add(
        spec("opencitations", "doi"), {"citing": ids("doi", *(f"10.1234/{n}" for n in range(5)))}
    )
    harness.add(
        spec("semantic_scholar", "doi", capabilities=CITES),
        {
            "citing": ids("doi", "10.1234/s0"),
            "cited": ids("doi", *(f"10.1234/r{n}" for n in range(3))),
        },
    )
    service = harness.service()

    seen: list[tuple[str, str | None]] = []
    cursor: str | None = None
    pages = 0
    while True:
        page = await service.citations(WORK, limit=4, cursor=cursor)
        assert len(page.links) <= 4
        assert len(page.statuses) == 2
        seen += [(link.direction, link.doi) for link in page.links]
        pages += 1
        cursor = page.next_cursor
        if cursor is None:
            break
        assert pages < 10
    assert sorted(seen) == sorted(
        [("citing", f"10.1234/{n}") for n in range(5)]
        + [("citing", "10.1234/s0")]
        + [("cited", f"10.1234/r{n}") for n in range(3)]
    )
    # The exhausted citing slot of Semantic Scholar is never asked again.
    s2_citing = [c for c in harness.calls if c[0] == "semantic_scholar" and c[1] == "citing"]
    assert len(s2_citing) == 1


async def test_citations_limit_below_slot_count_defers() -> None:
    """@spec SRCH-30: with a limit smaller than the number of slots, the rest wait for the
    next page instead of being dropped."""
    harness = Harness()
    harness.add(
        spec("opencitations", "doi"),
        {"citing": ids("doi", "10.1234/a"), "cited": ids("doi", "10.1234/b")},
    )
    service = harness.service()

    first = await service.citations(WORK, limit=1)
    assert [link.doi for link in first.links] == ["10.1234/a"]
    assert first.next_cursor is not None
    second = await service.citations(WORK, limit=1, cursor=first.next_cursor)
    assert [link.doi for link in second.links] == ["10.1234/b"]
    assert second.next_cursor is None


async def test_citations_bad_cursor() -> None:
    """@spec SRCH-30: a tampered cursor or one from another listing is invalid_argument."""
    harness = Harness()
    harness.add(spec("opencitations", "doi"), {"citing": ids("doi", "10.1234/a", "10.1234/b")})
    service = harness.service()
    page = await service.citations(WORK, direction="citing", limit=1)
    assert page.next_cursor is not None
    for cursor, id, direction in (
        (page.next_cursor + "x", WORK, "citing"),
        (page.next_cursor, "10.1000/other", "citing"),
        (page.next_cursor, WORK, "both"),
    ):
        with pytest.raises(ToolError) as caught:
            await service.citations(id, direction=direction, limit=1, cursor=cursor)  # type: ignore[arg-type]
        assert caught.value.code is ErrorCode.INVALID_ARGUMENT


async def test_citations_statuses() -> None:
    """@spec SRCH-30: a failing or disabled source costs only its status; the others merge."""
    harness = Harness()
    harness.add(spec("opencitations", "doi"), {"citing": ids("doi", "10.1234/a")})
    harness.add(
        spec("openalex", "doi", capabilities=CITES_AND_GETS),
        fail=HttpError(ErrorCode.RATE_LIMITED, status=429),
    )
    harness.add(spec("semantic_scholar", "doi"), fail=ValueError("garbled"))
    harness.add(spec("offline", "doi"), {"citing": ids("doi", "10.1234/z")})
    service = harness.service(sources={"offline": {"enabled": False}})

    result = await service.citations(WORK)

    assert [link.doi for link in result.links] == ["10.1234/a"]
    assert {s.source: s.state for s in result.statuses} == {
        "opencitations": "ok",
        "openalex": "rate_limited",
        "semantic_scholar": "error",
        "offline": "disabled",
    }
    assert "offline" not in {c[0] for c in harness.calls}
    # As in search, only a slot with more pages keeps the listing open.
    assert result.next_cursor is None


async def test_citations_non_doi_id_resolves_doi() -> None:
    """@spec SRCH-30: a non-DOI id is resolved to its DOI for sources that need one; a source
    that cannot take either is reported, not called."""
    harness = Harness()
    harness.add(spec("opencitations", "doi"), {"citing": ids("doi", "10.1234/a")})
    harness.add(
        spec("semantic_scholar", "arxiv", "s2", capabilities=CITES_AND_GETS),
        {"citing": ids("s2", "p1")},
        [
            rec("semantic_scholar", "Root", ("arxiv", "1706.03762"), ("doi", WORK)),
            rec("semantic_scholar", "Cites root", ("s2", "p1"), ("doi", "10.1234/A")),
        ],
    )
    harness.add(spec("pmc_only", "pmid"), {"citing": ids("doi", "10.1234/q")})

    result = await harness.service().citations("arXiv:1706.03762v2", direction="citing")

    asked = {c[0]: c[2] for c in harness.calls}
    assert asked["opencitations"] == Identifier("doi", WORK)
    assert asked["semantic_scholar"].scheme == "arxiv"
    assert "pmc_only" not in asked
    assert summary(result.links) == [
        ("citing", "10.1234/a", "Cites root", ["opencitations", "semantic_scholar"])
    ]
    assert {s.source: s.state for s in result.statuses}["pmc_only"] == "empty"
    assert result.warnings == ["id_not_supported:pmc_only"]


async def test_citations_rejects_bad_id_before_any_call() -> None:
    """@spec SRCH-30: an id that does not parse is rejected before any source is called."""
    harness = Harness()
    harness.add(spec("opencitations", "doi"), {"citing": ids("doi", "10.1234/a")})
    with pytest.raises(IdentifierError):
        await harness.service().citations("doi_10.1145_x")
    assert harness.calls == []


async def test_citations_doi_resolution_tries_each_source() -> None:
    """@spec SRCH-30: when the first source that can look up a non-DOI id has no DOI for it,
    the next one is asked."""
    harness = Harness()
    harness.add(
        spec("openalex", "openalex", "arxiv", capabilities=CITES_AND_GETS),
        records=[rec("openalex", "Root", ("arxiv", "1706.03762"))],
    )
    harness.add(spec("opencitations", "doi"), {"citing": ids("doi", "10.1234/a")})
    harness.add(
        spec("semantic_scholar", "arxiv", capabilities=CITES_AND_GETS),
        records=[rec("semantic_scholar", "Root", ("arxiv", "1706.03762"), ("doi", WORK))],
    )

    result = await harness.service().citations("arXiv:1706.03762", direction="citing")

    assert [g[0] for g in harness.gets[:2]] == ["openalex", "semantic_scholar"]
    assert {c[0]: c[2] for c in harness.calls}["opencitations"] == Identifier("doi", WORK)
    assert [link.doi for link in result.links] == ["10.1234/a"]


async def test_citations_share_one_deadline() -> None:
    """@spec SRCH-30: the citation calls run under what is left of the one deadline after a
    DOI resolution, and a source still running then reports a timeout."""
    # Real time, so the margins are wide enough for a loaded host: OpenCitations has
    # deadline_s - resolve_s (1.0 s) to answer, and the call ends at about deadline_s if the
    # deadline is shared but at about deadline_s + resolve_s if the citation calls get a
    # fresh one, so the bound halfway between leaves resolve_s / 2 (0.3 s) of slack.
    resolve_s = 0.6
    deadline_s = 1.6
    harness = Harness()

    class Slow:
        def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
            self.spec = spec

        async def citations(
            self, ident: Identifier, direction: Way, cursor: str | None, limit: int
        ) -> CitationPage:
            await anyio.sleep(60)
            return CitationPage(ids=[])

        async def get(self, ident: Identifier) -> WorkRecord | None:
            await anyio.sleep(resolve_s)
            return rec("slow", "Root", ("arxiv", "1706.03762"), ("doi", WORK))

    harness.adapters.append((spec("slow", "arxiv", capabilities=CITES_AND_GETS), Slow))
    harness.add(spec("opencitations", "doi"), {"citing": ids("doi", "10.1234/a")})
    service = harness.service(federation={"deadline_s": deadline_s})

    started = anyio.current_time()
    result = await service.citations("arXiv:1706.03762", direction="citing")

    assert anyio.current_time() - started < deadline_s + resolve_s / 2
    assert {s.source: s.state for s in result.statuses} == {
        "opencitations": "ok",
        "slow": "timeout",
    }


async def test_citations_count_distinct_links() -> None:
    """@spec SRCH-30: a source that lists a work both as an id and as a record yields one
    link, and its status counts it once."""
    harness = Harness()
    harness.add(
        spec("ads", "doi"),
        {"citing": ids("doi", "10.1234/a", "10.1234/b")},
        page_records={
            "citing": [
                rec("ads", "A", ("doi", "10.1234/a")),
                rec("ads", "B", ("doi", "10.1234/B")),
            ]
        },
    )

    result = await harness.service().citations(WORK, direction="citing")

    assert summary(result.links) == [
        ("citing", "10.1234/a", "A", ["ads"]),
        ("citing", "10.1234/b", "B", ["ads"]),
    ]
    assert [(s.source, s.state, s.count) for s in result.statuses] == [("ads", "ok", 2)]
