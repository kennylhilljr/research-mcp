"""The docs-site allowlist: host and path matching on the parsed URL (LLD-sources-v3 5.11).

v1 matched its crawl filters as substrings of the URL, so ``docs.example.com.evil`` or
``evil.com/?next=docs.example.com`` passed. Here the host must equal an allowed host and
the path must start with an allowed prefix at a segment boundary, after the URL is parsed
and its path normalized once (SRC-FR-15; SRC-INV-3). Pure functions: no I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit, urlunsplit

# Characters left unescaped when a normalized path is written back into a URL: the
# unreserved set and the sub-delimiters, plus ":" and "@" (RFC 3986 3.3).
_PATH_SAFE = "/:@!$&'()*+,;=-._~"
_ENCODED_SEPARATOR = re.compile(r"%(?:2f|5c)", re.IGNORECASE)


def _bad_char(text: str) -> bool:
    """A space or a control character, which never belongs in a raw URL."""
    return any(ord(c) <= 0x20 or ord(c) == 0x7F for c in text)


def _control(text: str) -> bool:
    return any(ord(c) < 0x20 or ord(c) == 0x7F for c in text)


def normalize_host(host: str) -> str | None:
    """Lowercase, without a trailing dot, in ASCII (IDNA) form; None if it cannot be."""
    host = host.lower().removesuffix(".")
    if not host or _bad_char(host):
        return None
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    return ascii_host.lower()


def _remove_dot_segments(path: str) -> str:
    """RFC 3986 5.2.4: drop ``.`` segments and resolve ``..`` against the segment before."""
    out: list[str] = []
    segments = path.split("/")
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        if segment == ".":
            if last:
                out.append("")
            continue
        if segment == "..":
            if len(out) > 1:
                out.pop()
            if last:
                out.append("")
            continue
        out.append(segment)
    result = "/".join(out)
    return result if result.startswith("/") else "/" + result


def normalize_path(raw: str) -> str | None:
    """One percent-decode, then dot-segment removal; None for a path that hides structure.

    A path is refused when it carries an encoded slash or backslash, a literal backslash,
    a control character, or a ``%`` left after the one decode (double encoding), since a
    server that decodes again would see a different path than the one matched.
    """
    if _ENCODED_SEPARATOR.search(raw) or "\\" in raw or _bad_char(raw):
        return None
    try:
        decoded = unquote(raw or "/", errors="strict")
    except UnicodeDecodeError:
        return None
    if "%" in decoded or "\\" in decoded or _control(decoded):
        return None
    return _remove_dot_segments(decoded)


def _is_page(prefix: str) -> bool:
    """A prefix naming one file (``/docs/4.1/reference-guide.html``): no trailing slash and
    a dot in its last segment ``[assumption]``."""
    return not prefix.endswith("/") and "." in prefix.rsplit("/", 1)[-1]


def _under(path: str, prefix: str) -> bool:
    """``prefix`` matches ``path`` at a segment boundary: ``/docs/`` takes ``/docs`` and
    ``/docs/x``, never ``/docsx``. A page prefix takes only that page, so the Syncope seed
    pages admit no path below them."""
    if _is_page(prefix):
        return path == prefix
    base = prefix.rstrip("/")
    return base == "" or path == base or path.startswith(base + "/")


@dataclass(frozen=True)
class DocsSiteAllowlist:
    """The hosts and path prefixes one docs-site instance may fetch."""

    allowed_hosts: frozenset[str]
    path_prefixes: tuple[str, ...]

    def __post_init__(self) -> None:
        hosts = frozenset(normalize_host(h) for h in self.allowed_hosts)
        if not self.allowed_hosts or None in hosts:
            raise ValueError("allowed_hosts must be one or more valid host names")
        prefixes = tuple(self.path_prefixes)
        if not prefixes or any(not p.startswith("/") or normalize_path(p) != p for p in prefixes):
            raise ValueError("path_prefixes must be one or more normalized absolute paths")
        object.__setattr__(self, "allowed_hosts", hosts)
        object.__setattr__(self, "path_prefixes", prefixes)

    def canonical(self, url: str) -> str | None:
        """The URL to fetch for ``url``, or None when the allowlist refuses it.

        The result is rebuilt from the parsed parts (ASCII host, normalized path, the
        query; never userinfo, port or fragment), so what is fetched and checked against
        ``robots.txt`` is exactly what was matched.
        """
        if _bad_char(url):
            return None
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            return None
        if parts.scheme != "https" or "@" in parts.netloc or port not in (None, 443):
            return None
        host = normalize_host(parts.hostname or "")
        # Exact equality only: never endswith, never a substring (SRC-23).
        if host is None or host not in self.allowed_hosts:
            return None
        path = normalize_path(parts.path)
        if path is None or not any(_under(path, prefix) for prefix in self.path_prefixes):
            return None
        return urlunsplit(("https", host, quote(path, safe=_PATH_SAFE), parts.query, ""))

    # @spec SRC-23
    def allows(self, url: str) -> bool:
        """True only for an https URL on an allowed host whose normalized path is under a
        prefix; the query and the fragment never count."""
        return self.canonical(url) is not None
