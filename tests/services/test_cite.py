"""The ``cite`` service and the ``doi_resolver`` helper spec (LLD-search-v5 5.9).

Works come from a real ``cache.db`` built by the migrations. DOI content negotiation goes
through the real registry and ``HttpClient`` over a mock transport, or through a scripted
``HttpPort``; nothing reaches the network.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from research_mcp.app import build_app
from research_mcp.core.envelope import SourceStatus, Untrusted
from research_mcp.core.errors import ErrorCode, HttpError, ToolError
from research_mcp.core.ids import Identifier, IdentifierError
from research_mcp.core.models import Author, CallRecord, JsonValue, TextResponse, Work
from research_mcp.core.specs import RateSpec
from research_mcp.platform.http import HttpClient
from research_mcp.platform.secrets import FakeProvider
from research_mcp.platform.stores import CACHE_MIGRATIONS, CacheStore, Database, Migrator
from research_mcp.services import cite as cite_module
from research_mcp.services.cite import (
    INSTALL_HINT,
    CiteService,
    _bibtex_keys,
    agency_url,
    format_text,
    to_bibtex,
    to_ris,
)
from research_mcp.services.lifecycle import CollectionsRepo, LifecycleService
from research_mcp.services.works import WorkLookupError
from research_mcp.settings import CacheSettings, Settings
from research_mcp.sources import doi_resolver
from research_mcp.sources.base import Capability, SourceContext, SourceSpec
from research_mcp.sources.registry import SourceRegistry
from research_mcp.testing.clock import FakeClock, FakeSleeper
from research_mcp.testing.notifier import FakeNotifier

T0 = datetime(2026, 12, 17, 9, tzinfo=UTC)

ARTICLE: dict[str, JsonValue] = {
    "id": "w1",
    "type": "article-journal",
    "title": "Deep learning for cats",
    "author": [{"family": "Smith", "given": "Jane Q."}, {"family": "Doe", "given": "John"}],
    "issued": {"date-parts": [[2020]]},
    "container-title": "Journal of Cats",
    "volume": "12",
    "issue": "3",
    "page": "1-10",
    "DOI": "10.1234/abc",
}
PREPRINT: dict[str, JsonValue] = {
    "id": "w2",
    "type": "article",
    "title": "A preprint without a DOI",
    "author": [{"family": "Lee", "given": "Ann"}],
    "issued": {"date-parts": [[2024]]},
    "URL": "https://arxiv.org/abs/2401.00001",
}
DISCARDED: dict[str, JsonValue] = {
    "id": "w3",
    "type": "book",
    "title": "A book whose files were discarded",
    "author": [{"literal": "WHO Team"}],
    "issued": {"date-parts": [[2019]]},
    "publisher": "Pub Co",
}
STYLES = ("apa", "ieee", "chicago-author-date", "mla", "harvard")


class OfflineSettings(Settings):
    """Settings from keyword arguments only: no config file, no environment."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


async def put_work(
    db: Database, work_id: str, csl: Mapping[str, JsonValue], *ids: tuple[str, str]
) -> None:
    async with db.write() as conn:
        await conn.execute(
            "INSERT INTO works (work_id, work_type, title, title_key, csl_json, created_at,"
            " updated_at) VALUES (?, 'article', 'T', 't', ?, ?, ?)",
            (work_id, json.dumps(csl), T0.isoformat(), T0.isoformat()),
        )
        for scheme, value in ids:
            await conn.execute(
                "INSERT INTO identifiers (scheme, value, raw, work_id, source, first_seen_at)"
                " VALUES (?, ?, ?, ?, 'crossref', ?)",
                (scheme, value, value, work_id, T0.isoformat()),
            )


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[CacheStore]:
    (tmp_path / "cache").mkdir()
    db = Database(tmp_path / "cache" / "cache.db")
    await db.open(Migrator(CACHE_MIGRATIONS))
    await put_work(db, "w1", ARTICLE, ("doi", "10.1234/abc"))
    await put_work(db, "w2", PREPRINT, ("arxiv", "2401.00001"))
    await put_work(db, "w3", DISCARDED, ("handle", "1234/5678"))
    # The files are gone but the works row and its CSL snapshot remain (SRCH-FR-23).
    async with db.write() as conn:
        await conn.execute(
            "INSERT INTO documents (doc_id, work_id, kind, source, state, cached_at,"
            " discarded_at, fetch_recipe_json) VALUES ('d3', 'w3', 'pdf', 'crossref',"
            " 'discarded', ?, ?, '{}')",
            (T0.isoformat(), T0.isoformat()),
        )
    yield CacheStore(db)
    await db.close()


