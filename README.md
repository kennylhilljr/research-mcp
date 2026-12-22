![Research MCP v2](assets/header.svg)

# Research MCP v2

A personal MCP server for macOS. It gives Claude Code, Claude desktop, Codex and OpenClaw agents one search interface over many scholarly, documentation and reference sources. One call fans out to every configured source, merges and deduplicates the results, and reports how each source answered. If a source is down, slow or over quota, the others still return.

It is built for one owner on one Mac. Secrets stay in the macOS Keychain, the daemon listens on loopback only, and the code is released under the MIT licence.

[![Python](https://img.shields.io/badge/Python-3.12-3776ab?logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green?logo=opensourceinitiative&logoColor=white)](LICENSE)

## Where it fits

This is the v2 rebuild of the v1 research server, `my-research-mcp-server`. v1 stays read-only until the planned cutover and is the legacy system. This repository is the current build target. Agents in the wider OpenClaw setup reach it through the same stdio entry as any other MCP client.

## Status

Milestone M0 (foundations and three sources) and milestone M1 (the full source catalog, citations, health and credentials) are merged: all 31 M1 work units appear in the git history, and the last commit is dated 2026-12-19. Milestone M2 is not started in code. These parts exist only as design or as placeholders:

- The document cache, `fetch`, `read` and `search_local`. The safe downloader and the worker subprocess helpers are built, but no tool calls them.
- The localhost web UI. `src/research_mcp/ui/` is an empty package and every `/ui` path is closed.
- Migration from v1. The CLI commands `ui`, `config`, `upgrade` and `import-legacy` exist but report that they are not available yet.

Some design documents are still drafts, among them the sources LLD v4 and the search LLD v5. The [doc map](docs/README.md) shows the status of every document.

## What you can do today

The server registers eight tools, seven prompts and two resources.

| Tool | What it does |
|---|---|
| `search` | Fan-out search across configured sources; returns merged, ranked works with per-source status |
| `get_work` | Resolve an identifier (DOI, arXiv ID, OpenAlex ID and others) across every source that knows it |
| `list_sources` | List registered sources with their state and, when one cannot run, the fix |
| `citations` | Citations and references for a work |
| `authors` | Author records merged across sources |
| `cite` | A formatted citation; the `text` style needs the `cite` extra |
| `check_integrity` | Retractions and corrections for a work |
| `ops_status` | A short health summary of sources, credentials and jobs |

Prompts: `fact-check-claim`, `literature-review-plan`, `literature-matrix-generator`, `source-bias-evaluator`, `competitive-landscape`, `review-expiring-items` and `cross-source-verify`. Resources: `research://sources` and `research://status`.

The generated [source inventory](docs/generated/sources.md) lists 50 source entries in these groups: scholarly, preprints, biomedical, repositories (four DSpace instances), vendor documentation, standards, code, education, reference, integrity and web search. Each row gives the capabilities, the Keychain item it needs, rate limits, hosts and default state. Web-search sources are off by default and capped per day.

## Quick start

You need macOS, Python 3.12 or later, [uv](https://docs.astral.sh/uv/) and an MCP client. The first commands need network access to fetch dependencies.

```bash
git clone https://github.com/kennylhilljr/research-mcp.git
cd research-mcp
uv sync --frozen
uv tool install '.[macos]'
research-mcp install --print-client-config
```

`research-mcp install` writes three launchd agents (the daemon with KeepAlive, a 15-minute watchdog and a daily doctor), creates the application support folders, creates the daemon bearer token in the Keychain if it is missing, loads the agents, and prints the MCP client entry. Running it again keeps an existing token and reloads the agents. `research-mcp secrets rotate-token` replaces the token.

Add the printed entry to your client. The shape is:

```json
{
  "mcpServers": {
    "research": {
      "command": "research-mcp",
      "args": ["stdio"]
    }
  }
}
```

The printed entry uses the full path to the installed `research-mcp`. It holds no token: the stdio shim reads the token from the Keychain, and if the daemon is not running, the shim asks launchd to start it.

Other commands: `research-mcp doctor` runs health checks (`--json`, `--quick` and `--liveness` are available), `research-mcp sources check` checks the source inventory (`--live` makes real calls), and `research-mcp secrets list` lists Keychain items.

## Configuration

Settings live in `~/.config/research-mcp/config.toml`. The file holds no secrets. Each adapter declares the Keychain items it needs, and the daemon reads them from the login Keychain under the service name `research-mcp/<NAME>`, for example `research-mcp/GITHUB_TOKEN`. Defaults for the catalog ship in `src/research_mcp/packaging/defaults.toml`.

```toml
[sources.github]
enabled = true

# Web search is off by default, never in the default fan-out,
# runs in fallback order and is capped per day.
[sources.web]
enabled = false
```

Optional extras: `pdf` (PyMuPDF), `embeddings` (fastembed and numpy), `macos` (PyObjC for notifications), `gcp` (Google sign-in for Vertex AI Search) and `cite` (the CSL processor for the `text` citation style). The `pdf` and `embeddings` extras are for M2.

## How it works

```
 MCP clients (Claude Code, Claude desktop, Codex, OpenClaw agents)
          | stdio
          v
 research-mcp stdio shim (one per client, stateless)
          | streamable HTTP on 127.0.0.1, bearer token from the Keychain
          v
 research-mcpd (one daemon per Mac, launchd KeepAlive)
   /mcp  /healthz  /readyz  /api/status
   federation, works, citations, cite, integrity, health, credentials,
   notifications, jobs, scheduler
   source registry (50 entries)  |  shared async HTTP client
   state.db  |  cache.db  |  worker subprocesses
          |
          v
 upstream APIs, macOS Keychain (secrets), macOS notifications
```

The daemon is one Python process in layers:

| Layer | Modules | Role |
|---|---|---|
| core | ids, models, errors, envelope, budget | Pure functions, no I/O |
| platform | http, secrets, stores, logging, ratelimit, redact, download, workers, scheduler, auth | I/O and infrastructure |
| sources | base, registry, one module per source | Translate only; no HTTP calls inside adapters |
| services | federation, works, citations, cite, integrity, health, credentials, notify | Business logic |
| mcp_app | server, tools, prompts, resources | Thin handlers over services |

Rules the code enforces:

- Adapters translate. They never make HTTP calls, sleep, read secrets or write files.
- No tool blocks the event loop. CPU work runs in a short-lived worker subprocess with limits.
- Secrets live in the Keychain, and configuration holds only references. Nothing writes a secret to a log, error, tool result or notification.
- Fetched content is labelled untrusted, and no free-form SQL runs over it.
- The downloader accepts HTTPS only, resolves to public IP addresses, pins the connection to the checked address, caps bytes and checks magic bytes before an atomic write.

## Technology

Python 3.12 (managed by uv), a `src/` layout with the package `research_mcp` at version 3.0.0, anyio, httpx with HTTP/2, Pydantic v2, SQLite in WAL mode through aiosqlite, Starlette, and the `mcp` SDK 2.x (`mcp>=2.3,<3`). Tests use pytest with the network blocked by default and recorded fixtures. Lint is ruff, and mypy runs in strict mode on `src/`.

## Development

```bash
uv sync --frozen                      # install locked dependencies
tools/ci.sh --python-only             # ruff, format check, mypy, pytest with coverage, SDD checks
tools/ci.sh                           # adds the 85% coverage gate, inventory check, wheel build, CLI smoke test
uv run pytest -q                      # tests only
uv run pytest -m live -q              # opt-in tests that call real APIs
node tools/sdd/cli.mjs check          # spec-lint and trace-check (Node.js 20 or later)
node tools/sdd/cli.mjs docmap         # regenerate the doc map
```

The project follows spec-driven development. Every requirement has a stable ID that traces from the PRD through the design and test plan to code. Every test cites the criterion it verifies in its docstring (`@spec PLAT-31: ...`), and code carries a matching `# @spec PLAT-31` comment. Read [AGENTS.md](AGENTS.md) before changing anything. It sets the rules for people and agents, including that approved documents are never edited in place (a change adds the next `-vN` file).

GitHub Actions runs `tools/ci.sh` on macOS and Linux with Python 3.12 and 3.13, plus a weekly dependency audit.

## Documents

| Document | Role |
|---|---|
| [Doc map](docs/README.md) | Index of every document with its status |
| [Vision v2](docs/vision/vision-v2.md) | Why, for whom, outcomes |
| [PRD v8](docs/prd/PRD-v8.md) | Requirements, invariants, milestones |
| [Component PRDs](docs/prd/components/) | Per-component requirements and acceptance criteria |
| [SPEC v5](docs/spec/SPEC-v5.md) | System design |
| [LLDs](docs/lld/) | Build contracts: names, interfaces, schemas |
| [Test plan v5](docs/test/test-plan-v5.md) | How each criterion is verified |
| [M1 plan v6](docs/build/M1-plan-v6.md) | Work units for milestone 1 |
| [M0 handoff](docs/build/M0-handoff-v1.md) | What M0 delivered and the owner decisions |
| [Cutover runbook](docs/runbooks/migration-cutover-v2.md) | Planned move from v1 to v2 (draft) |
| [ADRs](docs/adr/) | Architecture decisions |

## Security

The threat model is in [PRD-security v3](docs/prd/components/PRD-security-v3.md) and [SPEC section 9](docs/spec/SPEC-v5.md). In short: secrets never leave the Keychain except as HTTP headers scoped to their origin, a redaction filter strips registered secrets from logs and errors, and web-search sources are off by default and capped per day. PDF parsing is planned to run in a subprocess with CPU, memory, page and time limits. To report a problem, open a GitHub issue without including any secret value.

## Licence

MIT. See [LICENSE](LICENSE).
