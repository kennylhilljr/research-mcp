"""The status surfaces through the composed daemon: ``ops_status``, ``research://status`` and
``/api/status`` (LLD-health-v3 2.1, 2.2, 5.10; the health status contract v1).

The app runs with fakes and a blocked network; MCP calls go over its ``/mcp`` mount with the
bearer token, as a client's would.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from starlette.applications import Starlette

from research_mcp.app import build_app
from research_mcp.core.specs import AuthSpec, RateSpec
from research_mcp.platform.secrets import FakeProvider
from research_mcp.platform.stores import NotificationRow, SourceHealthRow
from research_mcp.settings import Settings
from research_mcp.sources.base import Capability, SourceContext, SourceSpec
from research_mcp.testing.clock import FakeClock, FakeSleeper
from research_mcp.testing.notifier import FakeNotifier

NOW = datetime(2026, 10, 24, 12, tzinfo=UTC)
TOKEN = "daemon-token-0123456789abcdefghijklmnopqrstuv"
API_KEY = f"status-{secrets.token_urlsafe(24)}"  # built at run time: no key literal
BASE = "http://127.0.0.1:7319"
HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}
SUMMARY_FIELDS = {
    "generated_at",
    "version",
    "ready",
    "source_counts",
    "attention",
    "credential_counts",
    "quotas_low",
    "unacknowledged",
}
REPORT_FIELDS = {
    "generated_at",
    "version",
    "ready",
    "sources",
    "local_targets",
    "credentials",
    "quotas",
    "jobs",
    "cache",
    "disk",
    "archive",
    "notifications",
    "banner",
}


class OfflineSettings(Settings):
    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


def offline_settings(tmp_path: Path) -> Settings:
    settings = OfflineSettings(
        paths={
            "state_dir": tmp_path / "state",
            "data_dir": tmp_path / "state" / "cache",
            "model_cache_dir": tmp_path / "models",
            "log_dir": tmp_path / "logs",
        }
    )
    settings.paths.create_directories()
    return settings


KEYED = SourceSpec(
    id="keyed",
    title="Keyed source",
    group="scholarly",
    capabilities=frozenset({Capability.GET}),
    id_schemes=frozenset({"doi"}),
    hosts=frozenset({"api.keyed.example.net"}),
    auth=AuthSpec(
        secrets=("KEYED_KEY",),
        required=True,
        placement="header",
        param="x-api-key",
        origins=("https://api.keyed.example.net",),
        signup_url="https://api.keyed.example.net/keys",
    ),
    rate=RateSpec(rps=5.0),
)


class Keyed:
    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec

    async def get(self, ident: Any) -> None:
        return None


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:8]


def strings(value: Any) -> Iterator[str]:
    """Every string in a JSON value, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


@asynccontextmanager
async def daemon(tmp_path: Path) -> AsyncIterator[tuple[Starlette, httpx.AsyncClient]]:
    clock = FakeClock(NOW)
    provider = FakeProvider({"DAEMON_TOKEN": TOKEN, "KEYED_KEY": API_KEY})
    app = build_app(
        offline_settings(tmp_path),
        secrets=provider,
        adapters=[(KEYED, Keyed)],
        clock=clock,
        sleeper=FakeSleeper(clock),
        notifier=FakeNotifier(),
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client,
    ):
        yield app, client