class ScriptedHttp:
    """An ``HttpPort`` whose ``get_text`` answers from a script and records each call; the
    reply has the media type that was asked for, or ``content_type`` when given."""

    def __init__(
        self,
        answer: Callable[[str, Mapping[str, str]], Awaitable[str]],
        content_type: str | None = None,
    ) -> None:
        self.answer = answer
        self.content_type = content_type
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    async def get_text(
        self, url: str, *, source: str, headers: Mapping[str, str] | None = None, **rest: Any
    ) -> TextResponse:
        self.calls.append((url, source, dict(headers or {})))
        text = await self.answer(url, headers or {})
        asked = (headers or {}).get("Accept", "text/plain")
        content_type = self.content_type or f"{asked}; charset=utf-8"
        return TextResponse(url=url, status=200, content_type=content_type, text=text)

    async def get_json(self, *args: Any, **kwargs: Any) -> JsonValue:
        raise AssertionError("cite only uses get_text")

    async def post_json(self, *args: Any, **kwargs: Any) -> JsonValue:
        raise AssertionError("cite only uses get_text")


async def refuse(url: str, headers: Mapping[str, str]) -> str:
    raise HttpError(ErrorCode.UPSTREAM_ERROR, status=500)


def ra_reply(doi: str, agency: str) -> str:
    """``doi.org``'s registration agency reply for ``doi``."""
    return json.dumps([{"DOI": doi, "RA": agency}])


def via_agency(
    answer: Callable[[str, Mapping[str, str]], Awaitable[str]], agency: str = "Crossref"
) -> Callable[[str, Mapping[str, str]], Awaitable[str]]:
    """``answer`` for the agency's negotiation service, after ``doi.org`` names ``agency``."""

    async def scripted(url: str, headers: Mapping[str, str]) -> str:
        prefix = "https://doi.org/ra/"
        if url.startswith(prefix):
            return ra_reply(url.removeprefix(prefix), agency)
        return await answer(url, headers)

    return scripted


class Resolver:
    """``get_work`` stand-in: works by id, or the error each id should raise."""

    def __init__(
        self, works: Mapping[str, Work] | None = None, errors: Mapping[str, ErrorCode] = {}
    ) -> None:
        self.works = dict(works or {})
        self.errors = dict(errors)
        self.calls: list[str] = []

    async def __call__(self, id: str) -> tuple[Work, list[SourceStatus]]:
        self.calls.append(id)
        if id in self.works:
            return self.works[id], []
        code = self.errors.get(id, ErrorCode.NOT_FOUND)
        raise WorkLookupError(code, "no record", [], retryable=code is not ErrorCode.NOT_FOUND)


def service(
    store: CacheStore,
    http: Any = None,
    resolve: Resolver | None = None,
    **options: Any,
) -> CiteService:
    return CiteService(store, http or ScriptedHttp(refuse), resolve or Resolver(), **options)


async def test_formats_snapshot_and_unknown_rejected(store: CacheStore) -> None:
    """@spec SRCH-32: cite exports BibTeX, CSL-JSON, RIS and text from the stored CSL
    snapshot for works without a DOI (archived or discarded ones too), and rejects an
    unknown format or style before any lookup."""
    http = ScriptedHttp(refuse)
    resolve = Resolver()
    cite = service(store, http, resolve)
    ids = ["arXiv:2401.00001", "hdl:1234/5678"]

    bib, warnings = await cite.cite(ids, format="bibtex")
    assert warnings == []
    assert [(i.id, i.work_id, i.source) for i in bib.items] == [
        ("arXiv:2401.00001", "w2", "csl_snapshot"),
        ("hdl:1234/5678", "w3", "csl_snapshot"),
    ]
    assert (bib.format, bib.style, bib.missing) == ("bibtex", None, [])
    assert bib.items[0].text == (
        "@misc{lee2024,\n"
        "  author = {Lee, Ann},\n"
        "  title = {A preprint without a DOI},\n"
        "  year = {2024},\n"
        "  url = {https://arxiv.org/abs/2401.00001}\n"
        "}"
    )
    assert bib.items[1].text.startswith("@book{whoteam2019,\n  author = {{WHO Team}},")
    assert "  publisher = {Pub Co}" in bib.items[1].text

    csl, _ = await cite.cite(ids, format="csl-json")
    assert [json.loads(i.text) for i in csl.items] == [PREPRINT, DISCARDED]

    ris, _ = await cite.cite(ids, format="ris")
    assert ris.items[0].text == (
        "TY  - GEN\n"
        "AU  - Lee, Ann\n"
        "TI  - A preprint without a DOI\n"
        "PY  - 2024\n"
        "UR  - https://arxiv.org/abs/2401.00001\n"
        "ER  -"
    )
    assert ris.items[1].text.splitlines()[:3] == [
        "TY  - BOOK",
        "AU  - WHO Team",
        ("TI  - A book whose files were discarded"),
    ]

    text, _ = await cite.cite(ids, format="text", style="apa")
    assert (text.format, text.style) == ("text", "apa")
    assert text.items[0].text == (
        "Lee, A. (2024). A preprint without a DOI. https://arxiv.org/abs/2401.00001"
    )
    assert all(i.source == "csl_snapshot" for i in text.items)

    # Nothing above had a DOI, so doi.org was never asked and no source was resolved.
    assert http.calls == [] and resolve.calls == []

    for bad in ({"format": "endnote"}, {"style": "vancouver"}, {"format": "text", "style": ""}):
        with pytest.raises(ToolError) as caught:
            await cite.cite(["doi:10.1234/abc"], **bad)
        assert caught.value.code is ErrorCode.INVALID_ARGUMENT
    assert http.calls == [] and resolve.calls == []


