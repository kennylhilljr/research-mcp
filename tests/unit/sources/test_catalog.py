"""The M1 source catalog: every row registered, in its group, with its seven fixtures.

PRD-sources-v5 1.3 lists 45 catalog rows; LLD-sources-v3 5.1 maps them to modules, with
``docs_site`` (row 34) listed through its six default instances and the four DSpace rows
as instances of one adapter. ``tests/sources/test_conformance.py`` runs the eight
conformance checks over ``SourceRegistry.all()``; this file proves that every catalog row
is in that set and has the fixtures the suite reads, so the suite covers the whole catalog
(SRC-20; M1 exit of 45 sources, PRD-v8 OUT-1).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from research_mcp.settings import Settings
from research_mcp.sources.base import SourceContext, SourceSpec
from research_mcp.sources.registry import SourceRegistry

ROOT = Path(__file__).resolve().parents[3]
SOURCES_TESTS = ROOT / "tests" / "sources"
INVENTORY = ROOT / "docs" / "generated" / "sources.md"

# PRD-sources-v5 1.3, row by row: (row, source id, group). Row 34 is the docs_site kind.
CATALOG: tuple[tuple[int, str, str], ...] = (
    (1, "arxiv", "preprints"),
    (2, "crossref", "scholarly"),
    (3, "openalex", "scholarly"),
    (4, "semantic_scholar", "scholarly"),
    (5, "datacite", "scholarly"),
    (6, "core", "scholarly"),
    (7, "unpaywall", "scholarly"),
    (8, "openaire", "scholarly"),
    (9, "doaj", "scholarly"),
    (10, "zenodo", "scholarly"),
    (11, "hal", "scholarly"),
    (12, "dblp", "scholarly"),
    (13, "orcid", "scholarly"),
    (14, "ads", "scholarly"),
    (15, "lens", "scholarly"),
    (16, "osf", "preprints"),
    (17, "biorxiv", "preprints"),
    (18, "medrxiv", "preprints"),
    (19, "ssrn", "preprints"),
    (20, "hf_papers", "preprints"),
    (21, "europe_pmc", "biomed"),
    (22, "pubmed", "biomed"),
    (23, "clinical_trials", "biomed"),
    (24, "dspace_mit", "repositories"),
    (25, "dspace_harvard", "repositories"),
    (26, "dspace_cornell", "repositories"),
    (27, "dspace_penn", "repositories"),
    (28, "ietf", "standards"),
    (29, "nist", "standards"),
    (30, "nvd", "standards"),
    (31, "aws_knowledge", "vendor_docs"),
    (32, "ms_learn", "vendor_docs"),
    (33, "google_devknowledge", "vendor_docs"),
    (34, "docs_site", "vendor_docs"),
    (35, "github", "code"),
    (36, "opencitations", "integrity"),
    (37, "crossref_updates", "integrity"),
    (38, "eric", "education"),
    (39, "vertex_search", "web"),
    (40, "brave_search", "web"),
    (41, "serpapi", "web"),
    (42, "google_pse", "web"),
    (43, "loc", "reference"),
    (44, "open_library", "reference"),
    (45, "wikipedia", "reference"),
)
# Row 34 is listed through v1's six crawl projects, the default instances (LLD 3.3).
DOCS_SITE_INSTANCES = (
    "docs_site_freeipa",
    "docs_site_keycloak",
    "docs_site_opa",
    "docs_site_ory",
    "docs_site_syncope",
    "docs_site_vault",
)
INSTANCE_KINDS = {"docs_site": DOCS_SITE_INSTANCES}
FIXTURE_NAMES = (
    "search_ok",
    "search_empty",
    "get_ok",
    "err_429",
    "err_5xx",
    "malformed",
    "oversize.marker",
)


class OfflineSettings(Settings):
    """Settings from keyword arguments only (and the packaged defaults.toml)."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


