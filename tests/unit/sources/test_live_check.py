"""The live check without the network: a fake upstream behind ``httpx.MockTransport``.

LLD-sources-v3 5.4 (SRC-25). ``testing.livecheck.run`` is driven with the fake adapter from
``research_mcp.testing.adapters`` over the real ``HttpClient``, so the recording, the skips
and the ``_review`` path rules are tested exactly as the opt-in live test uses them.
"""

from __future__ import annotations

import dataclasses
import json
import os
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from research_mcp import cli
from research_mcp.app import ProviderRouter
from research_mcp.core.specs import AuthSpec, ProbeSpec
from research_mcp.platform.redact import Redactor
from research_mcp.platform.secrets import FakeProvider, Secret, SecretRef, SecretState
from research_mcp.settings import Settings
from research_mcp.sources.base import SourceSpec
from research_mcp.testing import livecheck
from research_mcp.testing.adapters import FAKE_KIND_SPEC, FAKE_SPEC, FakeAdapter
from research_mcp.testing.clock import FakeClock, FakeSleeper

ITEM = {"id": "F1", "title": "A fake work", "doi": "10.5555/fake.1", "year": 2024}
ECHOED = "fake0value0for0redaction0tests"
KEYED_AUTH = AuthSpec(
    secrets=("FAKE_KEY",),
    required=True,
    placement="header",
    param="X-Key",
    origins=("https://api.fake-source.org",),
    signup_url="https://fake-source.org/signup",
)


SIGNIN_TOKEN = "ya29.fake0signin0token0for0tests"
SIGNIN_AUTH = AuthSpec(
    secrets=("GOOGLE_SIGNIN",),
    required=True,
    placement="bearer",
    param="",
    origins=("https://discoveryengine.googleapis.com",),
    signup_url="https://cloud.google.com/sdk/gcloud/reference/auth/application-default",
)


class FakeSignIn:
    """A ``GoogleAdcProvider`` stand-in: serves only ``gcloud_adc`` references."""

    def __init__(self) -> None:
        self.read: list[SecretRef] = []

    def get(self, ref: SecretRef) -> tuple[SecretState, Secret | None]:
        self.read.append(ref)
        if ref.backend != "gcloud_adc":
            return SecretState.MISSING, None
        return SecretState.OK, Secret(ref, SIGNIN_TOKEN)

    def metadata(self, ref: SecretRef) -> Any:
        return None

    def set(self, ref: SecretRef, value: str) -> None:
        raise AssertionError("the live check never writes a credential")