async def test_text_style_csl_processor(store: CacheStore) -> None:
    """@spec SRCH-32: the text format renders each of the five named styles with the
    pure-Python CSL processor and its bundled styles."""
    cite = service(store, doi_negotiation=False)
    rendered: dict[str, str] = {}
    for style in STYLES:
        result, _ = await cite.cite(["doi:10.1234/abc"], format="text", style=style)
        (item,) = result.items
        assert item.source == "csl_snapshot"
        assert "Smith" in item.text and "Deep learning for cats" in item.text
        assert "2020" in item.text
        rendered[style] = item.text
    assert rendered["apa"] == (
        "Smith, J. Q., & Doe, J. (2020). Deep learning for cats. Journal of Cats, 12(3), "
        "1\u201310. https://doi.org/10.1234/abc"
    )
    assert rendered["ieee"].startswith("[1] J. Q. Smith and J. Doe, “Deep learning for cats”")
    assert rendered["chicago-author-date"].startswith("Smith, Jane Q., and John Doe. 2020.")
    assert rendered["mla"].startswith("Smith, Jane Q., and John Doe. “Deep learning")
    assert rendered["harvard"].startswith("Smith, J.Q. and Doe, J. (2020)")
    assert len(set(rendered.values())) == len(STYLES)


async def test_text_styles_format_the_batch_as_one_bibliography(store: CacheStore) -> None:
    """@spec SRCH-32: several works in one text call form one bibliography in the named
    style: same author and year get year suffixes (APA, Chicago, Harvard) and IEEE numbers
    the entries in the order given; an item the processor rejects costs only itself."""
    await put_work(
        store.db,
        "w4",
        dict(ARTICLE, id="w4", title="A second paper"),
        (
            "arxiv",
            "2001.00002",
        ),
    )
    cite = service(store, doi_negotiation=False)
    ids = ["doi:10.1234/abc", "arxiv:2001.00002", "arxiv:2401.00001"]
    expected = {
        "apa": ["(2020a)", "(2020b)", "(2024)"],
        "chicago-author-date": ["2020a.", "2020b.", "2024."],
        "harvard": ["(2020a)", "(2020b)", "(2024)"],
        "ieee": ["[1] ", "[2] ", "[3] "],
    }
    for style, marks in expected.items():
        result, _ = await cite.cite(ids, format="text", style=style)
        assert [i.id for i in result.items] == ids
        for item, mark in zip(result.items, marks, strict=True):
            assert mark in item.text, (style, item.text)
    assert [t.startswith("[") for t in format_text([ARTICLE], "ieee") if t] == [True]

    broken: dict[str, JsonValue] = {"type": "article", "author": "not a list"}
    texts = format_text([ARTICLE, broken, dict(ARTICLE, title="A second paper")], "apa")
    assert texts[1] is None
    assert texts[0] is not None and "(2020a)" in texts[0]
    assert texts[2] is not None and "(2020b)" in texts[2]


def test_every_style_has_a_bundled_csl_file() -> None:
    """The four styles citeproc-py does not ship are files in ``services/csl_styles``."""
    folder = Path(cite_module.__file__).parent / "csl_styles"
    assert sorted(p.stem for p in folder.glob("*.csl")) == sorted(
        set(STYLES) - set(cite_module._CITEPROC_BUILTIN)
    )


def registry_with_resolver() -> SourceRegistry:
    def no_context(spec: SourceSpec) -> SourceContext:
        raise AssertionError("a helper spec builds no adapter")

    return SourceRegistry(
        OfflineSettings(),
        no_context,
        has_credential=lambda name: True,
        modules=["research_mcp.sources.doi_resolver"],
    )


