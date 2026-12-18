"""The medRxiv adapter: the bioRxiv ``details`` API with server ``medrxiv`` (LLD-sources-v3
5.1; PRD-sources-v5 SRC-20, catalog row 18: get and fulltext, discovery "as above").
Everything but the server name, the venue, the site and the probe DOI is ``RxivAdapter``
in ``biorxiv.py``.
"""

from __future__ import annotations

import functools

from research_mcp.sources.base import SourceSpec
from research_mcp.sources.biorxiv import RxivAdapter, rxiv_spec


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import (PLAT-3; see sources/biorxiv.py).
    return rxiv_spec("medrxiv", "medRxiv", "https://api.biorxiv.org")


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class MedrxivAdapter(RxivAdapter):
    """``RxivAdapter`` pointed at medRxiv."""

    SERVER = "medrxiv"
    VENUE = "medRxiv"
    SITE = "www.medrxiv.org"
    PROBE_DOI = "10.1101/2020.02.11.20022186"


ADAPTER = MedrxivAdapter
