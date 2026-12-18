"""``robots.txt`` handling for docs sites (LLD-sources-v3 5.11; SRC-23).

A fake ``HttpPort`` answers the ``robots.txt`` requests and a ``FakeClock`` drives the
TTL, so nothing reaches the network or a real clock.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.models import TextResponse
from research_mcp.sources.robots import ROBOTS_MAX_BYTES, RobotsCache
from research_mcp.testing.clock import FakeClock

NOW = datetime(2026, 10, 23, 12, tzinfo=UTC)
RULES = """\
User-agent: *
Disallow: /docs/private/

User-agent: research-mcp
Disallow: /docs/drafts/
Allow: /docs/
"""


class FakeHttp:
    """Answers each ``get_text`` from ``reply``: a body or an ``HttpError`` to raise."""

    def __init__(self, reply: Callable[[str], str | HttpError]) -> None:
        self.reply = reply
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def get_text(self, url: str, **kwargs: Any) -> TextResponse:
        self.calls.append((url, kwargs))
        answer = self.reply(url)
        if isinstance(answer, HttpError):
            raise answer
        return TextResponse(url=url, status=200, content_type="text/plain", text=answer)


def cache(http: FakeHttp, clock: FakeClock | None = None, ttl_s: int = 86400) -> RobotsCache:
    return RobotsCache(http, clock or FakeClock(NOW), "docs_site_test", ttl_s=ttl_s)  # type: ignore[arg-type]


async def test_rules_for_the_user_agent_are_honored() -> None:
    """@spec SRC-23: ``robots.txt`` rules for ``research-mcp`` decide each URL."""
    http = FakeHttp(lambda url: RULES)
    robots = cache(http)
    assert await robots.allowed("https://docs.example.org/docs/intro")
    assert not await robots.allowed("https://docs.example.org/docs/drafts/next")
    # Only the research-mcp group applies to us, not the * group.
    assert await robots.allowed("https://docs.example.org/docs/private/x")
    assert [url for url, _ in http.calls] == ["https://docs.example.org/robots.txt"]
    url, kwargs = http.calls[0]
    assert kwargs["source"] == "docs_site_test"
    assert kwargs["max_bytes"] == ROBOTS_MAX_BYTES


async def test_star_group_applies_without_a_named_group() -> None:
    """@spec SRC-23: Without a ``research-mcp`` group, the ``*`` group applies."""
    robots = cache(FakeHttp(lambda url: "User-agent: *\nDisallow: /\n"))
    assert not await robots.allowed("https://docs.example.org/docs/intro")


async def test_rules_are_fetched_once_per_host_until_the_ttl_passes() -> None:
    """@spec SRC-23: Rules are kept in memory per host for ``ttl_s`` by the injected clock."""
    clock = FakeClock(NOW)
    http = FakeHttp(lambda url: RULES)
    robots = cache(http, clock, ttl_s=3600)
    await robots.allowed("https://a.example.org/docs/1")
    await robots.allowed("https://a.example.org/docs/2")
    await robots.allowed("https://b.example.org/docs/1")
    assert len(http.calls) == 2
    clock.advance(3599)
    await robots.allowed("https://a.example.org/docs/3")
    assert len(http.calls) == 2
    clock.advance(1)
    await robots.allowed("https://a.example.org/docs/3")
    assert [url for url, _ in http.calls][-1] == "https://a.example.org/robots.txt"
    assert len(http.calls) == 3


@pytest.mark.parametrize(
    "error",
    [
        HttpError(ErrorCode.NOT_FOUND, status=404),
        HttpError(ErrorCode.AUTH_FAILED, status=403),
        HttpError(ErrorCode.UPSTREAM_ERROR, status=410),
    ],
)
async def test_missing_robots_txt_allows_everything(error: HttpError) -> None:
    """@spec SRC-23: A 404 or another 4xx for ``robots.txt`` means everything is allowed."""
    http = FakeHttp(lambda url: error)
    robots = cache(http)
    assert await robots.allowed("https://docs.example.org/anything")
    assert await robots.allowed("https://docs.example.org/else")
    assert len(http.calls) == 1


@pytest.mark.parametrize(
    "error",
    [
        HttpError(ErrorCode.UPSTREAM_ERROR, status=503),
        HttpError(ErrorCode.UPSTREAM_ERROR, status=301),
        HttpError(ErrorCode.UPSTREAM_TIMEOUT),
        HttpError(ErrorCode.TOO_LARGE),
        HttpError(ErrorCode.UPSTREAM_ERROR),
    ],
)
async def test_unreachable_robots_txt_disallows_until_the_next_refresh(error: HttpError) -> None:
    """@spec SRC-23: A 5xx, a timeout or a body over the cap disallows everything until the
    next refresh; the call that fetched raises the fetch's own error."""
    clock = FakeClock(NOW)
    answers: list[str | HttpError] = [error, RULES]
    http = FakeHttp(lambda url: answers.pop(0))
    robots = cache(http, clock, ttl_s=600)
    with pytest.raises(HttpError) as caught:
        await robots.allowed("https://docs.example.org/docs/intro")
    assert caught.value is error
    assert not await robots.allowed("https://docs.example.org/docs/intro")
    assert len(http.calls) == 1
    clock.advance(600)
    assert await robots.allowed("https://docs.example.org/docs/intro")
    assert len(http.calls) == 2


async def test_rate_limited_robots_txt_is_raised_and_not_cached() -> None:
    """A 429 for ``robots.txt`` is raised and the next call asks again."""
    answers: list[str | HttpError] = [
        HttpError(ErrorCode.RATE_LIMITED, status=429, retry_after_ms=2000),
        RULES,
    ]
    http = FakeHttp(lambda url: answers.pop(0))
    robots = cache(http)
    with pytest.raises(HttpError) as caught:
        await robots.allowed("https://docs.example.org/docs/intro")
    assert caught.value.code is ErrorCode.RATE_LIMITED
    assert await robots.allowed("https://docs.example.org/docs/intro")
    assert len(http.calls) == 2


async def test_non_https_url_is_never_allowed() -> None:
    http = FakeHttp(lambda url: "")
    robots = cache(http)
    assert not await robots.allowed("http://docs.example.org/docs/")
    assert not await robots.allowed("not a url")
    assert http.calls == []


async def test_garbage_robots_txt_has_no_rules() -> None:
    """A body that holds no directives (an HTML error page) restricts nothing."""
    robots = cache(FakeHttp(lambda url: "<html><body>Not robots</body></html>"))
    assert await robots.allowed("https://docs.example.org/docs/intro")