class Body(httpx.AsyncByteStream):
    """A body that arrives unread, as from a network transport."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.data


class Recorder:
    def __init__(self) -> None:
        self.calls: list[CallRecord] = []

    def record(self, call: CallRecord) -> None:
        self.calls.append(call)


class NoCredentials:
    def secret_for(self, source: str) -> None:
        return None


async def test_doi_negotiation_uses_doi_resolver(store: CacheStore) -> None:
    """@spec SRCH-32: a work with a DOI is formatted by content negotiation at its
    registration agency, named by doi.org, through the ``doi_resolver`` helper spec (hosts
    ``doi.org``, ``api.crossref.org`` and ``api.datacite.org`` only, issue #78; its own rate
    limit), and the helper is never a listed or selectable source."""
    assert doi_resolver.SPEC.id == "doi_resolver"
    assert Capability.SEARCH not in doi_resolver.SPEC.capabilities
    registry = registry_with_resolver()
    policy = registry.policy("doi_resolver")
    assert policy.hosts == frozenset({"doi.org", "api.crossref.org", "api.datacite.org"})
    assert policy.rate == RateSpec(rps=2, burst=2, concurrency=2)
    assert [h.id for h in registry.helpers()] == ["doi_resolver"]
    assert registry.all() == [] and registry.view() == []
    assert registry.get("doi_resolver") is None

    seen: list[httpx.Request] = []
    bibtex = "@article{Smith_2020, title={Deep learning for cats}, author={Smith, Jane}}"

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if request.url.host == "doi.org" and path.startswith("/ra/"):
            doi = path.removeprefix("/ra/")
            agency = "DataCite" if doi.startswith("10.5555/") else "Crossref"
            body = Body(ra_reply(doi, agency).encode())
            return httpx.Response(200, headers={"content-type": "application/json"}, stream=body)
        body = Body(f" {bibtex}\n".encode())
        content_type = request.headers["accept"]
        return httpx.Response(200, headers={"content-type": content_type}, stream=body)

    clock = FakeClock(T0)
    sink = Recorder()
    client = HttpClient(
        registry,
        NoCredentials(),
        sink,
        clock,
        FakeSleeper(clock),
        None,
        transport=httpx.MockTransport(handler),
    )
    resolve = Resolver()
    cite = CiteService(store, client, resolve, doi_negotiation=True)
    try:
        # Stored (w1) and not stored: both have a DOI, so both are negotiated.
        result, warnings = await cite.cite(
            ["https://doi.org/10.1234/ABC", "doi:10.5555/new(1)z"], format="bibtex"
        )
        text, _ = await cite.cite(["doi:10.1234/abc"], format="text", style="mla")
        # Another agency's service (doi.org redirects DataCite DOIs there) stays blocked.
        with pytest.raises(HttpError) as blocked:
            await client.get_text("https://data.crosscite.org/10.1/x", source="doi_resolver")
    finally:
        await client.aclose()
    assert blocked.value.code is ErrorCode.BLOCKED_BY_POLICY
    assert warnings == [] and resolve.calls == []
    assert [(i.work_id, i.source, i.text) for i in result.items] == [
        ("w1", "doi_negotiation", bibtex),
        (None, "doi_negotiation", bibtex),
    ]
    assert text.items[0].source == "doi_negotiation"
    asked = sorted((r.url.host, r.url.raw_path.decode(), r.headers["accept"]) for r in seen)
    assert asked == [
        ("api.crossref.org", "/v1/works/10.1234%2Fabc/transform", "application/x-bibtex"),
        (
            "api.crossref.org",
            "/v1/works/10.1234%2Fabc/transform",
            "text/x-bibliography; style=modern-language-association",
        ),
        ("api.datacite.org", "/dois/10.5555/new%281%29z", "application/x-bibtex"),
        ("doi.org", "/ra/10.1234/abc", "application/json"),
        ("doi.org", "/ra/10.1234/abc", "application/json"),
        ("doi.org", "/ra/10.5555/new%281%29z", "application/json"),
    ]
    assert {c.source for c in sink.calls} == {"doi_resolver"}


async def test_accept_header_of_each_format(store: CacheStore) -> None:
    """Each format asks the agency for its own media type; CSL-JSON is checked to be JSON."""
    csl = json.dumps({"type": "article-journal", "title": "Deep learning for cats"})

    async def answer(url: str, headers: Mapping[str, str]) -> str:
        return csl if "csl+json" in headers["Accept"] else "TY  - JOUR\nER  - "

    http = ScriptedHttp(via_agency(answer))
    cite = service(store, http, doi_negotiation=True)
    for format in ("csl-json", "ris"):
        result, warnings = await cite.cite(["doi:10.1234/abc"], format=format)
        assert result.items[0].source == "doi_negotiation" and warnings == []
    assert result.items[0].text == "TY  - JOUR\nER  -"
    negotiated = [c for c in http.calls if "/ra/" not in c[0]]
    assert [c[2]["Accept"] for c in negotiated] == [
        "application/vnd.citationstyles.csl+json",
        "application/x-research-info-systems",
    ]
    assert {(c[0], c[1]) for c in negotiated} == {
        ("https://api.crossref.org/v1/works/10.1234%2Fabc/transform", "doi_resolver")
    }


async def test_failed_negotiation_falls_back_to_the_snapshot(store: CacheStore) -> None:
    """A failed, empty or malformed negotiation, or one past the deadline, formats from the
    CSL snapshot and says so in a warning; a DOI with no record anywhere is missing."""

    async def nothing(url: str, headers: Mapping[str, str]) -> str:
        return "   "

    async def not_json(url: str, headers: Mapping[str, str]) -> str:
        return "<html>moved</html>"

    async def slow(url: str, headers: Mapping[str, str]) -> str:
        await anyio.sleep(5)
        return "late"

    cases: list[tuple[Callable[[str, Mapping[str, str]], Awaitable[str]], str]] = [
        (refuse, "bibtex"),
        (nothing, "ris"),
        (not_json, "csl-json"),
        (slow, "bibtex"),
    ]
    for answer, format in cases:
        cite = service(store, ScriptedHttp(answer), deadline_s=0.05, doi_negotiation=True)
        result, warnings = await cite.cite(["doi:10.1234/abc", "doi:10.9999/none"], format=format)
        assert [(i.work_id, i.source) for i in result.items] == [("w1", "csl_snapshot")]
        assert result.missing == ["doi:10.9999/none"]
        assert warnings == [
            "DOI content negotiation failed for 1 item(s); they were formatted from the CSL "
            "snapshot"
        ]


async def test_negotiation_off_formats_locally_with_a_warning(store: CacheStore) -> None:
    """With ``cite.doi_negotiation`` off, ``doi_resolver`` is never called (LLD 7.2)."""
    http = ScriptedHttp(refuse)
    cite = service(store, http, doi_negotiation=False)
    result, warnings = await cite.cite(["doi:10.1234/abc", "arxiv:2401.00001"])
    assert [i.source for i in result.items] == ["csl_snapshot", "csl_snapshot"]
    assert result.items[0].text.startswith("@article{smith2020,")
    assert http.calls == []
    assert warnings == [
        "DOI content negotiation is off (cite.doi_negotiation); 1 item(s) with a DOI were "
        "formatted from the CSL snapshot"
    ]


async def test_negotiation_is_on_by_default(store: CacheStore) -> None:
    """@spec SRCH-32: ``cite.doi_negotiation`` is on by default now that ``doi_resolver``
    may reach Crossref and DataCite (LLD-search-v5 7.2, issue #78): a work with a DOI is
    formatted by its agency, found through ``doi.org``. Turned off, ``doi_resolver`` is
    never called."""
    bibtex = "@article{Smith_2020, title={Deep learning for cats}}"

    async def answer(url: str, headers: Mapping[str, str]) -> str:
        return bibtex

    on = ScriptedHttp(via_agency(answer))
    result, warnings = await CiteService(store, on, Resolver()).cite(["doi:10.1234/abc"])
    assert [(i.source, i.text) for i in result.items] == [("doi_negotiation", bibtex)]
    assert warnings == []
    assert [(c[0], c[1]) for c in on.calls] == [
        ("https://doi.org/ra/10.1234/abc", "doi_resolver"),
        ("https://api.crossref.org/v1/works/10.1234%2Fabc/transform", "doi_resolver"),
    ]

    off = ScriptedHttp(refuse)
    result, warnings = await CiteService(store, off, Resolver(), doi_negotiation=False).cite(
        ["doi:10.1234/abc"]
    )
    assert [(i.work_id, i.source) for i in result.items] == [("w1", "csl_snapshot")]
    assert off.calls == []


async def test_only_crossref_and_datacite_are_asked(store: CacheStore) -> None:
    """@spec SRCH-32: a DOI whose agency is not Crossref or DataCite, or for which doi.org
    names no agency, is never sent anywhere else: it is formatted from the CSL snapshot
    with the negotiation warning (PLAT-FR-33, issue #78)."""

    async def answer(url: str, headers: Mapping[str, str]) -> str:
        raise AssertionError(f"asked {url}")

    for agency in ("mEDRA", "JaLC", "KISTI", "Airiti", "CNKI", "OP", "crossref"):
        http = ScriptedHttp(via_agency(answer, agency))
        result, warnings = await service(store, http).cite(["doi:10.1234/abc"])
        assert [(i.work_id, i.source) for i in result.items] == [("w1", "csl_snapshot")]
        assert [c[0] for c in http.calls] == ["https://doi.org/ra/10.1234/abc"]
        assert warnings == [
            "DOI content negotiation failed for 1 item(s); they were formatted from the CSL "
            "snapshot"
        ]


async def test_reply_of_another_media_type_is_not_a_citation(store: CacheStore) -> None:
    """@spec SRCH-32: an agency reply whose media type is not the one asked for (a JSON:API
    metadata record, an HTML page) is not taken as the citation; the item is formatted from
    the CSL snapshot with the negotiation warning."""

    async def answer(url: str, headers: Mapping[str, str]) -> str:
        if url.startswith("https://doi.org/ra/"):
            return ra_reply(url.removeprefix("https://doi.org/ra/"), "DataCite")
        return json.dumps({"data": {"id": "10.1234/abc", "type": "dois"}})

    for format in ("bibtex", "csl-json", "ris", "text"):
        http = ScriptedHttp(answer, content_type="application/vnd.api+json; charset=utf-8")
        result, warnings = await service(store, http).cite(["doi:10.1234/abc"], format=format)
        assert [(i.work_id, i.source) for i in result.items] == [("w1", "csl_snapshot")]
        assert warnings == [
            "DOI content negotiation failed for 1 item(s); they were formatted from the CSL "
            "snapshot"
        ]


def test_agency_url() -> None:
    """@spec SRCH-32: the agency reply maps to Crossref's or DataCite's negotiation URL,
    with the DOI quoted; anything else, including a reply for another DOI, maps to none."""
    doi = "10.1234/a#b?c"
    assert agency_url(doi, ra_reply(doi, "Crossref")) == (
        "https://api.crossref.org/v1/works/10.1234%2Fa%23b%3Fc/transform"
    )
    assert agency_url(doi, ra_reply(doi, "DataCite")) == (
        "https://api.datacite.org/dois/10.1234/a%23b%3Fc"
    )
    assert agency_url("10.1/x", ra_reply("10.1/X", "Crossref")) is not None
    for reply in (
        ra_reply("10.9/other", "Crossref"),
        json.dumps([{"DOI": doi, "status": "DOI does not exist"}]),
        json.dumps([{"DOI": doi, "RA": "Crossref"}, {"DOI": doi, "RA": "DataCite"}]),
        json.dumps({"DOI": doi, "RA": "Crossref"}),
        "<html>moved</html>",
        "",
    ):
        assert agency_url(doi, reply) is None


def resolved_work() -> Work:
    return Work(
        ids=[Identifier("pmid", "123456"), Identifier("doi", "10.7777/resolved")],
        title=Untrusted(source="pubmed", content="A resolved work"),
        authors=[Author(name="Ada Lovelace", family="Lovelace")],
        year=2021,
        venue="Analytical Notes",
        work_type="journal-article",
        abstract=None,
        oa_locations=[],
        found_in=["pubmed"],
    )


async def test_unstored_ids_resolve_through_get_work(store: CacheStore) -> None:
    """A work that is not stored is resolved by ``get_work`` and formatted from ``to_csl``,
    after negotiating the DOI it turns out to have; unknown ids go to ``missing`` and an
    outage says so."""
    seen: list[str] = []

    async def answer(url: str, headers: Mapping[str, str]) -> str:
        seen.append(url)
        raise HttpError(ErrorCode.UPSTREAM_TIMEOUT)

    resolve = Resolver(
        {"pmid:123456": resolved_work()},
        errors={"pmid:999": ErrorCode.UPSTREAM_ERROR},
    )
    cite = service(store, ScriptedHttp(answer), resolve, doi_negotiation=True)
    result, warnings = await cite.cite(["pmid:123456", "pmid:404", "pmid:999"], format="ris")
    assert [(i.id, i.work_id, i.source) for i in result.items] == [
        ("pmid:123456", None, "csl_snapshot")
    ]
    assert "TI  - A resolved work" in result.items[0].text
    assert "DO  - 10.7777/resolved" in result.items[0].text
    assert seen == ["https://doi.org/ra/10.7777/resolved"]
    assert result.missing == ["pmid:404", "pmid:999"]
    assert sorted(resolve.calls) == ["pmid:123456", "pmid:404", "pmid:999"]
    assert warnings == [
        "DOI content negotiation failed for 1 item(s); they were formatted from the CSL snapshot",
        "1 id(s) could not be looked up because no source could be reached; they are listed "
        "as missing",
    ]


async def test_text_without_the_cite_extra(store: CacheStore) -> None:
    """Without citeproc-py, ``text`` is an error naming the install command and the other
    formats still work."""
    cite = service(store, text_available=lambda: False)
    with pytest.raises(ToolError) as caught:
        await cite.cite(["arxiv:2401.00001"], format="text")
    assert caught.value.code is ErrorCode.UNCONFIGURED
    assert INSTALL_HINT in caught.value.message
    result, _ = await cite.cite(["arxiv:2401.00001"], format="bibtex")
    assert result.items[0].text.startswith("@misc{lee2024,")
    assert cite_module.citeproc_installed()


async def test_unformattable_item_is_missing_with_a_warning(store: CacheStore) -> None:
    """An item the CSL processor cannot format costs only itself."""

    def formatter(items: Any, style: str) -> list[str | None]:
        return [None, "Lee, A. (2024)."]

    cite = service(store, text_formatter=formatter, doi_negotiation=False)
    result, warnings = await cite.cite(["doi:10.1234/abc", "arxiv:2401.00001"], format="text")
    assert [i.id for i in result.items] == ["arxiv:2401.00001"]
    assert result.missing == ["doi:10.1234/abc"]
    assert warnings == [
        "1 item(s) could not be formatted in this style; they are listed as missing"
    ]
    (odd,) = format_text([{"type": "article", "author": "not a list", "issued": 7}], "apa")
    assert odd is None


async def test_arguments_rejected_before_any_lookup(store: CacheStore) -> None:
    """No ids, too many ids and an id that does not parse fail before any lookup."""
    http = ScriptedHttp(refuse)
    resolve = Resolver()
    cite = service(store, http, resolve)
    with pytest.raises(ToolError) as caught:
        await cite.cite([])
    assert caught.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(ToolError) as caught:
        await cite.cite([f"doi:10.1/{n}" for n in range(101)])
    assert caught.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(IdentifierError):
        await cite.cite(["doi:10.1234/abc", "../../etc/passwd"])
    assert http.calls == [] and resolve.calls == []


async def test_collection_members_are_cited(store: CacheStore) -> None:
    """A collection's members (work ids) join the ids, each work once; without the collection
    service a collection is ``unconfigured``."""
    asked: list[str] = []

    async def members(name: str) -> list[str]:
        asked.append(name)
        return ["w2", "w1", "w2"]

    cite = service(store, collection_members=members, doi_negotiation=False)
    result, _ = await cite.cite(["doi:10.1234/abc"], collection="thesis", format="csl-json")
    assert [i.id for i in result.items] == ["doi:10.1234/abc", "w2"]
    assert asked == ["thesis"]
    only, _ = await cite.cite(collection="thesis", format="csl-json")
    assert [i.work_id for i in only.items] == ["w2", "w1"]
    with pytest.raises(ToolError) as caught:
        await service(store).cite(collection="thesis")
    assert caught.value.code is ErrorCode.UNCONFIGURED


async def test_cite_collection_exports_every_item(store: CacheStore) -> None:
    """@spec CACHE-63: every member of the collection is exported, in the order added."""
    lifecycle = LifecycleService(store.db, clock=FakeClock(T0), settings=CacheSettings())
    await lifecycle.collections("create", "thesis", ["w3", "arxiv:2401.00001", "w1"])
    resolve = Resolver()
    http = ScriptedHttp(via_agency(refuse))
    members = CollectionsRepo(store.db).members
    cite = service(store, http, resolve, collection_members=members)

    for format in ("bibtex", "csl-json", "ris"):
        result, _ = await cite.cite(collection="thesis", format=format)
        assert [(i.id, i.work_id) for i in result.items] == [
            ("w3", "w3"),
            ("w2", "w2"),
            ("w1", "w1"),
        ]
        assert result.missing == []
    assert resolve.calls == []
    # A member with a DOI is still negotiated.
    assert any("10.1234" in url for url, _, _ in http.calls)

    with pytest.raises(ToolError) as caught:
        await cite.cite(collection="nope")
    assert caught.value.code is ErrorCode.NOT_FOUND
    off = service(store, collection_members=members, collections_enabled=False)
    with pytest.raises(ToolError) as caught:
        await off.cite(["doi:10.1234/abc"], collection="thesis")
    assert caught.value.code is ErrorCode.DISABLED
    plain, _ = await off.cite(["doi:10.1234/abc"])
    assert len(plain.items) == 1


async def test_collection_member_without_a_snapshot_is_missing(store: CacheStore) -> None:
    """@spec CACHE-63: a member with no row or no CSL object is listed as missing and is never
    looked up as an identifier."""
    async with store.db.write() as conn:
        await conn.execute("UPDATE works SET csl_json = '[]' WHERE work_id = 'w3'")

    async def members(name: str) -> list[str]:
        return ["w1", "gone", "w3"]

    resolve = Resolver()
    cite = service(store, resolve=resolve, collection_members=members, doi_negotiation=False)
    result, _ = await cite.cite(collection="thesis", format="csl-json")
    assert resolve.calls == []
    assert [i.work_id for i in result.items] == ["w1"]
    assert result.missing == ["gone", "w3"]


@pytest.mark.parametrize("enabled", [True, False])
async def test_built_app_cites_a_collection(tmp_path: Path, enabled: bool) -> None:
    """@spec CACHE-63: ``build_app`` gives ``cite`` the collections and their feature flag."""
    settings = OfflineSettings(
        paths={
            "state_dir": tmp_path / "state",
            "data_dir": tmp_path / "state" / "cache",
            "model_cache_dir": tmp_path / "models",
            "log_dir": tmp_path / "logs",
        },
        cite={"doi_negotiation": False},
        cache={"collections_enabled": enabled},
    )
    settings.paths.create_directories()
    clock = FakeClock(T0)
    app = build_app(
        settings,
        secrets=FakeProvider({"DAEMON_TOKEN": "daemon-token-0123456789abcdefghijklmnopqrstuv"}),
        adapters=[],
        clock=clock,
        sleeper=FakeSleeper(clock),
        notifier=FakeNotifier(),
    )
    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        db = runtime.cache.db
        await put_work(db, "w1", ARTICLE)
        await LifecycleService(db, clock=clock, settings=CacheSettings()).collections(
            "create", "thesis", ["w1"]
        )
        if enabled:
            result, _ = await runtime.services.cite.cite(collection="thesis")
            assert [i.work_id for i in result.items] == ["w1"]
        else:
            with pytest.raises(ToolError) as caught:
                await runtime.services.cite.cite(collection="thesis")
            assert caught.value.code is ErrorCode.DISABLED


def test_serializers_escape_and_stay_on_one_line() -> None:
    """Values cannot break out of a BibTeX field or start a new RIS tag."""
    item: dict[str, JsonValue] = {
        "type": "chapter",
        "title": "Braces } and {50% & $x_1$}\nTY  - JOUR",
        "author": [{"family": "Müller", "given": "Jürgen"}, {"literal": "Team {A}"}],
        "editor": [{"family": "Ed", "given": ""}],
        "container-title": "Big Book",
        "page": "5\u20139",
        "publisher": "Back\\slash ~ ^",
        "issued": {"date-parts": [["1999"]]},
    }
    bib = to_bibtex(item, "muller1999")
    assert bib.startswith("@incollection{muller1999,\n")
    assert "  author = {Müller, Jürgen and {Team \\{A\\}}}," in bib
    assert "  editor = {Ed}," in bib
    assert "  title = {Braces \\} and \\{50\\% \\& \\$x\\_1\\$\\} TY - JOUR}," in bib
    assert "  booktitle = {Big Book}," in bib
    assert "  pages = {5--9}," in bib
    assert (
        "  publisher = {Back\\textbackslash{}slash \\textasciitilde{} \\textasciicircum{}}" in bib
    )
    ris = to_ris(item)
    assert ris.splitlines() == [
        "TY  - CHAP",
        "AU  - Müller, Jürgen",
        "AU  - Team {A}",
        "ED  - Ed",
        "TI  - Braces } and {50% & $x_1$} TY - JOUR",
        "T2  - Big Book",
        "PY  - 1999",
        "SP  - 5",
        "EP  - 9",
        "PB  - Back\\slash ~ ^",
        "ER  -",
    ]
    assert to_bibtex({}, "item") == "@misc{item\n}"
    assert to_ris({"author": "x", "issued": {"date-parts": [[True]]}}) == "TY  - GEN\nER  -"


async def test_bibtex_keys_are_unique_in_one_result(store: CacheStore, tmp_path: Path) -> None:
    """Two works by the same first author in the same year get ``a`` and ``b`` suffixes."""
    db = store.db
    twin = dict(ARTICLE, id="w4", title="A second paper")
    await put_work(db, "w4", twin, ("arxiv", "2001.00002"))
    cite = service(store, doi_negotiation=False)
    result, _ = await cite.cite(["doi:10.1234/abc", "arxiv:2001.00002"])
    assert [i.text.splitlines()[0] for i in result.items] == [
        "@article{smith2020,",
        "@article{smith2020a,",
    ]


def test_generated_bibtex_keys_never_collide() -> None:
    """A suffixed key that equals another work's own key is skipped."""
    itema: dict[str, JsonValue] = {"author": [{"family": "Itema"}]}
    assert _bibtex_keys([{}, {}, itema]) == ["item", "itema", "itemaa"]
    assert _bibtex_keys([itema, {}, {}]) == ["itema", "item", "itemb"]
