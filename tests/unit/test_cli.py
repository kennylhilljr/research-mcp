"""The CLI's command table and doctor: the M0 skeleton and the M1 checks (LLD-platform-v2
2.4; LLD-health-v3 5.9)."""

from __future__ import annotations

import importlib.util
import json
import re
import secrets
import sqlite3
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import anyio
import httpx
import pytest
from pydantic import ValidationError

from research_mcp import cli
from research_mcp.app import build_app
from research_mcp.core.models import ProbeResult
from research_mcp.core.specs import AuthSpec, ProbeSpec, RateSpec
from research_mcp.platform.secrets import FakeProvider, SecretState
from research_mcp.services import doctor
from research_mcp.settings import Settings
from research_mcp.sources.base import Capability, SourceContext, SourceSpec
from research_mcp.testing.adapters import wire_response
from research_mcp.testing.launchctl import FakeLaunchctl

SKELETON = ["daemon_alive", "keychain_readable", "contact_email", "schema_versions"]
API_KEY = f"doctor-{secrets.token_urlsafe(24)}"  # built at run time: no key literal

REPO_ROOT = Path(__file__).resolve().parents[2]


class OfflineSettings(Settings):
    """Settings built only from keyword arguments: no real config.toml or environment."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **_rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


def offline_settings(tmp_path: Path, **overrides: Any) -> Settings:
    settings = OfflineSettings(
        paths={
            "state_dir": tmp_path / "state",
            "data_dir": tmp_path / "state" / "cache",
            "model_cache_dir": tmp_path / "models",
            "log_dir": tmp_path / "logs",
        },
        **overrides,
    )
    settings.paths.create_directories()
    return settings


def _fail(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


def _found(name: str) -> str | None:
    return f"/opt/fake/bin/{name}"


def runner(settings: Settings, **seams: Any) -> doctor.DoctorRunner:
    """A doctor with every M1 seam faked: no adapters, launchd jobs loaded, terminal-notifier
    found, and a probe network that refuses every connection."""
    seams.setdefault("provider", FakeProvider({}))
    seams.setdefault("transport", httpx.MockTransport(_fail))
    seams.setdefault("probe_transport", httpx.MockTransport(_fail))
    seams.setdefault("adapters", [])
    seams.setdefault("launchctl", FakeLaunchctl())
    seams.setdefault("which", _found)
    return doctor.DoctorRunner(settings, **seams)


def keyed_spec(id: str, *, required: bool = True, cost: str = "free") -> SourceSpec:
    host = f"api.{id}.example.net"
    return SourceSpec(
        id=id,
        title=f"Source {id}",
        group="scholarly",
        capabilities=frozenset({Capability.GET}),
        id_schemes=frozenset({"doi"}),
        hosts=frozenset({host}),
        auth=AuthSpec(
            secrets=(f"{id.upper()}_KEY",),
            required=required,
            placement="header",
            param="x-api-key",
            origins=(f"https://{host}",),
            signup_url=f"https://{host}/keys",
        ),
        rate=RateSpec(rps=5.0),
        probe=ProbeSpec(3600, cost, "a probe"),  # type: ignore[arg-type]
    )


def probing_adapter(outcome: ProbeResult | Exception | None) -> type:
    """An adapter whose ``probe`` returns ``outcome``, raises it, or (``None``) calls its
    host through the shared ``HttpClient``."""

    class Probing:
        def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
            self.spec, self.ctx = spec, ctx

        async def get(self, ident: Any) -> None:
            return None

        async def probe(self) -> ProbeResult:
            if isinstance(outcome, Exception):
                raise outcome
            if outcome is not None:
                return outcome
            host = next(iter(self.spec.hosts))
            await self.ctx.http.get_json(f"https://{host}/ping", source=self.spec.id)
            return ProbeResult(ok=True, latency_ms=1, shape_ok=True)

    return Probing


def _load_gen_inventory() -> ModuleType:
    """`tools/gen_inventory.py` is a script, not a package; load it by its file path."""
    path = REPO_ROOT / "tools" / "gen_inventory.py"
    spec = importlib.util.spec_from_file_location("gen_inventory", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_help_lists_every_platform_command(capsys: pytest.CaptureFixture[str]) -> None:
    """@spec PLAT-80: `research-mcp --help` lists the ten platform commands."""
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    # The subcommand list argparse prints, `{serve,stdio,...}`, is matched by whole name,
    # so a help string that mentions "config" cannot stand in for a missing command.
    choices = re.search(r"\{([a-z,-]+)\}", out)
    assert choices is not None
    listed = set(choices.group(1).split(","))
    for name in (
        "serve",
        "stdio",
        "doctor",
        "ui",
        "sources",
        "config",
        "install",
        "upgrade",
        "secrets",
        "import-legacy",
    ):
        assert name in listed
        assert re.search(rf"^\s+{re.escape(name)}\s", out, re.MULTILINE)


async def test_doctor_runs_four_checks_with_fakes(tmp_path: Path) -> None:
    """@spec HLTH-40: with fakes, doctor runs daemon_alive, keychain_readable, contact_email
    and schema_versions, and exits 0 when every check passes."""
    settings = offline_settings(tmp_path, contact={"email": "owner@example.net"})
    app = build_app(settings, secrets=FakeProvider({"DAEMON_TOKEN": "tok"}), adapters=[])

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        doc = runner(settings, provider=FakeProvider({"DAEMON_TOKEN": "tok"}), transport=transport)
        report = await doc.run()

    # M1 adds its checks after these four (LLD-health-v3 5.9); the skeleton comes first.
    assert [c.name for c in report.checks][:4] == SKELETON
    assert all(c.status == "ok" for c in report.checks[:4])
    assert report.exit_code == 0


async def test_doctor_liveness_runs_only_two_checks(tmp_path: Path) -> None:
    """@spec HLTH-40: --liveness runs only daemon_alive and keychain_readable, and a dead
    daemon is reported install_critical."""
    settings = offline_settings(tmp_path)

    runner = doctor.DoctorRunner(
        settings, provider=FakeProvider({}), transport=httpx.MockTransport(_fail)
    )
    report = await runner.run(liveness=True)

    assert [c.name for c in report.checks] == ["daemon_alive", "keychain_readable"]
    assert report.checks[0].status == "install_critical"
    assert report.checks[1].status == "ok"
    assert report.exit_code == 1


async def test_doctor_json_output_is_machine_readable(tmp_path: Path) -> None:
    """@spec HLTH-40: --json produces a report that round-trips through json.dumps/loads."""
    settings = offline_settings(tmp_path)

    report = await runner(settings).run()
    payload = json.loads(json.dumps(report.to_json()))

    assert payload["exit_code"] == 1
    assert payload["install_critical"] is True
    assert payload["ok"] is False
    assert payload["mode"] == "full"
    names = [check["name"] for check in payload["checks"]]
    assert names[:4] == SKELETON
    assert names[-2:] == ["terminal_notifier", "launchd_jobs"]
    for check in payload["checks"]:
        assert set(check) == {"name", "status", "code", "detail", "fix"}
        assert check["status"] in {"ok", "warning", "install_critical"}


async def test_doctor_reports_db_unreadable_for_a_corrupt_database(tmp_path: Path) -> None:
    """@spec HLTH-40: a present but corrupt state.db is reported schema_versions
    install_critical db_unreadable, not an uncaught sqlite3.DatabaseError."""
    settings = offline_settings(tmp_path, contact={"email": "owner@example.net"})
    state_db = Path(settings.paths.state_dir) / "state.db"
    state_db.write_bytes(b"not a sqlite database")

    report = await runner(settings).run()

    schema_check = next(c for c in report.checks if c.name == "schema_versions")
    assert schema_check.status == "install_critical"
    assert schema_check.code == "db_unreadable"


def test_settings_error_on_a_placeholder_contact_becomes_the_contact_email_check() -> None:
    """@spec HLTH-40: a settings validation error does not abort doctor; a placeholder
    contact.email becomes the contact_email check, install_critical."""
    with pytest.raises(ValidationError) as exc:
        OfflineSettings(contact={"email": "owner@example.com"})
    check = doctor._settings_check(exc.value)
    assert check.name == "contact_email"
    assert check.status == "install_critical"


def test_settings_error_elsewhere_becomes_the_settings_check() -> None:
    """@spec HLTH-40: a validation error outside contact.email becomes the settings check."""
    with pytest.raises(ValidationError) as exc:
        OfflineSettings(server={"host": "8.8.8.8"})
    check = doctor._settings_check(exc.value)
    assert check.name == "settings"
    assert check.status == "install_critical"


def _healthy(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"status": "ok"})


@pytest.mark.parametrize(
    ("handler", "expected_exit"), [(_fail, 1), (_healthy, 0)], ids=["dead", "alive"]
)
def test_main_doctor_wires_json_and_liveness_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    handler: Any,
    expected_exit: int,
) -> None:
    """@spec HLTH-40: `research-mcp doctor --json --liveness` wires the flags through
    main() and _cmd_doctor to DoctorRunner.run, printing a JSON report whose exit code
    follows the daemon's /healthz answer. The probe goes to a mock transport, never a real
    loopback port, so a daemon running on the machine cannot change the result."""
    settings = offline_settings(tmp_path)
    real_runner = doctor.DoctorRunner
    monkeypatch.setattr(cli, "Settings", lambda: settings)
    monkeypatch.setattr(
        doctor,
        "DoctorRunner",
        lambda _settings: real_runner(
            settings, provider=FakeProvider({}), transport=httpx.MockTransport(handler)
        ),
    )

    exit_code = cli.main(["doctor", "--json", "--liveness"])

    assert exit_code == expected_exit
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == expected_exit
    assert [check["name"] for check in payload["checks"]] == [
        "daemon_alive",
        "keychain_readable",
    ]


@pytest.mark.parametrize("notify", [True, False])
def test_main_doctor_notify_flag_runs_the_notification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    notify: bool,
) -> None:
    """@spec HLTH-41: `doctor --notify` runs the notification and prints its warning when
    there is no state.db; plain `doctor` does not, and neither creates the database."""
    settings = offline_settings(tmp_path)
    real_runner = doctor.DoctorRunner
    monkeypatch.setattr(cli, "Settings", lambda: settings)
    monkeypatch.setattr(
        doctor,
        "DoctorRunner",
        lambda _settings: real_runner(
            settings, provider=FakeProvider({}), transport=httpx.MockTransport(_healthy)
        ),
    )

    flags = ["--notify"] if notify else []
    assert cli.main(["doctor", "--json", "--liveness", *flags]) == 0

    captured = capsys.readouterr()
    names = [check["name"] for check in json.loads(captured.out)["checks"]]
    assert ("doctor_notify" in names) is notify
    assert "not yet available" not in captured.err
    assert not (Path(settings.paths.state_dir) / "state.db").exists()


def test_gen_inventory_check_fails_on_stale_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec SRC-13: if the committed source inventory differs from the registry, then
    `gen_inventory --check` shall fail."""
    module = _load_gen_inventory()
    committed = tmp_path / "sources.md"
    committed.write_text("stale inventory text\n", encoding="utf-8")
    monkeypatch.setattr(module, "OUTPUT", committed)

    assert module.main(["--check"]) == 1

    committed.write_text(module.render(), encoding="utf-8")
    assert module.main(["--check"]) == 0