class OfflineSettings(Settings):
    """Settings from keyword arguments only: no config file, no environment."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


class WireBody(httpx.AsyncByteStream):
    """A body that arrives unread, as from a network transport."""

    def __init__(self, content: bytes) -> None:
        self.content = content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.content

    async def aclose(self) -> None:
        return None


def reply(status: int, value: Any) -> httpx.Response:
    body = json.dumps(value).encode()
    return httpx.Response(
        status, headers={"content-type": "application/json"}, stream=WireBody(body)
    )


def upstream(results: list[dict[str, Any]] | None = None) -> Callable[[httpx.Request], Any]:
    """The fake JSON API: ``/search`` answers ``results``, ``/works/...`` answers one item."""
    found = [ITEM] if results is None else results

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search":
            return reply(200, {"total": len(found), "next": None, "results": found})
        return reply(200, ITEM)

    return handle


def spec(**changes: Any) -> SourceSpec:
    return dataclasses.replace(FAKE_SPEC, **changes)


async def check(
    tmp_path: Path,
    specs: list[SourceSpec],
    *,
    handler: Callable[[httpx.Request], Any] | None = None,
    ids: list[str] | None = None,
    refresh: bool = True,
    provider: Any = None,
    settings: Settings | None = None,
    seen: list[httpx.Request] | None = None,
) -> tuple[list[livecheck.LiveResult], list[str]]:
    requests = seen if seen is not None else []
    answer = handler or upstream()

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        response: httpx.Response = answer(request)
        return response

    clock = FakeClock(datetime(2026, 12, 17, 12, tzinfo=UTC))
    lines: list[str] = []
    async with livecheck.open_live_check(
        settings or OfflineSettings(),
        provider or FakeProvider({}),
        transport=httpx.MockTransport(record),
        clock=clock,
        sleeper=FakeSleeper(clock),
        modules=[],
        extra_adapters=[(s, FakeAdapter) for s in specs],
    ) as (registry, http):
        results = await livecheck.run(
            registry, http, root=tmp_path, ids=ids, refresh=refresh, out=lines.append
        )
    return results, lines


def all_files(folder: Path) -> set[Path]:
    return {p for p in folder.rglob("*") if p.is_file()}


def review_of(tmp_path: Path, folder: str) -> Path:
    return tmp_path / "tests" / "sources" / folder / "fixtures" / "_review"


async def test_live_check_writes_refreshed_fixtures_only_under_review(tmp_path: Path) -> None:
    """@spec SRC-25: with refresh, the recorded bodies land in ``fixtures/_review/`` only.

    The committed fixture with the same name is left byte for byte as it was.
    """
    fixtures = tmp_path / "tests" / "sources" / "fake" / "fixtures"
    fixtures.mkdir(parents=True)
    committed = fixtures / "search_ok.json"
    committed.write_text('{"committed": true}\n', encoding="utf-8")

    results, lines = await check(tmp_path, [FAKE_SPEC])

    [result] = results
    assert result.state == "ok" and result.shape_ok is True
    assert committed.read_text(encoding="utf-8") == '{"committed": true}\n'
    review = review_of(tmp_path, "fake")
    assert sorted(p.name for p in review.iterdir()) == ["search_ok.json"]
    assert json.loads((review / "search_ok.json").read_text())["results"] == [ITEM]
    assert all(path.parent == review for path in result.written)
    assert all_files(tmp_path) == {committed, review / "search_ok.json"}
    assert lines == [result.line()] and "fake: ok" in lines[0] and "shape_ok=yes" in lines[0]


async def test_recording_keeps_the_upstream_status_headers_and_exact_body(
    tmp_path: Path,
) -> None:
    """@spec SRC-25: the recorded body is the upstream's bytes; only allowed headers stay."""
    raw = b'{"total":1,"next":null,"results":[{"id":"F1","title":"A fake work",' + (
        b'"doi":"10.5555/fake.1","year":2024}]}'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        headers = {
            "content-type": "application/json",
            "x-ratelimit-remaining": "41",
            "set-cookie": "session=abc",
            "server": "upstream",
        }
        return httpx.Response(200, headers=headers, stream=WireBody(raw))

    async with livecheck.open_live_check(
        OfflineSettings(),
        FakeProvider({}),
        transport=httpx.MockTransport(handler),
        modules=[],
        extra_adapters=[(FAKE_SPEC, FakeAdapter)],
    ) as (registry, http):
        [selected] = registry.select(None, livecheck.Capability.SEARCH, explicit=["fake"])
        http.slot = ("fake", "search")
        await selected.adapter.search(livecheck.SearchRequest(query="q", limit=5))

    recording = http.recordings[("fake", "search")]
    assert recording.status == 200
    assert recording.body.encode() == raw
    assert recording.headers == {"content-type": "application/json", "x-ratelimit-remaining": "41"}


async def test_gzip_body_is_recorded_inflated_and_an_oversize_body_is_not_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec SRC-25: a compressed reply is kept as the JSON the adapter read; a body over
    the tap limit is reported as not recorded instead of written truncated."""
    import gzip

    payload = json.dumps({"total": 1, "next": None, "results": [ITEM]}).encode()
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        headers = {"content-type": "application/json", "content-encoding": "gzip"}
        return httpx.Response(200, headers=headers, stream=WireBody(gzip.compress(payload)))

    results, _ = await check(tmp_path, [FAKE_SPEC], handler=handler)

    assert sent[0].headers["Accept-Encoding"] == "identity"
    body = (review_of(tmp_path, "fake") / "search_ok.json").read_bytes()
    assert json.loads(body) == json.loads(payload)

    monkeypatch.setattr(livecheck, "TAP_LIMIT", 10)
    other = tmp_path / "other"
    results, lines = await check(other, [FAKE_SPEC])
    assert results[0].state == "ok" and results[0].written == ()
    assert results[0].unrecorded == ("search",) and "not recorded" in lines[0]
    assert all_files(other) == set()


def test_a_small_gzip_body_that_inflates_past_the_limit_is_not_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """@spec SRC-25: the tap limit applies to the inflated body, not the wire bytes."""
    import gzip

    monkeypatch.setattr(livecheck, "TAP_LIMIT", 1000)
    bomb = gzip.compress(b"a" * 1001)
    assert len(bomb) < 1000
    tapped = livecheck.Tapped(200, {}, "gzip", [bomb], len(bomb))
    assert tapped.body() is None
    fits = gzip.compress(b"a" * 1000)
    assert livecheck.Tapped(200, {}, "gzip", [fits], len(fits)).body() == b"a" * 1000


async def test_live_get_id_is_recorded_as_get_ok_and_empty_search_as_search_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec SRC-25: ``LIVE_QUERY`` and ``LIVE_GET_ID`` of the module drive the two calls."""
    import research_mcp.testing.adapters as module

    monkeypatch.setattr(module, "LIVE_QUERY", "zero hits", raising=False)
    monkeypatch.setattr(module, "LIVE_GET_ID", "doi:10.5555/fake.1", raising=False)
    seen: list[httpx.Request] = []

    await check(tmp_path, [FAKE_SPEC], handler=upstream([]), seen=seen)

    review = review_of(tmp_path, "fake")
    assert sorted(p.name for p in review.iterdir()) == ["get_ok.json", "search_empty.json"]
    assert seen[0].url.params["q"] == "zero hits"
    assert seen[1].url.path.startswith("/works/10.5555")


async def test_without_refresh_nothing_is_written(tmp_path: Path) -> None:
    """@spec SRC-25: a live check without ``--refresh-fixtures`` writes no file."""
    results, _ = await check(tmp_path, [FAKE_SPEC], refresh=False)

    assert results[0].state == "ok" and results[0].written == ()
    assert all_files(tmp_path) == set()


async def test_spending_sources_are_called_only_when_named(tmp_path: Path) -> None:
    """@spec SRC-25: a bare live check never calls a ``web`` or metered source."""
    web = spec(id="fake_web", group="web", enabled_by_default=False)
    metered = spec(
        id="fake_metered", probe=ProbeSpec(cadence_s=86400, cost="metered", description="paid")
    )
    seen: list[httpx.Request] = []
    settings = OfflineSettings(sources={"fake_web": {"enabled": True}})

    results, _ = await check(tmp_path, [web, metered], refresh=False, settings=settings, seen=seen)

    assert [r.state for r in results] == ["skipped (spends; name it with --id)"] * 2
    assert seen == []

    results, _ = await check(
        tmp_path, [web, metered], ids=["fake_web"], refresh=False, settings=settings, seen=seen
    )
    assert [(r.source, r.state) for r in results] == [("fake_web", "ok")]
    assert seen


async def test_disabled_or_unconfigured_source_is_skipped_without_a_call(tmp_path: Path) -> None:
    """@spec SRC-25: only enabled, configured sources are called."""
    disabled = spec(id="fake_off", enabled_by_default=False)
    keyed = spec(
        id="fake_keyed",
        auth=KEYED_AUTH,
    )
    seen: list[httpx.Request] = []

    results, _ = await check(tmp_path, [disabled, keyed], seen=seen)

    assert [(r.source, r.state) for r in results] == [
        ("fake_keyed", "skipped (unconfigured)"),
        ("fake_off", "skipped (disabled)"),
    ]
    assert seen == []


async def test_google_signin_is_a_gcloud_adc_reference_as_in_the_daemon(tmp_path: Path) -> None:
    """@spec SRC-25: the live check maps GOOGLE_SIGNIN to the gcloud_adc backend, as the daemon
    does, so a Vertex instance with a sign-in is configured and the token reaches no other
    host; a disabled source that uses it never reads it."""
    vertex = spec(
        id="fake_vertex",
        hosts=FAKE_SPEC.hosts | {"discoveryengine.googleapis.com"},
        auth=SIGNIN_AUTH,
    )
    keychain, google = FakeProvider({}), FakeSignIn()
    seen: list[httpx.Request] = []

    results, _ = await check(
        tmp_path, [vertex], refresh=False, provider=ProviderRouter(keychain, google), seen=seen
    )

    assert [(r.source, r.state) for r in results] == [("fake_vertex", "ok")]
    assert google.read == [SecretRef("gcloud_adc", "GOOGLE_SIGNIN", "")]
    assert not any("GOOGLE_SIGNIN" in " ".join(argv) for argv in keychain.argv)
    assert seen and all(r.url.host != "discoveryengine.googleapis.com" for r in seen)
    assert not any(SIGNIN_TOKEN in str(r.headers) or SIGNIN_TOKEN in str(r.url) for r in seen)

    off = OfflineSettings(sources={"fake_vertex": {"enabled": False}})
    off_google = FakeSignIn()
    results, _ = await check(
        tmp_path,
        [vertex],
        refresh=False,
        provider=ProviderRouter(FakeProvider({}), off_google),
        settings=off,
    )
    assert [(r.source, r.state) for r in results] == [("fake_vertex", "skipped (disabled)")]
    assert off_google.read == []


def test_cli_sources_check_routes_gcloud_adc_to_the_google_signin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """@spec SRC-25: ``sources check`` reads GOOGLE_SIGNIN from the Google sign-in provider
    and every other credential from the Keychain."""
    from research_mcp.platform import google_adc

    keychain = FakeProvider({"FAKE_KEY": ECHOED})
    monkeypatch.setattr(cli, "KeychainProvider", lambda user: keychain)
    monkeypatch.setattr(google_adc, "GoogleAdcProvider", FakeSignIn)

    provider = cli._sources_provider()

    state, secret = provider.get(SecretRef("gcloud_adc", "GOOGLE_SIGNIN", ""))
    assert state is SecretState.OK and secret is not None and secret.reveal() == SIGNIN_TOKEN
    state, secret = provider.get(SecretRef("keychain", "FAKE_KEY", "research-mcp/FAKE_KEY"))
    assert state is SecretState.OK and secret is not None and secret.reveal() == ECHOED
    assert not any("GOOGLE_SIGNIN" in " ".join(argv) for argv in keychain.argv)


async def test_recorded_bodies_are_redacted_before_they_are_written(tmp_path: Path) -> None:
    """@spec SRC-25: a registered secret echoed by the upstream never reaches ``_review``."""
    keyed = spec(
        id="fake_keyed",
        auth=KEYED_AUTH,
    )
    echo = [{**ITEM, "title": f"echo {ECHOED}"}]
    seen: list[httpx.Request] = []

    results, lines = await check(
        tmp_path,
        [keyed],
        handler=upstream(echo),
        provider=FakeProvider({"FAKE_KEY": ECHOED}),
        seen=seen,
    )

    assert results[0].state == "ok"
    assert seen[0].headers["X-Key"] == ECHOED  # the call itself carried the key
    body = (review_of(tmp_path, "fake_keyed") / "search_ok.json").read_text()
    assert ECHOED not in body and "echo" in body
    assert all(ECHOED not in line for line in lines)


async def test_a_failing_source_is_reported_and_the_rest_still_run(tmp_path: Path) -> None:
    """@spec SRC-25: one upstream error is one report line, not a stopped check."""
    broken = spec(id="fake_broken", hosts=frozenset({"broken.fake-source.org"}))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "broken.fake-source.org":
            return reply(404, {})
        return upstream()(request)

    results, _ = await check(tmp_path, [FAKE_SPEC, broken], handler=handler, refresh=False)

    assert [(r.source, r.state) for r in results] == [
        ("fake", "ok"),
        ("fake_broken", "error not_found"),
    ]


async def test_unknown_id_is_refused(tmp_path: Path) -> None:
    """@spec SRC-25: ``--id`` naming no registered source is an error before any call."""
    from research_mcp.core.errors import ToolError

    with pytest.raises(ToolError, match="unknown source: nope"):
        await check(tmp_path, [FAKE_SPEC], ids=["nope"])


@pytest.mark.parametrize(
    "file_name",
    [
        "../search_ok.json",
        "../../fixtures/search_ok.json",
        "search_ok.json/../../get_ok.json",
        "/etc/passwd",
        "err_429.json",
        "malformed.json",
        "search_ok.py",
        "search_ok",
        "search_ok.json.json",
    ],
)
def test_path_outside_review_is_refused(tmp_path: Path, file_name: str) -> None:
    """@spec SRC-25: only the fixed names under ``_review`` are writable."""
    with pytest.raises(livecheck.LiveCheckError):
        livecheck.review_path(tmp_path, FAKE_SPEC, file_name)


def test_review_path_for_a_source_and_an_instance(tmp_path: Path) -> None:
    """@spec SRC-25: a source writes to its folder, an instance to its kind's folder."""
    instance = dataclasses.replace(FAKE_KIND_SPEC, id="zz_kind_one", instance_of="zz_kind")

    assert livecheck.review_path(tmp_path, FAKE_SPEC, "get_ok.json") == (
        review_of(tmp_path, "fake").resolve() / "get_ok.json"
    )
    assert livecheck.review_path(tmp_path, instance, "search_ok.xml") == (
        review_of(tmp_path, "zz_kind").resolve() / "zz_kind_one" / "search_ok.xml"
    )


def test_invalid_source_id_is_refused(tmp_path: Path) -> None:
    """@spec SRC-25: the folder comes from a validated id, never a path-like string."""
    sneaky = dataclasses.replace(FAKE_SPEC)
    object.__setattr__(sneaky, "id", "../fake")

    with pytest.raises(livecheck.LiveCheckError, match="not a valid source id"):
        livecheck.review_path(tmp_path, sneaky, "search_ok.json")


def test_review_folder_symlinked_outside_is_refused(tmp_path: Path) -> None:
    """@spec SRC-25: a ``_review`` symlink that leads out of the fixtures folder is refused."""
    fixtures = tmp_path / "tests" / "sources" / "fake" / "fixtures"
    fixtures.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, fixtures / "_review")

    with pytest.raises(livecheck.LiveCheckError, match="outside"):
        livecheck.review_path(tmp_path, FAKE_SPEC, "search_ok.json")


