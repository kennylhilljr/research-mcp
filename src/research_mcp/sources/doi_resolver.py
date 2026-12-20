"""The ``doi_resolver`` helper spec: the hosts and rate limit of ``cite``'s DOI content
negotiation (LLD-search-v5 4, 5.9; LLD-sources-v3 5.13; owner decisions, 2026-10-22 and
2026-12-19, GitHub issue #78).

``doi.org`` names the registration agency of a DOI; the citation itself comes from that
agency's negotiation service, and only Crossref's and DataCite's are allowed (PLAT-FR-33).

A helper, not a source: the module has a ``SPEC`` and no ``ADAPTER``, so the registry gives
``policy("doi_resolver")`` to the HTTP client and never lists, selects or checks it (the
M1-02 mechanism). It has no search capability and sits outside the 45-source inventory.
"""

from __future__ import annotations

import functools

from research_mcp.core.specs import RateSpec
from research_mcp.sources.base import Capability, SourceSpec

HOST = "doi.org"
CROSSREF_HOST = "api.crossref.org"
DATACITE_HOST = "api.datacite.org"


@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import, for the reason given in sources/crossref.py (PLAT-3).
    return SourceSpec(
        id="doi_resolver",
        title="DOI resolver (content negotiation for cite)",
        # [assumption] LLD-sources-v3 5.13: group ``reference``, hidden from list_sources.
        group="reference",
        capabilities=frozenset({Capability.GET}),
        id_schemes=frozenset({"doi"}),
        hosts=frozenset({HOST, CROSSREF_HOST, DATACITE_HOST}),
        auth=None,
        # doi.org publishes no fixed limit; one conservative rate for all three hosts
        # [assumption].
        rate=RateSpec(rps=2, burst=2, concurrency=2),
        docs_url="https://citation.doi.org/docs.html",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
