"""Source state evaluation: a pure function of its inputs, with no I/O (LLD-health-v3 5.5).

``HealthService.evaluate`` (M1-25) reads the stores and calls ``evaluate_source``. This
module also owns the types other health units import: ``HealthEvent`` and ``EventKind``
(LLD-health-v3 2.6) and ``CredentialStateView`` (LLD-health-v3 5.7; M1-plan-v6 2.2).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from research_mcp.core.models import CallRecord
from research_mcp.sources.registry import next_local_midnight

EventKind = Literal[
    "source_down",
    "credential_invalid",
    "credential_expiring",
    "quota_low",
    "source_deprecated",
    "disk_warning",
    "archive_unavailable",
    "review_batch_ready",
    "cache_trash_purge_notice",
    "cache_mcp_discard",
    "keychain_locked",
    "daemon_down",
    "doctor_summary",
    "digest",
]

SourceState = Literal[
    "disabled",
    "unconfigured",
    "down",
    "credential_invalid",
    "budget_exhausted",
    "rate_limited",
    "degraded",
    "credential_expiring",
    "deprecated",
    "ok",
]

CredentialState = Literal[
    "ok",
    "expiring_soon",
    "invalid",
    "missing",
    "keychain_locked",
    "quota_low",
    "unknown_expiry",
]

# A 429 whose wait is at most this long is retried and counts toward ``degraded``; a
# longer one sets ``rate_limited(until)`` (PRD-health-v4 2.4; LLD-platform 6.1).
SHORT_RETRY_S = 60
# Degraded rules need this many calls so one failed call does not flap the state.
MIN_CALLS = 5
DOWN_AFTER_FAILURES = 3
ERROR_RATE = 0.10
LATENCY_FACTOR = 3
QUOTA_LOW_PCT = 10.0
# ``rl_reset`` numbers at or above this are Unix times, below it seconds after ``ts``.
_EPOCH_FLOOR = 1_000_000_000


@dataclass(frozen=True)
class HealthEvent:
    kind: EventKind
    subject: str
    severity: Literal["info", "warning", "critical"]
    ui_path: str | None
    dedupe_key: str
    body: str = ""
    urgent: bool = False
    install_critical: bool = False


@dataclass(frozen=True)
class CredentialStateView:
    name: str
    state: CredentialState
    days_left: int | None = None


@dataclass(frozen=True)
class CallSummary:
    ts: datetime
    status: int | None
    error_code: str | None
    latency_ms: int


@dataclass(frozen=True)
class EvalInputs:
    enabled: bool
    unconfigured_reason: str | None
    last_calls: Sequence[CallSummary]
    calls_15m: Sequence[CallSummary]
    consecutive_failures: int
    last_probe_shape_ok: bool | None
    rate_limited_until: datetime | None
    budget_reset_at: datetime | None
    calls_today: int
    budget_cap: int | None
    baseline_p95_ms: int | None
    quota_pct: float | None
    required_credentials: Mapping[str, CredentialStateView]
    shutdown_on: date | None
    now: datetime


@dataclass(frozen=True)
class Evaluation:
    state: SourceState
    reason: str | None = None
    fix_hint: str | None = None
    until: datetime | None = None
    reset: datetime | None = None
    days: int | None = None


def _is_error(call: CallSummary) -> bool:
    # A missing record is not a failing source (LLD-health-v3 5.5) [assumption].
    return call.error_code is not None and call.error_code != "not_found"


def _p95(calls: Sequence[CallSummary]) -> int:
    ordered = sorted(call.latency_ms for call in calls)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def _down(inp: EvalInputs) -> str | None:
    if inp.consecutive_failures >= DOWN_AFTER_FAILURES:
        return f"{inp.consecutive_failures} probes failed in a row."
    if len(inp.calls_15m) >= MIN_CALLS and all(_is_error(c) for c in inp.calls_15m):
        return f"All {len(inp.calls_15m)} calls in the last 15 minutes failed."
    if inp.last_probe_shape_ok is False:
        return "The last probe returned an unexpected response format."
    return None


def _budget(inp: EvalInputs) -> datetime | None:
    if inp.budget_reset_at is not None and inp.budget_reset_at > inp.now:
        return inp.budget_reset_at
    if inp.budget_cap is not None and inp.calls_today >= inp.budget_cap:
        return next_local_midnight(inp.now)
    return None


def _degraded(inp: EvalInputs) -> str | None:
    calls = inp.last_calls
    if len(calls) >= MIN_CALLS:
        errors = sum(_is_error(c) for c in calls)
        if errors / len(calls) > ERROR_RATE:
            return f"{errors} of the last {len(calls)} calls failed."
        if inp.baseline_p95_ms is not None and _p95(calls) > LATENCY_FACTOR * inp.baseline_p95_ms:
            return f"p95 latency {_p95(calls)} ms is over 3x the {inp.baseline_p95_ms} ms baseline."
    if any(_short_429(c, inp.rate_limited_until) for c in calls):
        return "The provider answered 429 (rate limit) recently."
    if inp.quota_pct is not None and inp.quota_pct < QUOTA_LOW_PCT:
        return f"Quota is at {inp.quota_pct:.0f}%."
    return None


def _short_429(call: CallSummary, rate_limited_until: datetime | None) -> bool:
    """A 429 retried within 60 s. ``CallSummary`` carries no wait, so a 429 that started the
    stored cool-off (more than 60 s before ``rate_limited_until``) is the long kind, which
    is rule 6 and clears at its time (HLTH-12) [assumption]. A budget 429 is rule 5."""
    if call.status != 429 or call.error_code == "budget_exhausted":
        return False
    if rate_limited_until is None or call.ts > rate_limited_until:
        return True
    return (rate_limited_until - call.ts).total_seconds() <= SHORT_RETRY_S


def _credential(inp: EvalInputs, state: CredentialState) -> list[CredentialStateView]:
    return sorted(
        (v for v in inp.required_credentials.values() if v.state == state), key=lambda v: v.name
    )


# @spec HLTH-10, HLTH-12
def evaluate_source(inp: EvalInputs) -> Evaluation:
    """Apply the source state table; the first rule that holds, the most severe, wins.

    ``rate_limited`` and ``budget_exhausted`` hold only while their time is after ``now``,
    so the state clears at that time on the next read (HLTH-12).
    """
    if not inp.enabled:
        return Evaluation("disabled", "Disabled in settings.")
    if inp.unconfigured_reason is not None:
        return Evaluation("unconfigured", inp.unconfigured_reason)
    if (reason := _down(inp)) is not None:
        return Evaluation("down", reason)
    if invalid := _credential(inp, "invalid"):
        names = ", ".join(v.name for v in invalid)
        return Evaluation(
            "credential_invalid",
            f"Required credential {names} is invalid.",
            "Replace the credential on the Credentials page.",
        )
    if (reset := _budget(inp)) is not None:
        return Evaluation("budget_exhausted", "The budget is spent.", reset=reset)
    if inp.rate_limited_until is not None and inp.rate_limited_until > inp.now:
        until = inp.rate_limited_until
        return Evaluation("rate_limited", "The provider asked to wait.", until=until)
    if (reason := _degraded(inp)) is not None:
        return Evaluation("degraded", reason)
    if expiring := _credential(inp, "expiring_soon"):
        days = min((v.days_left for v in expiring if v.days_left is not None), default=None)
        names = ", ".join(v.name for v in expiring)
        return Evaluation(
            "credential_expiring",
            f"Credential {names} expires soon.",
            "Renew the credential before it expires.",
            days=days,
        )
    if inp.shutdown_on is not None:
        days = max(0, (inp.shutdown_on - inp.now.astimezone().date()).days)
        return Evaluation(
            "deprecated", f"The provider shuts this source down on {inp.shutdown_on}.", days=days
        )
    return Evaluation("ok")


def _reset_time(ts: datetime, rl_reset: str | None) -> datetime | None:
    if rl_reset is None or not rl_reset.strip():
        return None
    text = rl_reset.strip()
    if text.isdigit():
        try:
            value = int(text)
            if value >= _EPOCH_FLOOR:
                return datetime.fromtimestamp(value, UTC)
            return ts + timedelta(seconds=value)
        except (OverflowError, OSError, ValueError):
            # An upstream header out of range is ignored, not raised.
            return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


# @spec HLTH-12
def cooloff_from_call(
    record: CallRecord,
) -> tuple[Literal["rate_limited", "budget_exhausted"], datetime] | None:
    """The cool-off a call record starts: the column to set and its time, or None.

    A ``rate_limited`` record with a wait over 60 s gives ``rate_limited_until``; a
    ``budget_exhausted`` record gives ``budget_reset_at`` (LLD-health-v3 2.7, 5.3). A
    budget response with no reset time resets at the next local midnight [assumption].
    """
    ts = record.ts if record.ts.tzinfo is not None else record.ts.replace(tzinfo=UTC)
    when = _reset_time(ts, record.rl_reset)
    if record.error_code == "budget_exhausted":
        if when is None or when <= ts:
            when = next_local_midnight(ts)
        return "budget_exhausted", when
    long_wait = when is not None and (when - ts).total_seconds() > SHORT_RETRY_S
    if record.error_code == "rate_limited" and when is not None and long_wait:
        return "rate_limited", when
    return None
