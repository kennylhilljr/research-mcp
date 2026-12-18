"""The wall-clock scheduler (LLD-platform-v2 5.5).

asyncio timers stall while the Mac sleeps, so every ``TICK_S`` the scheduler compares the
wall clock with each job's next due time in ``state.db.schedule_runs``. A daily job that
was missed, however many days ago, runs once and is then due at its next local time; an
interval job runs the first time it is seen and then each time its interval has passed;
one marked ``at_start`` also runs on the first tick of each ``Scheduler`` (every daemon
start), whatever ``state.db`` says. An hourly job runs at a fixed minute of each hour.

The health jobs (LLD-health-v3 5.3, 5.4) use two of these: one ``probe:<source>`` interval
job per enabled, configured source, whose next due time adds 0 to 10% jitter, and
``health_rollup`` at minute 5 of every hour.
"""

from __future__ import annotations

import logging
import random
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta, tzinfo

import anyio
from anyio.abc import TaskStatus

from research_mcp.core.context import correlation_id
from research_mcp.core.models import Clock, Sleeper
from research_mcp.platform.stores import StateStore

_log = logging.getLogger(__name__)

TICK_S = 60.0
PROBE_JITTER = 0.1  # 0 to 10% of the cadence (LLD-health-v3 5.4)
ROLLUP_MINUTE = 5  # health_rollup runs at minute 5 of every hour (LLD-health-v3 5.3)

ScheduledJob = Callable[[], Awaitable[None]]


@dataclass(frozen=True)
class Daily:
    """Once a day at a local time."""

    at: time


@dataclass(frozen=True)
class Every:
    """Every ``seconds``; with ``at_start``, also once at each start even when not yet due.

    ``jitter`` stretches each interval by a uniform 0 to ``jitter`` share of ``seconds``."""

    seconds: float
    at_start: bool = False
    jitter: float = 0.0


@dataclass(frozen=True)
class Hourly:
    """Once an hour at ``minute`` past the hour."""

    minute: int


def probe_job(source: str) -> str:
    """The ``schedule_runs.job`` name of a source's probe (LLD-health-v3 5.4)."""
    return f"probe:{source}"


class _AnyioSleeper:
    async def sleep(self, seconds: float) -> None:
        await anyio.sleep(seconds)


@dataclass(frozen=True)
class _Entry:
    name: str
    schedule: Daily | Every | Hourly
    run: ScheduledJob


class Scheduler:
    """Runs registered jobs when their wall-clock due time has passed.

    ``tz`` is the zone of daily and hourly times; ``None`` is the system's local zone.
    ``rng`` draws the jitter of interval jobs, so tests can fix it.
    """

    def __init__(
        self,
        state: StateStore,
        clock: Clock,
        *,
        tz: tzinfo | None = None,
        sleeper: Sleeper | None = None,
        tick_s: float = TICK_S,
        rng: random.Random | None = None,
    ) -> None:
        self._state = state
        self._clock = clock
        self._tz = tz
        self._sleeper = sleeper or _AnyioSleeper()
        self._tick_s = tick_s
        self._rng = rng or random.Random()  # noqa: S311 - jitter, not security
        self._entries: list[_Entry] = []
        self.last_tick: datetime | None = None
        self.running = False
        self._started = False

    def add(self, name: str, schedule: Daily | Every | Hourly, run: ScheduledJob) -> None:
        self._entries.append(_Entry(name, schedule, run))

    # @spec HLTH-2
    def add_probe(self, source: str, cadence_s: float, run: ScheduledJob) -> None:
        """One due time in ``schedule_runs`` for ``source`` (``job = "probe:<source>"``):
        after each probe or skip it is ``now + cadence_s * (1 + u)``, ``u`` uniform from 0
        to 0.1 (LLD-health-v3 5.4). Add it for enabled, configured sources only."""
        self.add(probe_job(source), Every(cadence_s, jitter=PROBE_JITTER), run)

    def add_rollup(self, run: ScheduledJob) -> None:
        """``health_rollup`` at minute 5 of every hour (LLD-health-v3 5.3)."""
        self.add("health_rollup", Hourly(ROLLUP_MINUTE), run)

    async def run(self, *, task_status: TaskStatus[None] = anyio.TASK_STATUS_IGNORED) -> None:
        """Tick now, report started, then tick every ``tick_s`` until cancelled."""
        self.running = True
        try:
            await self.tick()
            task_status.started()
            while True:
                await self._sleeper.sleep(self._tick_s)
                await self.tick()
        finally:
            self.running = False

    # @spec PLAT-76
    async def tick(self) -> list[str]:
        """Run every job that is due now; return their names in registration order."""
        now = self._clock.now()
        at_start = not self._started
        self._started = True
        ran: list[str] = []
        for entry in self._entries:
            row = await self._state.schedule_get(entry.name)
            if row is None and isinstance(entry.schedule, Daily | Hourly):
                # First sight of a daily or hourly job: due at its next time, not now.
                await self._state.schedule_set(entry.name, None, self._next(entry, now))
                continue
            # An at_start interval job runs at start even when state.db says it is not due.
            start_run = at_start and isinstance(entry.schedule, Every) and entry.schedule.at_start
            if row is not None and now < row.next_due_at and not start_run:
                continue
            await self._run(entry)
            ran.append(entry.name)
            # The next due time counts from now, so missed days collapse into this one run.
            await self._state.schedule_set(entry.name, now, self._next(entry, now))
        self.last_tick = now
        return ran

    async def _run(self, entry: _Entry) -> None:
        token = correlation_id.set(uuid.uuid4().hex)
        try:
            await entry.run()
        except Exception:  # noqa: BLE001 - one failing job never stops the scheduler
            # No exception text: it may carry a path, an upstream body or a secret.
            _log.warning("scheduler.job_failed", extra={"operation": entry.name})
        finally:
            correlation_id.reset(token)

    def _next(self, entry: _Entry, now: datetime) -> datetime:
        schedule = entry.schedule
        if isinstance(schedule, Every):
            stretch = 1 + self._rng.uniform(0, schedule.jitter) if schedule.jitter else 1
            return now + timedelta(seconds=schedule.seconds * stretch)
        if isinstance(schedule, Hourly):
            local = now.astimezone(self._tz)
            due = local.replace(minute=schedule.minute, second=0, microsecond=0)
            if due <= local:
                due += timedelta(hours=1)
            return due.astimezone(now.tzinfo)
        local = now.astimezone(self._tz)
        day = local.date()
        while True:
            due = self._local(datetime.combine(day, schedule.at))
            if due > now:
                return due
            day += timedelta(days=1)

    def _local(self, naive: datetime) -> datetime:
        if self._tz is None:
            return naive.astimezone()  # the system zone, with its offset on that day
        return naive.replace(tzinfo=self._tz)
