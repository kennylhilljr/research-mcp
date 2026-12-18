"""Every upstream endpoint v1 calls maps to a registered v2 source; v1's defaults ship.

SRC-26 (SRC-FR-17, SRC-FR-18; LLD-sources-v3 3.3). ``V1_ENDPOINTS`` lists each upstream
base URL the v1 server calls (read from the read-only v1 source), the v1 tools that call
it and the v2 source that serves it. The ``sources=[...]`` names of the MIGRATION tool map
(LLD-migration-v2 2, MIGRATION-v2 4) are read from that document, so the map in the doc
and the registry cannot drift apart. The one substitution (PRD-sources-v5 1.3, "Removed
from v1"): v1's undocumented AWS docs and Microsoft Learn site-search endpoints are served
by the vendors' official MCP servers, ``aws_knowledge`` and ``ms_learn``.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import pytest

from research_mcp.settings import Settings
from research_mcp.sources.base import Capability, SourceContext, SourceSpec
from research_mcp.sources.mcp_upstream import UpstreamMcpAdapter
from research_mcp.sources.registry import SourceRegistry

ROOT = Path(__file__).resolve().parents[3]
TOOL_MAP_DOC = ROOT / "docs" / "lld" / "LLD-migration-v2.md"

Kind = Literal["api", "fulltext", "substitution", "helper"]


@dataclass(frozen=True)
class V1Endpoint:
    """One upstream endpoint of v1 and the v2 source that serves it.

    ``api``: the v2 source calls the same service; ``host`` is the host it calls today
    (the v1 host unless the provider moved the API). ``fulltext``: a download link v1
    built itself; in v2 the source returns it as a full-text candidate and the downloader
    fetches it. ``substitution``: the AWS and Microsoft Learn replacement. ``helper``: a
    non-searching helper spec outside the catalog (LLD-sources-v3 5.13).
    """

    url: str
    v1_tools: tuple[str, ...]
    source: str
    kind: Kind = "api"
    host: str | None = None

    @property
    def v2_host(self) -> str:
        return self.host or urlsplit(self.url).hostname or ""


V1_ENDPOINTS: tuple[V1Endpoint, ...] = (
    V1Endpoint(
        "http://export.arxiv.org/api/query", ("search_arxiv", "get_paper_metadata"), "arxiv"
    ),
    V1Endpoint("https://arxiv.org/pdf", ("download_paper",), "arxiv", "fulltext"),
    V1Endpoint(
        "https://api.semanticscholar.org/graph/v1",
        ("search_semantic_scholar", "get_semantic_scholar_paper", "get_citations"),
        "semantic_scholar",
    ),
    V1Endpoint("https://api.crossref.org/works", ("search_crossref", "resolve_doi"), "crossref"),
    V1Endpoint("https://api.crossref.org/works", ("check_retractions",), "crossref_updates"),
    V1Endpoint("https://api.datacite.org/dois", ("resolve_doi",), "datacite"),
    V1Endpoint("https://api.unpaywall.org/v2", ("download_paper_by_doi",), "unpaywall", "fulltext"),
    V1Endpoint("https://doi.org", ("get_doi_citation",), "doi_resolver", "helper"),
    V1Endpoint(
        "https://api.openalex.org",
        ("search_openalex", "get_openalex_work", "search_openalex_authors", "check_retractions"),
        "openalex",
    ),
    V1Endpoint(
        "https://share.osf.io/api/v3/index-card-search", ("search_osf", "search_psyarxiv"), "osf"
    ),
    V1Endpoint("https://osf.io/download", ("search_osf",), "osf", "fulltext"),
    V1Endpoint(
        "https://api.core.ac.uk/v3", ("search_core", "get_core_work", "download_core_paper"), "core"
    ),
    V1Endpoint(
        "https://dspace.mit.edu/server/api",
        ("search_mit_dspace", "get_mit_dspace_item"),
        "dspace_mit",
    ),
    V1Endpoint(
        "https://dash.harvard.edu/server/api",
        ("search_harvard_dash", "get_harvard_dash_item"),
        "dspace_harvard",
    ),
    V1Endpoint(
        "https://ecommons.cornell.edu/server/api",
        ("search_cornell_ecommons", "get_cornell_ecommons_item"),
        "dspace_cornell",
    ),
    V1Endpoint(
        "https://repository.upenn.edu/server/api",
        ("search_penn_scholarly", "get_penn_scholarly_item"),
        "dspace_penn",
    ),
    V1Endpoint(
        "https://www.ebi.ac.uk/europepmc/webservices/rest", ("search_europe_pmc",), "europe_pmc"
    ),
    V1Endpoint(
        "https://clinicaltrials.gov/api/v2/studies", ("search_clinical_trials",), "clinical_trials"
    ),
    # The OpenCitations Index API v2 that v1 called at api.opencitations.net is served at
    # opencitations.net/index/api/v2, which the v2 adapter calls.
    V1Endpoint(
        "https://api.opencitations.net/index/v2",
        ("get_citations",),
        "opencitations",
        host="opencitations.net",
    ),
    V1Endpoint(
        "https://proxy.search.docs.aws.com/search",
        ("search_aws_docs",),
        "aws_knowledge",
        "substitution",
    ),
    V1Endpoint(
        "https://learn.microsoft.com/api/search",
        ("search_microsoft_docs",),
        "ms_learn",
        "substitution",
    ),
    V1Endpoint(
        "https://developerknowledge.googleapis.com/v1alpha",
        ("search_gcp_docs",),
        "google_devknowledge",
    ),
    V1Endpoint("https://discoveryengine.googleapis.com/v1", ("search_iam_docs",), "vertex_search"),
    V1Endpoint(
        "https://api.search.brave.com/res/v1/web/search", ("search_iam_docs",), "brave_search"
    ),
    V1Endpoint("https://serpapi.com/search.json", ("search_iam_docs",), "serpapi"),
    V1Endpoint("https://www.googleapis.com/customsearch/v1", ("search_iam_docs",), "google_pse"),
    V1Endpoint(
        "https://api.github.com",
        ("search_github_repos", "search_github_code", "fetch_github_readme"),
        "github",
    ),
    V1Endpoint(
        "https://www.keycloak.org/sitemap.xml", ("index_iam_project",), "docs_site_keycloak"
    ),
    V1Endpoint("https://www.ory.sh/sitemap.xml", ("index_iam_project",), "docs_site_ory"),
    V1Endpoint(
        "https://www.openpolicyagent.org/sitemap.xml", ("index_iam_project",), "docs_site_opa"
    ),
    V1Endpoint(
        "https://developer.hashicorp.com/vault/docs", ("index_iam_project",), "docs_site_vault"
    ),
    V1Endpoint(
        "https://syncope.apache.org/docs/4.1/reference-guide.html",
        ("index_iam_project",),
        "docs_site_syncope",
    ),
    V1Endpoint(
        "https://www.freeipa.org/page/Documentation.html",
        ("index_iam_project",),
        "docs_site_freeipa",
    ),
)

V1_DOCS = (
    "keycloak.org",
    "ory.sh",
    "supertokens.com",
    "authelia.com",
    "goauthentik.io",
    "zitadel.com",
    "logto.io",
    "casdoor.org",
    "authgear.com",
    "kanidm.github.io",
    "freeipa.org",
    "syncope.apache.org",
    "openpolicyagent.org",
    "cerbos.dev",
    "authzed.com",
    "casbin.org",
    "permify.co",
    "topaz.sh",
    "warrant.dev",
    "pomerium.com",
    "developer.hashicorp.com",
    "infisical.com",
    "webauthn.guide",
    "jwt.io",
    "datatracker.ietf.org",
    "zanzibar.academy",
)

SYNCOPE_SEEDS = [
    "https://syncope.apache.org/docs/4.1/reference-guide.html",
    "https://syncope.apache.org/docs/4.1/getting-started.html",
    "https://syncope.apache.org/docs/4.0/reference-guide.html",
    "https://syncope.apache.org/docs/4.0/getting-started.html",
]
# LLD-sources-v3 3.3: instance, allowed host, sitemap or seeds, follow links, path prefixes.
DOCS_SITES: dict[str, dict[str, Any]] = {
    "docs_site_keycloak": {
        "allowed_hosts": ["www.keycloak.org"],
        "sitemap": "https://www.keycloak.org/sitemap.xml",
        "path_prefixes": ["/docs/", "/securing-apps/", "/guides/"],
    },
    "docs_site_ory": {
        "allowed_hosts": ["www.ory.sh"],
        "sitemap": "https://www.ory.sh/sitemap.xml",
        "path_prefixes": ["/docs/"],
    },
    "docs_site_opa": {
        "allowed_hosts": ["www.openpolicyagent.org"],
        "sitemap": "https://www.openpolicyagent.org/sitemap.xml",
        "path_prefixes": ["/docs/"],
    },
    "docs_site_vault": {
        "allowed_hosts": ["developer.hashicorp.com"],
        "seed_urls": ["https://developer.hashicorp.com/vault/docs"],
        "follow_links": True,
        "path_prefixes": ["/vault/docs"],
    },
    "docs_site_syncope": {
        "allowed_hosts": ["syncope.apache.org"],
        "seed_urls": SYNCOPE_SEEDS,
        "follow_links": False,
        "path_prefixes": [urlsplit(seed).path for seed in SYNCOPE_SEEDS],
    },
    "docs_site_freeipa": {
        "allowed_hosts": ["www.freeipa.org"],
        "seed_urls": ["https://www.freeipa.org/page/Documentation.html"],
        "follow_links": True,
        "path_prefixes": ["/page/"],
    },
}
# v1's DSPACE8_REPOS base URLs; titles as the owner confirmed them on issue #44.
DSPACE = {
    "dspace_mit": ("https://dspace.mit.edu/server/api", "DSpace@MIT"),
    "dspace_harvard": ("https://dash.harvard.edu/server/api", "DASH (Harvard)"),
    "dspace_cornell": ("https://ecommons.cornell.edu/server/api", "eCommons (Cornell)"),
    "dspace_penn": ("https://repository.upenn.edu/server/api", "ScholarlyCommons at Penn"),
}


class OfflineSettings(Settings):
    """Settings from keyword arguments only (and the packaged defaults.toml)."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