async def test_doctor_reads_the_schema_through_the_store_read_only(tmp_path: Path) -> None:
    """@spec HLTH-40: doctor reads PRAGMA user_version through platform.stores, opening the
    file read-only with no migration, so an old state.db is reported and left untouched
    (architect drift finding, rm-m0f; LLD-platform-v2 5.1, LLD-health-v2 5.9)."""
    settings = offline_settings(tmp_path, contact={"email": "owner@example.net"})
    state_db = Path(settings.paths.state_dir) / "state.db"
    with sqlite3.connect(state_db) as conn:
        conn.execute("PRAGMA user_version = 0")
        conn.execute("CREATE TABLE marker (x)")
    before = state_db.read_bytes()

    report = await runner(settings).run()

    schema_check = next(c for c in report.checks if c.name == "schema_versions")
    assert schema_check.code == "migration_failed"
    assert state_db.read_bytes() == before
    assert not await anyio.Path(f"{state_db}-wal").exists()
    assert "aiosqlite" not in vars(doctor)


@pytest.mark.parametrize(
    "argv",
    [["install"], ["doctor"], ["secrets", "rotate-token"], ["stdio"]],
)
def test_cli_commands_install_the_redacting_log_handlers_first(
    argv: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec PLAT-40: install, doctor, secrets rotate-token and stdio call
    configure_logging(settings) before their work, so their log records pass the
    redacting filter (architect drift finding, rm-m0f; LLD-platform-v2 4.3)."""
    settings = offline_settings(tmp_path, contact={"email": "owner@example.net"})
    events: list[str] = []

    def fake_configure(given: Settings, **_kw: Any) -> None:
        assert given is settings
        events.append("logging")

    def work(*_a: Any, **_kw: Any) -> Any:
        events.append("work")
        raise cli.InstallError("stop")

    async def async_work(*_a: Any, **_kw: Any) -> Any:
        events.append("work")
        return doctor.DoctorReport([])

    monkeypatch.setattr(cli, "Settings", lambda: settings)
    monkeypatch.setattr(cli, "configure_logging", fake_configure)
    monkeypatch.setattr(cli, "install", work)
    monkeypatch.setattr(cli, "rotate_token", lambda *_a: events.append("work") or 0)
    real_run = anyio.run
    monkeypatch.setattr(cli.anyio, "run", lambda fn, *a: fn(*a) if a else real_run(fn))
    monkeypatch.setattr(cli.shim, "main", lambda _s: events.append("work") or 0)
    monkeypatch.setattr(cli.doctor_service.DoctorRunner, "run", async_work)
    monkeypatch.setattr(cli, "_print_doctor_report", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli, "KeychainProvider", lambda *_a: None)
    monkeypatch.setattr(cli, "SystemLaunchctl", lambda: None)

    cli.main(argv)

    assert events[:2] == ["logging", "work"]


async def test_doctor_m1_checks_follow_the_skeleton(tmp_path: Path) -> None:
    """@spec HLTH-40: a full run adds one credential:<NAME> per credential, one
    probe:<source> per enabled source and local target, backup_recent, terminal_notifier
    and launchd_jobs after the four skeleton checks; --liveness still runs only the first two."""
    settings = offline_settings(tmp_path, contact={"email": "owner@example.net"})
    adapters = [
        (keyed_spec("alpha"), probing_adapter(ProbeResult(ok=True, latency_ms=3, shape_ok=True)))
    ]
    provider = FakeProvider({"ALPHA_KEY": API_KEY})

    report = await runner(settings, provider=provider, adapters=adapters).run()
    live = await runner(settings, provider=provider, adapters=adapters).run(liveness=True)

    assert [c.name for c in report.checks] == [
        *SKELETON,
        "credential:ALPHA_KEY",
        "probe:alpha",
        "probe:local_cache_db",
        "probe:local_embeddings",
        "backup_recent",
        "terminal_notifier",
        "launchd_jobs",
    ]
    by_name = {c.name: c for c in report.checks}
    assert by_name["credential:ALPHA_KEY"].status == "ok"
    assert by_name["probe:alpha"].status == "ok"
    assert by_name["terminal_notifier"].status == "ok"
    assert by_name["launchd_jobs"].status == "ok"
    assert [c.name for c in live.checks] == SKELETON[:2]
    assert live.mode == "liveness"
    assert API_KEY not in json.dumps(report.to_json())


async def test_doctor_credential_checks_give_state_and_value_free_fix(tmp_path: Path) -> None:
    """@spec HLTH-40: a missing required credential and a locked one are warnings with the
    value-free fix text; an optional missing one is ok; none sets the exit code."""
    settings = offline_settings(tmp_path)
    ok = ProbeResult(ok=True, latency_ms=1, shape_ok=True)
    adapters = [
        (keyed_spec("alpha"), probing_adapter(ok)),
        (keyed_spec("beta"), probing_adapter(ok)),
        (keyed_spec("gamma", required=False), probing_adapter(ok)),
    ]
    provider = FakeProvider({"BETA_KEY": API_KEY})
    provider.states["BETA_KEY"] = SecretState.LOCKED

    report = await runner(settings, provider=provider, adapters=adapters).run()

    by_name = {c.name: c for c in report.checks}
    alpha, beta = by_name["credential:ALPHA_KEY"], by_name["credential:BETA_KEY"]
    assert (alpha.status, alpha.code) == ("warning", "missing")
    assert alpha.fix is not None
    assert 'security add-generic-password -U -s research-mcp/ALPHA_KEY -a "$USER" -w' in alpha.fix
    assert (beta.status, beta.code) == ("warning", "keychain_locked")
    assert by_name["credential:GAMMA_KEY"].status == "ok"
    assert API_KEY not in json.dumps(report.to_json())
    credentials = [c for c in report.checks if c.name.startswith("credential:")]
    assert all(c.status != "install_critical" for c in credentials)


async def test_doctor_probes_go_through_the_http_client_and_quick_skips_metered(
    tmp_path: Path,
) -> None:
    """@spec HLTH-40: probe:<source> calls the source through the shared HttpClient (the
    probe transport), a failed, raising or reshaped probe is a warning with a code, and
    --quick skips metered probes."""
    settings = offline_settings(tmp_path)
    seen: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return wire_response(200, b'{"ok": true}', {"Content-Type": "application/json"})

    adapters = [
        (keyed_spec("live", required=False), probing_adapter(None)),
        (
            keyed_spec("bad", required=False),
            probing_adapter(
                ProbeResult(ok=False, latency_ms=1, shape_ok=True, detail_code="auth_failed")
            ),
        ),
        (
            keyed_spec("odd", required=False),
            probing_adapter(ProbeResult(ok=True, latency_ms=1, shape_ok=False)),
        ),
        (keyed_spec("boom", required=False), probing_adapter(RuntimeError("secret text"))),
        (
            keyed_spec("paid", required=False, cost="metered"),
            probing_adapter(ProbeResult(ok=True, latency_ms=1, shape_ok=True)),
        ),
    ]
    seams: dict[str, Any] = {
        "adapters": adapters,
        "probe_transport": httpx.MockTransport(upstream),
    }

    full = await runner(settings, **seams).run()
    quick = await runner(settings, **seams).run(quick=True)

    by_name = {c.name: c for c in full.checks}
    assert by_name["probe:live"].status == "ok"
    assert seen and set(seen) == {"api.live.example.net"}
    assert (by_name["probe:bad"].status, by_name["probe:bad"].code) == ("warning", "auth_failed")
    assert (by_name["probe:odd"].status, by_name["probe:odd"].code) == ("warning", "shape_changed")
    assert (by_name["probe:boom"].status, by_name["probe:boom"].code) == ("warning", "error")
    assert "secret text" not in json.dumps(full.to_json())
    assert by_name["probe:paid"].status == "ok"
    assert "probe:paid" not in {c.name for c in quick.checks}
    assert quick.mode == "quick"


async def test_doctor_only_installation_integrity_is_install_critical(tmp_path: Path) -> None:
    """@spec HLTH-40: a down source, a missing key and a missing terminal-notifier are
    warnings and leave the exit code 0; a missing launchd job is install_critical and
    exits 1 (owner decision, 2026-10-22)."""
    settings = offline_settings(tmp_path, contact={"email": "owner@example.net"})
    app = build_app(settings, secrets=FakeProvider({"DAEMON_TOKEN": "tok"}), adapters=[])
    adapters = [
        (
            keyed_spec("down", required=False),
            probing_adapter(ProbeResult(ok=False, latency_ms=1, shape_ok=True)),
        ),
        (keyed_spec("keyed"), probing_adapter(ProbeResult(ok=True, latency_ms=1, shape_ok=True))),
    ]

    async with app.router.lifespan_context(app):
        alive = httpx.ASGITransport(app=app)
        warned = await runner(
            settings, transport=alive, adapters=adapters, which=lambda _name: None
        ).run()
        broken = await runner(
            settings, transport=alive, launchctl=FakeLaunchctl(loaded=False)
        ).run()

    statuses = {c.name: c.status for c in warned.checks}
    assert statuses["probe:down"] == "warning"
    assert statuses["credential:KEYED_KEY"] == "warning"
    assert statuses["terminal_notifier"] == "warning"
    assert warned.exit_code == 0 and warned.ok is False
    launchd = next(c for c in broken.checks if c.name == "launchd_jobs")
    assert (launchd.status, launchd.code) == ("install_critical", "launchd_job_missing")
    assert "local.research-mcpd" in launchd.detail
    assert broken.exit_code == 1