def default_registry() -> SourceRegistry:
    """The registry the daemon builds by default: every module, the default instances."""

    def no_context(spec: SourceSpec) -> SourceContext:
        raise AssertionError("the catalog test never builds an adapter")

    return SourceRegistry(OfflineSettings(), no_context, has_credential=lambda name: False)


def catalog_ids() -> list[tuple[int, str, str]]:
    """The catalog rows with each instance kind expanded to its default instances."""
    rows: list[tuple[int, str, str]] = []
    for row, sid, group in CATALOG:
        rows.extend((row, instance, group) for instance in INSTANCE_KINDS.get(sid, (sid,)))
    return rows


def fixture_names(folder: Path) -> set[str]:
    return {
        path.name if path.name == "oversize.marker" else path.name.split(".")[0]
        for path in folder.iterdir()
        if path.is_file()
    }


def test_catalog_has_45_rows() -> None:
    """@spec SRC-20: the table above is PRD-sources-v5 1.3, all 45 rows, each id once."""
    assert [row for row, _, _ in CATALOG] == list(range(1, 46))
    assert len({sid for _, sid, _ in CATALOG}) == 45


def test_45_catalog_ids_registered_each_with_seven_fixtures() -> None:
    """@spec SRC-20: every catalog source is registered in its group and has seven fixtures.

    The conformance suite is parametrized over ``SourceRegistry.all()`` and reads these
    fixtures, so every catalog adapter is conformance-checked with its own fixtures.
    """
    registry = default_registry()
    registered = {source.spec.id: source for source in registry.all()}
    missing = [sid for _, sid, _ in catalog_ids() if sid not in registered]
    assert missing == [], f"catalog sources not registered: {missing}"
    for row, sid, group in catalog_ids():
        spec = registered[sid].spec
        assert spec.group == group, f"row {row} {sid}: group {spec.group}, catalog {group}"
        folder = SOURCES_TESTS / (spec.instance_of or sid) / "fixtures"
        assert folder.is_dir(), f"row {row} {sid}: no fixtures folder {folder}"
        lacking = sorted(set(FIXTURE_NAMES) - fixture_names(folder))
        assert lacking == [], f"row {row} {sid}: missing fixtures {lacking}"
        tests = list((SOURCES_TESTS / (spec.instance_of or sid)).glob("test_*.py"))
        assert tests, f"row {row} {sid}: no test_<id>.py beside its fixtures"
    # At least 45 sources with the default configuration (LLD-sources-v3 5.1; OUT-1).
    assert len(registered) >= 45


@pytest.mark.parametrize("kind", sorted(INSTANCE_KINDS))
def test_instance_rows_are_built_from_the_default_settings(kind: str) -> None:
    """@spec SRC-20: an instance row is registered through ``defaults.toml``, not code."""
    registry = default_registry()
    built = sorted(s.spec.id for s in registry.all() if s.spec.instance_of == kind)
    assert built == sorted(INSTANCE_KINDS[kind])


def test_dspace_rows_are_instances_of_one_adapter() -> None:
    """@spec SRC-20: catalog rows 24 to 27 are four instances of the ``dspace`` kind."""
    registry = default_registry()
    dspace = sorted(s.spec.id for s in registry.all() if s.spec.instance_of == "dspace")
    assert dspace == ["dspace_cornell", "dspace_harvard", "dspace_mit", "dspace_penn"]


def test_inventory_lists_every_catalog_source() -> None:
    """@spec SRC-20: the generated inventory names every catalog source, one row each."""
    text = INVENTORY.read_text(encoding="utf-8")
    rows = text.split("| --- |", 1)[1]  # the table body, after the header row
    ids = re.findall(r"^\| ([a-z][a-z0-9_]+) \|", rows, re.M)
    assert len(ids) == len(set(ids))
    assert {sid for _, sid, _ in catalog_ids()} <= set(ids)
    assert ids == sorted(ids)
