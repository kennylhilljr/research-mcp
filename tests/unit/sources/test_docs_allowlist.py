"""The docs-site allowlist: parsed host and path matching (LLD-sources-v3 5.11; SRC-23).

Pure: no network, no clock.
"""

from __future__ import annotations

import pytest

from research_mcp.sources.docs_allowlist import (
    DocsSiteAllowlist,
    normalize_host,
    normalize_path,
)

KEYCLOAK = DocsSiteAllowlist(
    frozenset({"www.keycloak.org"}), ("/docs/", "/securing-apps/", "/guides/")
)


@pytest.mark.parametrize(
    "url",
    [
        "https://keycloak.org.evil.example/docs/",
        "https://www.keycloak.org.evil.example/docs/",
        "https://evil.example/?next=www.keycloak.org/docs/",
        "https://evil.example/www.keycloak.org/docs/",
        "https://evilwww.keycloak.org/docs/",
        "https://keycloak.org/docs/",
        "https://www.keycloak.org@evil.example/docs/",
        "https://user:pw@www.keycloak.org/docs/",
        "https://www.keycloak.org/docs/../admin",
        "https://www.keycloak.org/docs/%2e%2e/admin",
        "https://www.keycloak.org/%2e%2e/admin",
        "https://www.keycloak.org/docsx/",
        "https://www.keycloak.org/admin?path=/docs/",
        "https://www.keycloak.org/admin#/docs/",
        "http://www.keycloak.org/docs/",
        "ftp://www.keycloak.org/docs/",
        "https://www.keycloak.org:8443/docs/",
        "https://www.keycloak.org:99999/docs/",
        "https://www.keycloak.org/docs%2f..%2fadmin",
        "https://www.keycloak.org/docs/%5c..%5cadmin",
        "https://www.keycloak.org/docs\\..\\admin",
        "https://www.keycloak.org/docs/%252e%252e/admin",
        "https://www.keycloak.org/docs/\n",
        "https://www.keycloak.org/",
        "//www.keycloak.org/docs/",
        "www.keycloak.org/docs/",
        "",
    ],
)
def test_refuses_hosts_and_paths_outside_the_allowlist(url: str) -> None:
    """@spec SRC-23: Substring, userinfo, traversal, encoding, scheme and port tricks are
    refused; only the parsed host and the normalized path count."""
    assert KEYCLOAK.allows(url) is False
    assert KEYCLOAK.canonical(url) is None


@pytest.mark.parametrize(
    ("url", "canonical"),
    [
        ("https://www.keycloak.org/docs/", "https://www.keycloak.org/docs/"),
        ("https://www.keycloak.org/docs", "https://www.keycloak.org/docs"),
        ("https://www.keycloak.org/docs/latest/server_admin/", None),
        ("https://WWW.Keycloak.ORG./docs/x", "https://www.keycloak.org/docs/x"),
        ("https://www.keycloak.org:443/guides/a", "https://www.keycloak.org/guides/a"),
        ("https://www.keycloak.org/docs/./a/../b", "https://www.keycloak.org/docs/b"),
        ("https://www.keycloak.org/docs/a?q=1#top", "https://www.keycloak.org/docs/a?q=1"),
        ("https://www.keycloak.org/docs/a%20b", "https://www.keycloak.org/docs/a%20b"),
        ("https://www.keycloak.org/securing-apps/oidc", None),
    ],
)
def test_allows_https_urls_under_a_prefix(url: str, canonical: str | None) -> None:
    """@spec SRC-23: An https URL on an allowed host under a prefix at a segment boundary
    passes, and is fetched in its canonical form (no fragment, port or dot segments)."""
    assert KEYCLOAK.allows(url) is True
    assert KEYCLOAK.canonical(url) == (canonical or url)


def test_query_and_fragment_never_count() -> None:
    """@spec SRC-23: A prefix in the query or the fragment does not admit a path."""
    assert not KEYCLOAK.allows("https://www.keycloak.org/admin?/docs/")
    assert KEYCLOAK.allows("https://www.keycloak.org/docs/a?next=https://evil.example/")


def test_idna_host_matches_its_ascii_form() -> None:
    """@spec SRC-23: Hosts compare in their ASCII (IDNA) form, both in the list and the URL."""
    allowlist = DocsSiteAllowlist(frozenset({"bücher.example"}), ("/docs",))
    assert allowlist.allowed_hosts == frozenset({"xn--bcher-kva.example"})
    assert allowlist.allows("https://bücher.example/docs/a")
    assert allowlist.allows("https://xn--bcher-kva.example/docs/a")
    assert not allowlist.allows("https://bucher.example/docs/a")


def test_root_prefix_admits_every_path_on_the_host() -> None:
    allowlist = DocsSiteAllowlist(frozenset({"docs.example.org"}), ("/",))
    assert allowlist.allows("https://docs.example.org/")
    assert allowlist.allows("https://docs.example.org/any/page")
    assert not allowlist.allows("https://other.example.org/")


def test_exact_page_prefix_admits_only_that_page() -> None:
    """@spec SRC-23: A prefix naming one page (the Syncope seeds) does not admit its siblings."""
    allowlist = DocsSiteAllowlist(
        frozenset({"syncope.apache.org"}), ("/docs/4.1/reference-guide.html",)
    )
    assert allowlist.allows("https://syncope.apache.org/docs/4.1/reference-guide.html")
    assert not allowlist.allows("https://syncope.apache.org/docs/4.1/reference-guide.htmlx")
    assert not allowlist.allows(
        "https://syncope.apache.org/docs/4.1/reference-guide.html/private"
    )
    assert not allowlist.allows("https://syncope.apache.org/docs/4.1/")
    assert not allowlist.allows("https://syncope.apache.org/docs/4.1/getting-started.html")


@pytest.mark.parametrize(
    ("hosts", "prefixes"),
    [
        (frozenset(), ("/docs/",)),
        (frozenset({"www.keycloak.org"}), ()),
        (frozenset({"www.keycloak.org"}), ("docs/",)),
        (frozenset({"www.keycloak.org"}), ("/docs/../admin",)),
        (frozenset({"www.keycloak.org"}), ("/docs%2f",)),
        (frozenset({"bad host"}), ("/docs/",)),
        (frozenset({""}), ("/docs/",)),
    ],
)
def test_invalid_allowlists_are_rejected(hosts: frozenset[str], prefixes: tuple[str, ...]) -> None:
    with pytest.raises(ValueError):
        DocsSiteAllowlist(hosts, prefixes)


def test_normalize_helpers() -> None:
    assert normalize_host("Docs.Example.COM.") == "docs.example.com"
    assert normalize_host("") is None
    assert normalize_path("/a/./b/../c") == "/a/c"
    assert normalize_path("/..") == "/"
    assert normalize_path("/a/%2e%2e/b") == "/b"
    assert normalize_path("/a%2Fb") is None
    assert normalize_path("/a/%ff") is None
    assert normalize_path("") == "/"