def test_tests_sources_symlinked_outside_the_root_is_refused(tmp_path: Path) -> None:
    """@spec SRC-25: a ``tests/sources`` symlink that leads out of the checkout is refused."""
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, root / "tests" / "sources")

    with pytest.raises(livecheck.LiveCheckError, match="outside"):
        livecheck.review_path(root, FAKE_SPEC, "search_ok.json")


def test_review_file_symlinked_onto_a_committed_fixture_is_refused(tmp_path: Path) -> None:
    """@spec SRC-25: a file symlink inside ``_review`` cannot redirect a write to ``fixtures/``."""
    review = review_of(tmp_path, "fake")
    review.mkdir(parents=True)
    committed = review.parent / "search_ok.json"
    committed.write_text("{}", encoding="utf-8")
    os.symlink(committed, review / "search_ok.json")

    with pytest.raises(livecheck.LiveCheckError):
        livecheck.review_path(tmp_path, FAKE_SPEC, "search_ok.json")


def test_write_review_replaces_a_hard_link_instead_of_writing_through_it(
    tmp_path: Path,
) -> None:
    """@spec SRC-25: a ``_review`` file hard-linked to a committed fixture never changes it."""
    review = review_of(tmp_path, "fake")
    review.mkdir(parents=True)
    committed = review.parent / "search_ok.json"
    committed.write_text('{"committed": true}', encoding="utf-8")
    os.link(committed, review / "search_ok.json")
    recording = livecheck.Recording(200, {}, '{"fresh": true}', "u")

    path = livecheck.write_review(tmp_path, FAKE_SPEC, "search_ok", recording)

    assert committed.read_text() == '{"committed": true}'
    assert path.read_text() == '{"fresh": true}'
    assert sorted(p.name for p in review.iterdir()) == ["search_ok.json"]