async def rpc(client: httpx.AsyncClient, method: str, params: dict[str, Any]) -> Any:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    response = await client.post("/mcp/", json=body, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()["result"]


async def plant_secrets(app: Starlette) -> None:
    """Rows whose text holds a registered secret, written past every redaction, so the
    status surfaces themselves must remove it."""
    state = app.state.runtime.state
    await state.source_health_put(
        SourceHealthRow(
            source="local_disk",
            state="down",
            reason=f"disk check saw {API_KEY}",
            fix_hint=f"rotate {TOKEN}",
            updated_at=NOW,
        )
    )
    await state.notification_put(
        NotificationRow(
            notification_id="01JTESTNOTIFICATION0000000",
            ts=NOW,
            kind="credential_invalid",
            severity="critical",
            subject=f"KEYED_KEY {API_KEY} was refused",
            body=f"token {TOKEN}",
            ui_path="/ui/credentials",
            channels_json="{}",
            dedupe_key="credential_invalid:KEYED_KEY:20261024T120000Z",
        )
    )


async def test_ops_status_resource_and_api_status_hold_no_secret(tmp_path: Path) -> None:
    """@spec HLTH-42: the ops_status tool, the research://status resource and the
    /api/status endpoint expose status without secrets: no registered secret value appears
    in any string of the three outputs, and the two summaries carry no fingerprint."""
    async with daemon(tmp_path) as (app, client):
        await plant_secrets(app)
        await app.state.runtime.credentials.sync()

        tool = await rpc(client, "tools/call", {"name": "ops_status", "arguments": {}})
        resource = await rpc(client, "resources/read", {"uri": "research://status"})
        api = await client.get("/api/status", headers={"Authorization": f"Bearer {TOKEN}"})

    assert tool.get("isError") is not True, tool
    summary = tool["structuredContent"]["data"]
    [content] = resource["contents"]
    assert content["mimeType"] == "application/json"
    from_resource = json.loads(content["text"])
    assert api.status_code == 200
    report = api.json()

    assert set(summary) == SUMMARY_FIELDS
    assert set(from_resource) == SUMMARY_FIELDS
    assert set(report) == REPORT_FIELDS

    secrets = (TOKEN, API_KEY)
    fingerprints = {fingerprint(TOKEN), fingerprint(API_KEY)}
    outputs = {"ops_status": summary, "research://status": from_resource, "/api/status": report}
    for name, output in outputs.items():
        for text in strings(output):
            for secret in secrets:
                assert secret not in text, (name, text)
    for output in (summary, from_resource):
        for text in strings(output):
            assert not any(fp in text for fp in fingerprints), text
        assert "fingerprint" not in set(strings(output))

    # The planted rows did reach the outputs, redacted, so the walk above saw them.
    disk = [a for a in summary["attention"] if a["subject"] == "disk"]
    assert disk and disk[0]["kind"] == "local_target" and disk[0]["state"] == "down"
    assert report["notifications"][0]["subject"].startswith("KEYED_KEY ")
    assert summary["unacknowledged"] == 1
    # The credential metadata is there, with its fingerprint, and never its value.
    [keyed] = [c for c in report["credentials"] if c["name"] == "KEYED_KEY"]
    assert keyed["fingerprint"] == fingerprint(API_KEY)
    assert keyed["required_by"] == ["keyed"]
    assert keyed["fix"]["keychain_item"] == "research-mcp/KEYED_KEY"
    assert set(keyed["fix"]) == {"keychain_item", "key_page", "command", "console_url"}


async def test_status_shapes_follow_the_contract(tmp_path: Path) -> None:
    """@spec HLTH-42: /api/status is a StatusReport and ops_status an OpsSummary of the same
    data: readiness, one SourceDetail per registered source, state counts and a read-only
    tool with no arguments."""
    async with daemon(tmp_path) as (app, client):
        listed = await rpc(client, "tools/list", {})
        tool = await rpc(client, "tools/call", {"name": "ops_status", "arguments": {}})
        api = await client.get("/api/status", headers={"Authorization": f"Bearer {TOKEN}"})
        refused = await client.get("/api/status")

    [ops] = [t for t in listed["tools"] if t["name"] == "ops_status"]
    assert ops["annotations"]["readOnlyHint"] is True
    assert ops["inputSchema"].get("properties", {}) == {}
    summary = tool["structuredContent"]["data"]
    report = api.json()
    assert refused.status_code == 401
    assert set(report["ready"]) == {"stores", "scheduler", "keychain"}
    assert summary["ready"] is all(report["ready"].values())
    assert [s["id"] for s in report["sources"]] == ["keyed"]
    [source] = report["sources"]
    assert {"state", "calls_24h", "error_rate", "credentials", "quota", "budget"} <= set(source)
    assert summary["source_counts"] == {source["state"]: 1}
    assert set(report["jobs"]) == {"pending", "running", "failed"}
    assert report["archive"]["state"] in {"ok", "fallback", "unavailable", "unknown"}
    assert len(report["notifications"]) <= 20