def default_registry() -> SourceRegistry:
    def no_context(spec: SourceSpec) -> SourceContext:
        raise AssertionError("the v1 map test never builds an adapter")

    return SourceRegistry(OfflineSettings(), no_context, has_credential=lambda name: False)


def packaged_defaults() -> dict[str, Any]:
    text = resources.files("research_mcp.packaging").joinpath("defaults.toml").read_text("utf-8")
    return tomllib.loads(text)


def tool_map_source_ids() -> set[str]:
    """Every concrete ``sources=[...]`` id named in the MIGRATION tool map table."""
    text = TOOL_MAP_DOC.read_text(encoding="utf-8")
    start = text.index("**v1 to v2 tool map**")
    table = text[start : text.index("\n## ", start)]
    return set(re.findall(r'sources=\["([a-z][a-z0-9_]*)"\]', table))


@pytest.mark.parametrize("endpoint", V1_ENDPOINTS, ids=lambda e: f"{e.source}:{e.url}")
def test_v1_endpoint_map_with_aws_and_learn_substitution(endpoint: V1Endpoint) -> None:
    """@spec SRC-26: each v1 endpoint is served by a registered v2 source on its host.

    ``aws_knowledge`` and ``ms_learn`` replace the site-search endpoints through the
    vendors' official MCP servers; a download link is a full-text candidate of its source;
    ``doi.org`` content negotiation is the ``doi_resolver`` helper of ``cite``.
    """
    registry = default_registry()
    if endpoint.kind == "helper":
        helpers = {spec.id: spec for spec in registry.helpers()}
        assert endpoint.source in helpers, f"helper {endpoint.source} is not registered"
        assert endpoint.v2_host in helpers[endpoint.source].hosts
        return
    source = registry.get(endpoint.source)
    assert source is not None, f"{endpoint.url}: v2 source {endpoint.source} is not registered"
    spec = source.spec
    if endpoint.kind == "substitution":
        assert issubclass(source.adapter_cls, UpstreamMcpAdapter)
    elif endpoint.kind == "fulltext":
        assert Capability.FULLTEXT in spec.capabilities
    else:
        assert endpoint.v2_host in spec.hosts, f"{spec.id} does not call {endpoint.v2_host}"


