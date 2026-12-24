---
title: "M2 plan: retrieval and cache"
type: plan
version: 1
status: draft
owner: "Kenny Hill"
milestone: M2
artifact_type: plan
components: [cache, health, platform, search, security]
scope_level: L3
scope_name: "research-mcp"
derives_from: docs/spec/SPEC-v5.md
date: 2026-12-24
---

# M2 plan (v1)

Milestone M2 ("Retrieval and cache") builds what SPEC-v5 section 14 assigns to it: workers and extraction, `fetch`, `read` and `search_cache`, embeddings, the cache lifecycle and review, the searchable archive and its rebuild job, collections with export through `cite`, `docs_site` crawl jobs, disk and integrity checks, and redaction of tool results.

This plan is a draft and is not approved. The owner asked to build M2 from the draft (issue #124). The task table below has not passed an architect's plan check, and `tools/gen_m0_plan.py` does not read it.

Scope is these criteria: CACHE-10 to CACHE-24, CACHE-30 to CACHE-36, CACHE-40 to CACHE-49, CACHE-60 to CACHE-63, HLTH-41, PLAT-84, SEC-20, SEC-21, SEC-22, SEC-23, SEC-25, SEC-28 and SRCH-36.

Out of scope: milestones M3 (the local UI) and M4 (migration and cutover).

## 1. Slices

> **Owner:** A · **Persona:** `planner`

The waves follow from `depends_on`. Units in one wave that share a file run one at a time.

| Slice | Units | Checkpoint |
| --- | --- | --- |
| 1 | M2-01 | every unit merged with its criteria passing |
| 2 | M2-02, M2-04 | every unit merged with its criteria passing |
| 3 | M2-03 | every unit merged with its criteria passing |
| 4 | M2-05 | every unit merged with its criteria passing |
| 5 | M2-06, M2-07, M2-08 | every unit merged with its criteria passing |
| 6 | M2-09, M2-11, M2-14, M2-16 | every unit merged with its criteria passing |
| 7 | M2-10, M2-12, M2-13, M2-15 | every unit merged with its criteria passing |
| 8 | M2-17, M2-18 | every unit merged with its criteria passing |

## 2. Tasks

> **Owner:** A · **Persona:** `planner`

Each row is one issue of this milestone. Only the number of the setup issue (#124) was known when this draft was written. File paths are under `src/research_mcp/` unless they start with `tests/` or `docs/`, or are `pyproject.toml` or `uv.lock`. trace-check reads the Status column: only the criteria of a `done` task are due.

| # | Task | Criteria | Depends on | Persona | Implements | Files (scope) | Risk | Status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| M2-01 | Setup (issue #124): this draft plan, `pymupdf` and `numpy` in the dev group, the three feature flags and the `fetch_many` and `crawl_site` job kinds | none (prepares later units) | none | `implementer` | `docs/lld/LLD-cache-v2.md` (§5.12, §7) | `docs/build/M2-plan-v1.md`, `docs/README.md`, `pyproject.toml`, `uv.lock`, `settings.py`, `platform/jobs.py`, `tests/unit/test_settings.py`, `tests/integration/test_jobs.py` | low | planned |
| M2-02 | HTML and PDF extraction and the chunker | CACHE-15, CACHE-16, CACHE-17, CACHE-18 | M2-01 | `implementer` | `docs/lld/LLD-cache-v2.md` (§5.3) | `services/extract.py`, `services/chunking.py`, `tests/unit/services/test_chunking.py`, `tests/unit/services/test_extract_html.py`, `tests/unit/services/test_extract_pdf.py` | medium | planned |
| M2-03 | Extraction in worker subprocesses and the hostile PDF corpus | CACHE-14, SEC-23 | M2-02 | `implementer` | `docs/lld/LLD-cache-v2.md` (§5.3, §5.13); `docs/lld/LLD-security-v3.md` | `services/extract.py`, `platform/workers.py`, `tests/services/test_extract_worker.py`, `tests/security/`, `tests/fixtures/pdf/hostile/` | high | planned |
| M2-04 | Embeddings service and vector storage | CACHE-22, CACHE-23 | M2-01 | `implementer` | `docs/lld/LLD-cache-v2.md` (§3.1, §5.3) | `services/embeddings.py`, `platform/stores.py`, `tests/services/test_embeddings.py`, `tests/unit/services/test_embeddings.py` | medium | planned |
| M2-05 | Cache service: `fetch` and `read` | CACHE-10, CACHE-12, CACHE-19 | M2-03, M2-04 | `implementer` | `docs/lld/LLD-cache-v2.md` (§2.1, §5.2) | `services/cache.py`, `mcp_app/tools_library.py`, `mcp_app/server.py`, `app.py`, `platform/stores.py`, `tests/services/test_cache_fetch.py`, `tests/contract/test_tools_cache.py` | high | planned |
| M2-06 | Multi-document fetch and `docs_site` crawl as jobs | CACHE-13 | M2-05 | `implementer` | `docs/lld/LLD-cache-v2.md` (§5.12); `docs/lld/LLD-sources-v4.md` | `services/cache.py`, `sources/docs_site.py`, `mcp_app/tools_library.py`, `app.py`, `tests/services/test_cache_jobs.py` | high | planned |
| M2-07 | Local search: `search_cache` | CACHE-20, CACHE-24 | M2-05 | `implementer` | `docs/lld/LLD-cache-v2.md` (§5.4) | `services/cache.py`, `services/embeddings.py`, `mcp_app/tools_library.py`, `tests/services/test_cache_search.py` | medium | planned |
| M2-08 | Lifecycle transitions and the daily review | CACHE-30, CACHE-31, CACHE-32, CACHE-33, CACHE-35 | M2-05 | `implementer` | `docs/lld/LLD-cache-v2.md` (§5.5, §5.6); `docs/lld/LLD-health-v3.md` | `services/lifecycle.py`, `platform/scheduler.py`, `platform/stores.py`, `app.py`, `tests/unit/services/test_lifecycle_transitions.py`, `tests/integration/test_outbox.py`, `tests/services/test_review.py` | high | planned |
| M2-09 | MCP review decisions, discard, trash and undo | CACHE-34, CACHE-36 | M2-08 | `implementer` | `docs/lld/LLD-cache-v2.md` (§5.5, §5.6) | `services/lifecycle.py`, `mcp_app/tools_review.py`, `mcp_app/server.py`, `app.py`, `tests/services/test_trash.py`, `tests/contract/test_tools_cache.py` | high | planned |
| M2-10 | The `library` tool | CACHE-21, CACHE-48 | M2-09, M2-11 | `implementer` | `docs/lld/LLD-cache-v2.md` (§2.1) | `services/lifecycle.py`, `mcp_app/tools_library.py`, `tests/contract/test_tools_cache.py` | medium | planned |
| M2-11 | Archive to the Drive folder with verify, fallback and reconcile | CACHE-40, CACHE-41, CACHE-42 | M2-08 | `implementer` | `docs/lld/LLD-cache-v2.md` (§2.6, §5.7) | `services/archive.py`, `platform/scheduler.py`, `app.py`, `tests/services/test_archive.py` | high | planned |
| M2-12 | Archived documents stay searchable, archive target health and the `macos` extra | CACHE-43, CACHE-44, CACHE-61, PLAT-84 | M2-07, M2-11 | `implementer` | `docs/lld/LLD-cache-v2.md` (§5.4, §5.7); `docs/lld/LLD-platform-v4.md` (§5.8, §7.2) | `services/archive.py`, `services/cache.py`, `services/health.py`, `tests/services/test_archive.py`, `tests/contract/test_tools_cache.py`, `tests/unit/test_version.py` | high | planned |
| M2-13 | Archive rebuild job and `research-mcp archive reindex` | CACHE-60, CACHE-62 | M2-11 | `implementer` | `docs/lld/LLD-cache-v2.md` (§2.3, §5.10) | `services/archive.py`, `cli.py`, `app.py`, `tests/services/test_archive.py` | high | planned |
| M2-14 | Collections and `cite` with a collection | CACHE-45, CACHE-63 | M2-07, M2-08 | `implementer` | `docs/lld/LLD-cache-v2.md` (§5.9); `docs/lld/LLD-search-v5.md` | `services/lifecycle.py`, `services/cite.py`, `mcp_app/tools_library.py`, `tests/services/test_collections.py`, `tests/services/test_cite.py` | medium | planned |
| M2-15 | Disk checks, maintenance jobs and nightly backup | CACHE-46, CACHE-47, CACHE-49 | M2-11 | `implementer` | `docs/lld/LLD-cache-v2.md` (§5.8, §5.11) | `services/disk.py`, `services/maintenance.py`, `services/backup.py`, `app.py`, `tests/services/test_disk.py`, `tests/services/test_maintenance.py`, `tests/services/test_backup.py` | high | planned |
| M2-16 | `get_work` reports integrity status and cache state | SRCH-36 | M2-08 | `implementer` | `docs/lld/LLD-search-v5.md` (§3, §5.3) | `services/works.py`, `app.py`, `tests/services/test_works.py` | medium | planned |
| M2-17 | The full `doctor` and `doctor --notify` | HLTH-41 | M2-11, M2-15 | `implementer` | `docs/lld/LLD-health-v3.md` (§5.9) | `services/doctor.py`, `cli.py`, `tests/integration/test_doctor.py` | medium | planned |
| M2-18 | Security suite over every MCP tool and redaction of tool results | CACHE-11, SEC-20, SEC-21, SEC-22, SEC-25, SEC-28 | M2-06, M2-09, M2-10, M2-12, M2-14, M2-16 | `implementer` | `docs/lld/LLD-security-v3.md` | `mcp_app/server.py`, `tests/security/`, `tests/contract/test_tools_cache.py` | high | planned |

### 2.1 Notes

- **Dependencies.** M2-01 adds `pymupdf` and `numpy` to the dev group so that extraction and vector tests run in CI. Base dependencies do not change (PLAT-4).
- **Typing of PyMuPDF.** `pymupdf` ships type information, but many of its functions are unannotated, so strict mypy rejects calls to them. M2-02 handles this where it first calls the library.
- **LLD status.** LLD-search v5 and LLD-sources v4 are drafts. M2-06, M2-14 and M2-16 cite them.

## 3. Verification

> **Owner:** A · **Persona:** `planner`

At the end of each slice the `verifier` checks that every merged unit's criteria have passing tests that cite them, that the behavior entry points carry `@spec`, and that `node tools/sdd/cli.mjs check` and `tools/ci.sh --python-only` pass. The milestone exit gate is in [test plan v5](../test/test-plan-v5.md) 1.4: all M2 tests pass, including the hostile PDF corpus, and the owner checks below. Owner checks are not tasks.

| Owner check | What it checks |
| --- | --- |
| OC-04 | One real archive written to the Drive folder, visible in Drive on the web |
| OC-10 | Nightly state backup present for 3 days; optional Drive copy |
| OC-13 | Install triggers the Google Drive privacy prompt in the foreground; the doctor `archive_access` check passes afterward |

## 4. Open questions

> **Owner:** A · **Persona:** `planner`

- [ ] Q: Do the rows M2-02 to M2-18 match the issues of this milestone one for one? If an issue splits the work differently, this table needs to follow it.
- [ ] Q: `sdd.config.json` lists only the `services/` files and their tests under the cache component, not the cache tool wrappers or their contract tests (LLD-cache v2 section 9). Should the owner add them?
