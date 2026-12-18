from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from research_mcp.core.models import CallRecord
from research_mcp.services.health_eval import (
    CallSummary,
    CredentialStateView,
    EvalInputs,
    Evaluation,
    HealthEvent,
    cooloff_from_call,
    evaluate_source,
)
from research_mcp.sources.registry import next_local_midnight

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def ok_call(
    latency_ms: int = 100, status: int | None = 200, code: str | None = None
) -> CallSummary:
    return CallSummary(
        ts=NOW - timedelta(minutes=1), status=status, error_code=code, latency_ms=latency_ms
    )


def bad_call(code: str = "upstream_error", status: int | None = 500) -> CallSummary:
    return ok_call(status=status, code=code)


def inputs(**changes: object) -> EvalInputs:
    base = EvalInputs(
        enabled=True,
        unconfigured_reason=None,
        last_calls=[ok_call() for _ in range(10)],
        calls_15m=[ok_call() for _ in range(10)],
        consecutive_failures=0,
        last_probe_shape_ok=True,
        rate_limited_until=None,
        budget_reset_at=None,
        calls_today=0,
        budget_cap=None,
        baseline_p95_ms=None,
        quota_pct=None,
        required_credentials={},
        shutdown_on=None,
        now=NOW,
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def cred(name: str, state: str, days: int | None = None) -> dict[str, CredentialStateView]:
    return {name: CredentialStateView(name, state, days)}  # type: ignore[arg-type]


def record(code: str | None, rl_reset: str | None, status: int = 429) -> CallRecord:
    return CallRecord(
        ts=NOW,
        source="openalex",
        op="search",
        status=status,
        error_code=code,
        latency_ms=50,
        bytes=0,
        rl_remaining=None,
        rl_reset=rl_reset,
        cred_expires_at=None,
        correlation_id=None,
        attempt=1,
    )


# One input per rule of the table (LLD-health-v3 5.5), each producing its own state.
RULES: list[tuple[str, dict[str, object]]] = [
    ("disabled", {"enabled": False}),
    ("unconfigured", {"unconfigured_reason": "Missing credential OPENALEX_KEY."}),
    ("down", {"consecutive_failures": 3}),
    ("credential_invalid", {"required_credentials": cred("BAD", "invalid")}),
    ("budget_exhausted", {"budget_reset_at": NOW + timedelta(hours=1)}),
    ("rate_limited", {"rate_limited_until": NOW + timedelta(minutes=5)}),
    ("degraded", {"quota_pct": 5.0}),
    ("credential_expiring", {"required_credentials": cred("OLD", "expiring_soon", 7)}),
    ("deprecated", {"shutdown_on": date(2027, 1, 1)}),
]


@pytest.mark.parametrize(("state", "change"), RULES, ids=[s for s, _ in RULES])
def test_each_rule_produces_its_state(state: str, change: dict[str, object]) -> None:
    """@spec HLTH-10: Each rule of the source state table produces its state on its own."""
    assert evaluate_source(inputs(**change)).state == state


def test_no_rule_is_ok() -> None:
    """@spec HLTH-10: With no rule applying the state is ok."""
    assert evaluate_source(inputs()) == Evaluation("ok")


def test_worst_state_wins() -> None:
    """@spec HLTH-10: With several rules applying, the most severe state wins, in table order."""
    for index, (state, _) in enumerate(RULES):
        merged: dict[str, object] = {}
        creds: dict[str, CredentialStateView] = {}
        for _, change in RULES[index:]:
            for key, value in change.items():
                if key == "required_credentials":
                    creds.update(value)  # type: ignore[call-overload]
                else:
                    merged[key] = value
        assert evaluate_source(inputs(**merged, required_credentials=creds)).state == state


def test_down_rules() -> None:
    """@spec HLTH-10: Down on three failed probes, five failed calls in 15 min or a shape change."""
    assert evaluate_source(inputs(consecutive_failures=2)).state == "ok"
    assert evaluate_source(inputs(calls_15m=[bad_call()] * 5)).state == "down"
    assert evaluate_source(inputs(calls_15m=[bad_call()] * 4)).state == "ok"
    mixed = [bad_call()] * 5 + [ok_call()]
    assert evaluate_source(inputs(calls_15m=mixed)).state != "down"
    assert evaluate_source(inputs(calls_15m=[bad_call("not_found", 404)] * 5)).state == "ok"
    assert evaluate_source(inputs(last_probe_shape_ok=False)).state == "down"
    assert evaluate_source(inputs(last_probe_shape_ok=None)).state == "ok"


def test_degraded_rules() -> None:
    """@spec HLTH-10: Degraded on error rate, latency over 3x baseline, a short 429 or low quota."""
    nine_ok = [ok_call() for _ in range(9)]
    assert evaluate_source(inputs(last_calls=[bad_call(), *nine_ok])).state == "ok"  # 10%
    two_bad = [bad_call(), bad_call(), *nine_ok[:8]]
    assert evaluate_source(inputs(last_calls=two_bad)).state == "degraded"
    # Fewer than five calls never trip the rate rules.
    assert evaluate_source(inputs(last_calls=[bad_call()] * 4)).state == "ok"
    slow = [ok_call(latency_ms=400) for _ in range(10)]
    assert evaluate_source(inputs(last_calls=slow, baseline_p95_ms=100)).state == "degraded"
    assert evaluate_source(inputs(last_calls=slow, baseline_p95_ms=150)).state == "ok"
    assert evaluate_source(inputs(last_calls=slow, baseline_p95_ms=None)).state == "ok"
    one_429 = [ok_call(status=429, code="rate_limited")]
    assert evaluate_source(inputs(last_calls=one_429)).state == "degraded"
    assert evaluate_source(inputs(quota_pct=10.0)).state == "ok"
    assert evaluate_source(inputs(quota_pct=9.9)).state == "degraded"


def test_credential_rules() -> None:
    """@spec HLTH-10: Invalid and expiring required credentials; the smallest days wins."""
    got = evaluate_source(inputs(required_credentials=cred("KEY", "invalid")))
    assert got.state == "credential_invalid" and got.reason is not None and "KEY" in got.reason
    both = {**cred("A", "expiring_soon", 9), **cred("B", "expiring_soon", 2)}
    got = evaluate_source(inputs(required_credentials=both))
    assert (got.state, got.days) == ("credential_expiring", 2)
    for state in ("ok", "unknown_expiry", "quota_low"):
        assert evaluate_source(inputs(required_credentials=cred("K", state))).state == "ok"


def test_deprecated_days() -> None:
    """@spec HLTH-10: Deprecated carries the days left until the shutdown date."""
    today = NOW.astimezone().date()
    got = evaluate_source(inputs(shutdown_on=today + timedelta(days=31)))
    assert (got.state, got.days) == ("deprecated", 31)
    assert evaluate_source(inputs(shutdown_on=today - timedelta(days=2))).days == 0


def test_rate_limited_sets_and_clears_at_its_time() -> None:
    """@spec HLTH-12: rate_limited(until) holds before its time and clears at it."""
    until = NOW + timedelta(minutes=10)
    got = evaluate_source(inputs(rate_limited_until=until))
    assert (got.state, got.until) == ("rate_limited", until)
    assert evaluate_source(inputs(rate_limited_until=until, now=until)).state == "ok"
    assert (
        evaluate_source(inputs(rate_limited_until=until, now=until + timedelta(seconds=1))).state
        == "ok"
    )


def test_long_429_does_not_linger_as_degraded() -> None:
    """@spec HLTH-12: A long 429 does not keep the source degraded after its cool-off."""
    until = NOW + timedelta(minutes=10)
    long_429 = CallSummary(ts=NOW, status=429, error_code="rate_limited", latency_ms=10)
    later = until + timedelta(seconds=1)
    assert (
        evaluate_source(inputs(last_calls=[long_429], rate_limited_until=until, now=later)).state
        == "ok"
    )
    short = CallSummary(
        ts=until - timedelta(seconds=30), status=429, error_code="rate_limited", latency_ms=10
    )
    assert (
        evaluate_source(inputs(last_calls=[short], rate_limited_until=until, now=later)).state
        == "degraded"
    )
    after = CallSummary(ts=later, status=429, error_code="rate_limited", latency_ms=10)
    assert (
        evaluate_source(inputs(last_calls=[after], rate_limited_until=until, now=later)).state
        == "degraded"
    )
    budget = CallSummary(ts=NOW, status=429, error_code="budget_exhausted", latency_ms=10)
    assert evaluate_source(inputs(last_calls=[budget])).state == "ok"


def test_budget_exhausted_sets_and_clears_at_its_time() -> None:
    """@spec HLTH-12: budget_exhausted(reset) from a provider response clears at the reset time."""
    reset = NOW + timedelta(hours=3)
    got = evaluate_source(inputs(budget_reset_at=reset))
    assert (got.state, got.reset) == ("budget_exhausted", reset)
    assert evaluate_source(inputs(budget_reset_at=reset, now=reset)).state == "ok"


def test_budget_cap_resets_at_local_midnight() -> None:
    """@spec HLTH-12: The owner's cap is budget_exhausted until the next local midnight."""
    got = evaluate_source(inputs(budget_cap=100, calls_today=100))
    assert (got.state, got.reset) == ("budget_exhausted", next_local_midnight(NOW))
    assert evaluate_source(inputs(budget_cap=100, calls_today=99)).state == "ok"


def test_cooloff_from_a_long_429() -> None:
    """@spec HLTH-12: A 429 waiting over 60 s sets rate_limited_until; a short one does not."""
    long_iso = (NOW + timedelta(seconds=120)).isoformat().replace("+00:00", "Z")
    assert cooloff_from_call(record("rate_limited", long_iso)) == (
        "rate_limited",
        NOW + timedelta(seconds=120),
    )
    assert cooloff_from_call(record("rate_limited", "90")) == (
        "rate_limited",
        NOW + timedelta(seconds=90),
    )
    assert cooloff_from_call(record("rate_limited", "60")) is None
    assert cooloff_from_call(record("rate_limited", None)) is None
    assert cooloff_from_call(record("rate_limited", "garbage")) is None
    epoch = int((NOW + timedelta(minutes=5)).timestamp())
    assert cooloff_from_call(record("rate_limited", str(epoch))) == (
        "rate_limited",
        NOW + timedelta(minutes=5),
    )
    assert cooloff_from_call(record(None, "300", status=200)) is None
    for bad in ("9" * 40, "9" * 5000, "\u00b2"):
        assert cooloff_from_call(record("rate_limited", bad)) is None


def test_cooloff_from_a_budget_response() -> None:
    """@spec HLTH-12: A budget response sets budget_reset_at, else the next local midnight."""
    reset = NOW + timedelta(hours=2)
    iso = reset.isoformat()
    assert cooloff_from_call(record("budget_exhausted", iso)) == ("budget_exhausted", reset)
    assert cooloff_from_call(record("budget_exhausted", None)) == (
        "budget_exhausted",
        next_local_midnight(NOW),
    )
    # The evaluated state then follows and clears at that time.
    _, when = cooloff_from_call(record("budget_exhausted", iso)) or ("", NOW)
    assert evaluate_source(inputs(budget_reset_at=when)).state == "budget_exhausted"
    assert evaluate_source(inputs(budget_reset_at=when, now=when)).state == "ok"


def test_health_event_defaults() -> None:
    """@spec HLTH-10: HealthEvent has the LLD 2.6 fields and defaults for the v2 additions."""
    event = HealthEvent("source_down", "OpenAlex is down", "warning", "/ui/sources/openalex", "k")
    assert (event.body, event.urgent, event.install_critical) == ("", False, False)