def test_aws_and_learn_are_the_only_substitution() -> None:
    """@spec SRC-26: the substitution is listed and is the only one (SRC-FR-17)."""
    substituted = {e.source for e in V1_ENDPOINTS if e.kind == "substitution"}
    assert substituted == {"aws_knowledge", "ms_learn"}


def test_tool_map_names_only_registered_sources() -> None:
    """@spec SRC-26: every source the MIGRATION tool map names is registered, and every
    source it names is in the endpoint map above."""
    named = tool_map_source_ids()
    registered = {source.spec.id for source in default_registry().all()}
    assert named, "no sources=[...] found in the tool map"
    assert named <= registered, f"tool map names unregistered sources: {named - registered}"
    mapped = {e.source for e in V1_ENDPOINTS}
    assert named <= mapped, f"tool map sources missing from V1_ENDPOINTS: {named - mapped}"


def test_defaults_hold_26_domains_and_six_docs_site_instances() -> None:
    """@spec SRC-26: ``defaults.toml`` ships ``v1_docs`` and the six v1 crawl projects."""
    defaults = packaged_defaults()
    assert tuple(defaults["site_sets"]["v1_docs"]) == V1_DOCS
    assert len(V1_DOCS) == 26
    sources = defaults["sources"]
    docs_sites = {k: v for k, v in sources.items() if v.get("instance_of") == "docs_site"}
    assert sorted(docs_sites) == sorted(DOCS_SITES)
    for name, expected in DOCS_SITES.items():
        entry = docs_sites[name]
        for key, value in expected.items():
            assert entry[key] == value, f"{name}.{key}"
        assert ("sitemap" in entry) != ("seed_urls" in entry), f"{name}: sitemap or seeds"

    settings = OfflineSettings()
    assert settings.site_sets["v1_docs"] == list(V1_DOCS)


def test_defaults_hold_the_four_dspace_instances() -> None:
    """@spec SRC-26: the four DSpace repositories v1 searched, with the confirmed values."""
    sources = packaged_defaults()["sources"]
    dspace = {k: v for k, v in sources.items() if v.get("instance_of") == "dspace"}
    assert {k: (v["base_url"], v["title"]) for k, v in dspace.items()} == DSPACE
    registry = default_registry()
    for sid, (base_url, title) in DSPACE.items():
        source = registry.get(sid)
        assert source is not None
        assert source.spec.title == title
        assert source.spec.hosts == frozenset({urlsplit(base_url).hostname})
