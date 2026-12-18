"""``robots.txt`` rules for docs sites, held in memory per host (LLD-sources-v3 5.11).

The file is fetched through the shared HTTP client, so host policy, rate limits and
telemetry apply, and parsed with ``urllib.robotparser``. Nothing is written to disk.

Outcomes of the fetch (RFC 9309 2.3.1, as the LLD reads it):

- 2xx: the rules apply.
- 404 or another 4xx (401, 403): everything is allowed.
- 429: the error is raised and nothing is cached, so the next call asks again once the
  HTTP client's rate limit allows it ``[assumption]``.
- 5xx, a timeout, a body over the cap, or any other failure: everything is disallowed
  until the next refresh ``[assumption: conservative]``. The call that made the fetch
  raises the fetch's own error, so a caller sees ``upstream_error``, ``upstream_timeout``
  or ``too_large`` rather than a policy refusal; later calls within the TTL get False.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.models import Clock

if TYPE_CHECKING:
    from research_mcp.platform.http import HttpPort

# RFC 9309 2.5: a crawler must parse at least 500 KiB.
ROBOTS_MAX_BYTES = 512_000


@dataclass(frozen=True)
class _Rules:
    parser: RobotFileParser | None  # None: everything is disallowed
    expires: datetime


def _allow_all() -> RobotFileParser:
    parser = RobotFileParser()
    parser.parse([])
    return parser


class RobotsCache:
    """Answers whether a URL may be fetched, from each host's ``robots.txt``."""

    def __init__(
        self,
        http: HttpPort,
        clock: Clock,
        source: str,
        user_agent: str = "research-mcp",
        ttl_s: int = 86400,
    ) -> None:
        self._http = http
        self._clock = clock
        self._source = source
        self._user_agent = user_agent
        self._ttl = timedelta(seconds=ttl_s)
        self._rules: dict[str, _Rules] = {}

    # @spec SRC-23
    async def allowed(self, url: str) -> bool:
        """True when ``robots.txt`` of the URL's host lets ``user_agent`` fetch it.

        Raises the ``HttpError`` of a ``robots.txt`` fetch that failed (see the module
        docstring); the URL is then not fetched either.
        """
        parts = urlsplit(url)
        host = parts.hostname
        if parts.scheme != "https" or not host:
            return False
        rules = self._rules.get(host)
        if rules is None or self._clock.now() >= rules.expires:
            rules = await self._refresh(host)
        if rules.parser is None:
            return False
        return rules.parser.can_fetch(self._user_agent, url)

    async def _refresh(self, host: str) -> _Rules:
        expires = self._clock.now() + self._ttl
        try:
            reply = await self._http.get_text(
                f"https://{host}/robots.txt", source=self._source, max_bytes=ROBOTS_MAX_BYTES
            )
        except HttpError as exc:
            if exc.code is ErrorCode.RATE_LIMITED:
                raise
            status = exc.status
            if status is not None and 400 <= status < 500:
                self._rules[host] = _Rules(_allow_all(), expires)
                return self._rules[host]
            self._rules[host] = _Rules(None, expires)
            raise
        parser = RobotFileParser()
        parser.parse(reply.text.splitlines())
        self._rules[host] = _Rules(parser, expires)
        return self._rules[host]