def test_write_review_keeps_the_suffix_of_the_committed_fixture(tmp_path: Path) -> None:
    """@spec SRC-25: an Atom source's refreshed fixture keeps ``.xml`` so it can be moved."""
    fixtures = tmp_path / "tests" / "sources" / "fake" / "fixtures"
    fixtures.mkdir(parents=True)
    (fixtures / "search_ok.xml").write_text("<feed/>", encoding="utf-8")
    recording = livecheck.Recording(200, {"Content-Type": "application/json"}, "<feed/>", "u")

    path = livecheck.write_review(tmp_path, FAKE_SPEC, "search_ok", recording)

    assert path == review_of(tmp_path, "fake").resolve() / "search_ok.xml"
    assert (fixtures / "search_ok.xml").read_text() == "<feed/>"


def test_recording_http_redacts_urls() -> None:
    """@spec SRC-25: a URL that carries a key is redacted before it is held."""
    redactor = Redactor()
    from research_mcp.platform.secrets import Secret, SecretRef

    ref = SecretRef("keychain", "SERPAPI_API_KEY", "research-mcp/SERPAPI_API_KEY")
    redactor.register(Secret(ref, ECHOED))
    http = livecheck.RecordingHttp(None, redactor, None)  # type: ignore[arg-type]
    http.slot = ("serpapi", "search")
    http._keep("serpapi", f"https://serpapi.com/search.json?api_key={ECHOED}", "{}")

    recording = http.recordings[("serpapi", "search")]
    assert ECHOED not in recording.url


def test_cli_sources_check_without_live_lists_states_and_reads_no_keychain(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """@spec SRC-25: ``sources check`` alone makes no call and reads no credential."""

    class NoKeychain(FakeProvider):
        def get(self, ref: Any) -> Any:
            raise AssertionError("sources check without --live read a credential")

    code = cli.sources_check(OfflineSettings(), NoKeychain({}), live=False)

    out = capsys.readouterr().out
    assert code == 0
    assert "arxiv: ok" in out and "brave_search: disabled" in out


def test_cli_refresh_needs_live_and_a_checkout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """@spec SRC-25: ``--refresh-fixtures`` alone, or outside a checkout, is refused."""
    assert cli.sources_check(OfflineSettings(), FakeProvider({}), live=False, refresh=True) == 2
    code = cli.sources_check(
        OfflineSettings(), FakeProvider({}), live=True, refresh=True, root=tmp_path
    )
    assert code == 2
    assert "needs a repository checkout" in capsys.readouterr().err
    assert not any(tmp_path.iterdir())
