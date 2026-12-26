"""The ``cite`` service: BibTeX, CSL-JSON, RIS and text for works (LLD-search-v4 5.9).

A work with a DOI is formatted by DOI content negotiation while ``cite.doi_negotiation``
is on (the default, LLD-search-v5 7.2): ``doi.org`` names the DOI's registration agency,
and the citation comes from Crossref's or DataCite's negotiation service, all through the
``doi_resolver`` helper spec and its rate limit (issue #78). ``doi.org`` itself only
redirects a negotiation, and the shared HTTP client follows no redirects, so the agency
is asked directly; a DOI of any other agency is formatted locally. Every other work, and
every failed negotiation, is formatted here from the stored CSL snapshot
(``works.csl_json``), or from ``to_csl`` of a work resolved by ``get_work`` when none is
stored. ``bibtex`` and ``ris`` are fixed serializers; ``text`` uses ``citeproc-py``
from the optional ``cite`` extra with styles bundled in ``csl_styles/`` (``harvard`` uses
the Harvard style that ships with ``citeproc-py``). An unknown format or style is rejected
before any lookup: there is no fallback style (SRCH-INV-3).
"""

from __future__ import annotations

import importlib.util
import json
import re
import threading
import unicodedata
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, get_args
from urllib.parse import quote

import anyio
import anyio.to_process
from pydantic import BaseModel, ConfigDict

from research_mcp.core.envelope import SourceStatus
from research_mcp.core.errors import ErrorCode, HttpError, ToolError
from research_mcp.core.ids import Identifier, IdentifierError, normalize_doi, parse_any
from research_mcp.core.models import JsonValue, Work
from research_mcp.platform.http import HttpPort
from research_mcp.platform.stores import WorkCiteRow
from research_mcp.services.works import WorkLookupError, to_csl
from research_mcp.sources import doi_resolver

CiteFormat = Literal["bibtex", "csl-json", "ris", "text"]
CiteStyle = Literal["apa", "ieee", "chicago-author-date", "mla", "harvard"]
FORMATS: tuple[str, ...] = get_args(CiteFormat)
STYLES: tuple[str, ...] = get_args(CiteStyle)
MAX_IDS = 100
INSTALL_HINT = "uv tool install 'research-mcp[cite]'"

# The Accept header of each format at the agency's negotiation service (LLD-search-v5 5.9).
_ACCEPT = {
    "bibtex": "application/x-bibtex",
    "csl-json": "application/vnd.citationstyles.csl+json",
    "ris": "application/x-research-info-systems",
}
# The CSL style repository id that the agencies' ``text/x-bibliography`` expects for each style
# [assumption: the LLD writes ``style=<style>``; MLA and Harvard have longer ids there].
_NEGOTIATED_STYLE = {
    "apa": "apa",
    "ieee": "ieee",
    "chicago-author-date": "chicago-author-date",
    "mla": "modern-language-association",
    "harvard": "harvard-cite-them-right",
}
# A citation is a few kilobytes; anything larger is not one.
_NEGOTIATION_MAX_BYTES = 256_000
# doi.org's registration agency reply for one DOI is under a hundred bytes.
_AGENCY_MAX_BYTES = 4_096
_STYLE_DIR = Path(__file__).parent / "csl_styles"
# The style bundled with citeproc-py, by name; the others are files in ``csl_styles/``.
_CITEPROC_BUILTIN = {"harvard": "harvard-cite-them-right"}


class CiteItem(BaseModel):
    model_config = ConfigDict(defer_build=True)

    id: str
    work_id: str | None
    text: str
    source: Literal["doi_negotiation", "csl_snapshot"]


class CiteResult(BaseModel):
    model_config = ConfigDict(defer_build=True)

    format: str
    style: str | None
    items: list[CiteItem]
    missing: list[str] = []


class WorkRows(Protocol):
    """The ``CacheStore`` lookups ``cite`` reads (LLD-search-v4 3; M1-31)."""

    async def work_get(self, work_id: str) -> WorkCiteRow | None: ...

    async def work_by_identifier(self, scheme: str, value: str) -> WorkCiteRow | None: ...


Resolve = Callable[[str], Awaitable[tuple[Work, list[SourceStatus]]]]
Members = Callable[[str], Awaitable[list[str]]]
TextFormatter = Callable[[Sequence[Mapping[str, JsonValue]], str], list[str | None]]


def citeproc_installed() -> bool:
    """True when the ``cite`` extra's ``citeproc`` package can be imported."""
    try:
        return importlib.util.find_spec("citeproc") is not None
    except (ImportError, ValueError):
        return False


@dataclass
class _Entry:
    id: str
    ident: Identifier | None  # None for a collection member, which is a work id
    work_id: str | None = None
    csl: dict[str, JsonValue] | None = None
    text: str | None = None
    negotiated: Literal["no", "ok", "failed"] = "no"
    unreachable: bool = False
    resolved: bool = False  # get_work was asked, whatever it answered

    @property
    def doi(self) -> str | None:
        if self.ident is not None and self.ident.scheme == "doi":
            return self.ident.value
        value = (self.csl or {}).get("DOI")
        if not isinstance(value, str):
            return None
        try:
            return normalize_doi(value)
        except IdentifierError:
            return None


class CiteService:
    """Formats works for ``cite`` (M1-23 wires it to the tool)."""

    def __init__(
        self,
        works: WorkRows,
        http: HttpPort,
        resolve: Resolve,
        *,
        collection_members: Members | None = None,
        collections_enabled: bool = True,
        doi_negotiation: bool = True,
        deadline_s: float = 8.0,
        text_formatter: TextFormatter | None = None,
        text_available: Callable[[], bool] = citeproc_installed,
    ) -> None:
        """``resolve`` is ``WorksService.get_work``; ``collection_members`` is
        ``CollectionsRepo.members`` and ``collections_enabled`` the
        ``cache.collections_enabled`` setting (LLD-cache-v2 5.9, 7); ``doi_negotiation`` is
        the ``cite.doi_negotiation`` setting, on by default (LLD-search-v5 7.2)."""
        self._works = works
        self._http = http
        self._resolve = resolve
        self._members = collection_members
        self._collections_enabled = collections_enabled
        self._negotiate_on = doi_negotiation
        self._deadline_s = deadline_s
        self._format_text = text_formatter or format_text
        self._text_available = text_available

    # @spec SRCH-32, CACHE-63
    async def cite(
        self,
        ids: Sequence[str] = (),
        collection: str | None = None,
        format: str = "bibtex",
        style: str = "apa",
    ) -> tuple[CiteResult, list[str]]:
        """Format ``ids`` plus the members of ``collection``; return the result and warnings.

        A member's item is identified by its work id, and a work also named in ``ids`` is
        cited once. ``MAX_IDS`` bounds ``ids`` only: every member is exported.

        Raises ``ToolError(invalid_argument)`` for an unknown format or style, no ids, or
        more than ``MAX_IDS``, and ``IdentifierError`` for an id that does not parse, all
        before any lookup; ``disabled`` for a collection while collections are off, and
        ``not_found`` for an unknown one. An id with no work goes to ``missing`` and does not
        fail the call.
        """
        self._validate(ids, collection, format, style)
        entries = [_Entry(raw, parse_any(raw)) for raw in _unique(ids)]
        for entry in entries:
            await self._stored(entry)
        if collection is not None:
            entries.extend(await self._collection(collection, {e.work_id for e in entries}))
        # A work known only by a non-DOI id may still have a DOI once resolved.
        await self._resolve_all(
            [e for e in entries if not e.resolved and e.csl is None and e.doi is None]
        )
        with_doi = [e for e in entries if e.doi is not None]
        if self._negotiate_on:
            await self._negotiate_all(with_doi, format, style)
        await self._resolve_all(
            [e for e in entries if e.text is None and e.csl is None and not e.resolved]
        )
        result = await self._finish(entries, format, style)
        return result, self._warnings(entries, with_doi)

    def _validate(
        self, ids: Sequence[str], collection: str | None, format: str, style: str
    ) -> None:
        """Reject bad arguments before any lookup (SRCH-21, SRCH-INV-3)."""
        if format not in FORMATS:
            raise ToolError(
                ErrorCode.INVALID_ARGUMENT,
                f"Unknown citation format; use one of {', '.join(FORMATS)}",
            )
        if style not in STYLES:
            raise ToolError(
                ErrorCode.INVALID_ARGUMENT,
                f"Unknown citation style; use one of {', '.join(STYLES)}",
            )
        if len(ids) > MAX_IDS:
            raise ToolError(ErrorCode.INVALID_ARGUMENT, f"At most {MAX_IDS} ids per call")
        if not ids and collection is None:
            raise ToolError(ErrorCode.INVALID_ARGUMENT, "Give ids, a collection or both")
        if collection is not None and not self._collections_enabled:
            raise ToolError(ErrorCode.DISABLED, "Collections are disabled")
        if format == "text" and not self._text_available():
            raise ToolError(
                ErrorCode.UNCONFIGURED, f"The text format needs the cite extra: {INSTALL_HINT}"
            )

    def _warnings(self, entries: Sequence[_Entry], with_doi: Sequence[_Entry]) -> list[str]:
        warnings: list[str] = []
        local = [e for e in with_doi if e.text is not None and e.negotiated != "ok"]
        if local and not self._negotiate_on:
            warnings.append(
                "DOI content negotiation is off (cite.doi_negotiation); "
                f"{len(local)} item(s) with a DOI were formatted from the CSL snapshot"
            )
        elif local:
            warnings.append(
                f"DOI content negotiation failed for {len(local)} item(s); "
                "they were formatted from the CSL snapshot"
            )
        unreachable = sum(1 for e in entries if e.unreachable)
        if unreachable:
            warnings.append(
                f"{unreachable} id(s) could not be looked up because no source could be "
                "reached; they are listed as missing"
            )
        unformatted = sum(1 for e in entries if e.text is None and e.csl is not None)
        if unformatted:
            warnings.append(
                f"{unformatted} item(s) could not be formatted in this style; "
                "they are listed as missing"
            )
        return warnings

    async def _collection(self, name: str, seen: set[str | None]) -> list[_Entry]:
        # The name is only ever a key for the collection service, never a path (SEC-25).
        if self._members is None:
            raise ToolError(ErrorCode.UNCONFIGURED, "Collections are not available in this version")
        members = [m for m in _unique(await self._members(name)) if m not in seen]
        entries = [_Entry(member, None, resolved=True) for member in members]
        for entry in entries:
            _fill(entry, await self._works.work_get(entry.id))
        return entries

    async def _stored(self, entry: _Entry) -> None:
        # Archived and discarded works are found too: the row outlives the files (SRCH-FR-23).
        if entry.ident is not None:
            row = await self._works.work_by_identifier(entry.ident.scheme, entry.ident.value)
            _fill(entry, row)

    async def _resolve_all(self, entries: Sequence[_Entry]) -> None:
        if not entries:
            return
        limiter = anyio.CapacityLimiter(4)

        async def one(entry: _Entry) -> None:
            entry.resolved = True
            async with limiter:
                try:
                    work, _ = await self._resolve(entry.id)
                except WorkLookupError as exc:
                    entry.unreachable = exc.code is not ErrorCode.NOT_FOUND
                    return
            entry.unreachable = False
            entry.csl = to_csl(work)

        async with anyio.create_task_group() as tg:
            for entry in entries:
                tg.start_soon(one, entry)

    async def _negotiate_all(self, entries: Sequence[_Entry], format: str, style: str) -> None:
        if not entries:
            return
        accept = _ACCEPT.get(format) or f"text/x-bibliography; style={_NEGOTIATED_STYLE[style]}"
        with anyio.move_on_after(self._deadline_s):
            async with anyio.create_task_group() as tg:
                for entry in entries:
                    if entry.doi is not None:
                        tg.start_soon(self._negotiate, entry, entry.doi, format, accept)
        for entry in entries:
            if entry.text is None:
                entry.negotiated = "failed"

    async def _negotiate(self, entry: _Entry, doi: str, format: str, accept: str) -> None:
        try:
            url = await self._agency_url(doi)
            if url is None:
                return
            response = await self._http.get_text(
                url,
                source=doi_resolver.SPEC.id,
                headers={"Accept": accept},
                max_bytes=_NEGOTIATION_MAX_BYTES,
            )
        except HttpError:
            return
        if _media_type(response.content_type) != _media_type(accept):
            return
        text = _negotiated_text(response.text, format)
        if text is not None:
            entry.text = text
            entry.negotiated = "ok"

    async def _agency_url(self, doi: str) -> str | None:
        """The negotiation URL of ``doi`` at its registration agency, or ``None`` when
        ``doi.org`` names no agency or one whose host is not allowed (issue #78)."""
        response = await self._http.get_text(
            f"https://{doi_resolver.HOST}/ra/{quote(doi, safe='/')}",
            source=doi_resolver.SPEC.id,
            headers={"Accept": "application/json"},
            max_bytes=_AGENCY_MAX_BYTES,
        )
        return agency_url(doi, response.text)

    async def _finish(self, entries: Sequence[_Entry], format: str, style: str) -> CiteResult:
        local = [e for e in entries if e.text is None and e.csl is not None]
        if local:
            texts = await self._local(local, format, style)
            for entry, text in zip(local, texts, strict=True):
                entry.text = text
        items = [
            CiteItem(
                id=e.id,
                work_id=e.work_id,
                text=e.text,
                source="doi_negotiation" if e.negotiated == "ok" else "csl_snapshot",
            )
            for e in entries
            if e.text is not None
        ]
        missing = [e.id for e in entries if e.text is None]
        return CiteResult(
            format=format, style=style if format == "text" else None, items=items, missing=missing
        )

    async def _local(self, entries: Sequence[_Entry], format: str, style: str) -> list[str | None]:
        csl = [e.csl or {} for e in entries]
        if format == "csl-json":
            return [json.dumps(item, ensure_ascii=False) for item in csl]
        if format == "bibtex":
            keys = _bibtex_keys(csl)
            return [to_bibtex(item, key) for item, key in zip(csl, keys, strict=True)]
        if format == "ris":
            return [to_ris(item) for item in csl]
        if self._format_text is not format_text:
            return self._format_text(csl, style)
        # The CSL processor is CPU work (seconds for a large batch), so it runs in a worker
        # subprocess that is killed when the call is cancelled. WorkerRunner, with its memory
        # and wall-clock limits, arrives in M2 (LLD-platform-v3 5.5); this moves to it then.
        return await anyio.to_process.run_sync(format_text, csl, style, cancellable=True)


def _fill(entry: _Entry, row: WorkCiteRow | None) -> None:
    """The stored work id and CSL snapshot of ``entry``, when there is a row."""
    if row is None:
        return
    entry.work_id = row.work_id
    csl = json.loads(row.csl_json)
    if isinstance(csl, dict):
        entry.csl = csl


def _unique(ids: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(ids))


def agency_url(doi: str, reply: str) -> str | None:
    """The negotiation URL for ``doi`` from ``doi.org``'s registration agency ``reply``
    (``[{"DOI": ..., "RA": "Crossref"}]``), or ``None`` for a reply that does not name
    Crossref or DataCite for this DOI, the only agencies allowed (issue #78)."""
    try:
        parsed = json.loads(reply)
    except ValueError:
        return None
    if not isinstance(parsed, list) or len(parsed) != 1 or not isinstance(parsed[0], dict):
        return None
    agency = parsed[0].get("RA")
    named = parsed[0].get("DOI")
    if not isinstance(agency, str) or not isinstance(named, str) or named.lower() != doi:
        return None
    if agency == "Crossref":
        return f"https://{doi_resolver.CROSSREF_HOST}/v1/works/{quote(doi, safe='')}/transform"
    if agency == "DataCite":
        return f"https://{doi_resolver.DATACITE_HOST}/dois/{quote(doi, safe='/')}"
    return None


def _media_type(value: str) -> str:
    """The bare media type of a ``Content-Type`` or ``Accept`` value, lowercased."""
    return value.split(";", 1)[0].strip().lower()


def _negotiated_text(text: str, format: str) -> str | None:
    """The body the agency returned, or ``None`` when it is not a citation in ``format``."""
    text = text.strip()
    if not text:
        return None
    if format != "csl-json":
        return text
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return json.dumps(parsed, ensure_ascii=False) if isinstance(parsed, dict) else None


# ---- fixed serializers -------------------------------------------------------------------

_BIBTEX_TYPES = {
    "article-journal": "article",
    "article-magazine": "article",
    "article-newspaper": "article",
    "book": "book",
    "chapter": "incollection",
    "paper-conference": "inproceedings",
    "report": "techreport",
    "thesis": "phdthesis",
}
_BIBTEX_CONTAINER = {
    "article": "journal",
    "incollection": "booktitle",
    "inproceedings": "booktitle",
}
_BIBTEX_PUBLISHER = {"techreport": "institution", "phdthesis": "school"}
_RIS_TYPES = {
    "article-journal": "JOUR",
    "article-magazine": "MGZN",
    "article-newspaper": "NEWS",
    "book": "BOOK",
    "chapter": "CHAP",
    "paper-conference": "CPAPER",
    "report": "RPRT",
    "thesis": "THES",
    "dataset": "DATA",
    "webpage": "ELEC",
    "software": "COMP",
}
_BIBTEX_SPECIAL = re.compile(r"[\\{}&%$#_~^]")
_BIBTEX_ESCAPES = {
    "\\": r"\textbackslash{}",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
}


def _clean(value: object) -> str:
    """One line of text: a value never carries a newline into the output."""
    return " ".join(str(value).split())


def _string(item: Mapping[str, JsonValue], key: str) -> str | None:
    value = item.get(key)
    if isinstance(value, str | int) and not isinstance(value, bool):
        text = _clean(value)
        return text or None
    return None


def _year(item: Mapping[str, JsonValue]) -> str | None:
    issued = item.get("issued")
    if not isinstance(issued, dict):
        return None
    parts = issued.get("date-parts")
    if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0]:
        year = parts[0][0]
        if isinstance(year, int | str) and not isinstance(year, bool) and str(year).strip():
            return str(year).strip()
    return None


def _names(item: Mapping[str, JsonValue], key: str = "author") -> list[tuple[str, str | None]]:
    """Each name as ``(family or literal, given)``; ``given`` is ``None`` for a literal and
    empty for a family name alone."""
    found: list[tuple[str, str | None]] = []
    value = item.get(key)
    for name in value if isinstance(value, list) else []:
        if not isinstance(name, dict):
            continue
        family = _string(name, "family")
        if family:
            found.append((family, _string(name, "given") or ""))
        elif literal := _string(name, "literal"):
            found.append((literal, None))
    return found


def _pages(item: Mapping[str, JsonValue]) -> tuple[str | None, str | None]:
    page = _string(item, "page")
    if page is None:
        return None, None
    pieces = re.split(r"\s*[-\u2013]+\s*", page, maxsplit=1)
    first = pieces[0] or None
    last = pieces[1] if len(pieces) > 1 and pieces[1] else None
    return first, last


def _bibtex_escape(value: str) -> str:
    return _BIBTEX_SPECIAL.sub(lambda m: _BIBTEX_ESCAPES.get(m[0], "\\" + m[0]), value)


def _ascii_word(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", folded.casefold())


def _bibtex_keys(items: Sequence[Mapping[str, JsonValue]]) -> list[str]:
    """``<first author family><year>``, made unique with ``a``, ``b``, ... in order."""
    keys: list[str] = []
    seen: dict[str, int] = {}
    emitted: set[str] = set()
    for item in items:
        names = _names(item) or _names(item, "editor")
        base = (_ascii_word(names[0][0]) if names else "") or "item"
        base += _year(item) or ""
        count = seen.get(base, 0)
        seen[base] = count + 1
        key = base if count == 0 else f"{base}{_suffix(count)}"
        while key in emitted:  # a generated key can equal another work's base
            count += 1
            seen[base] = count + 1
            key = f"{base}{_suffix(count)}"
        emitted.add(key)
        keys.append(key)
    return keys


def _suffix(count: int) -> str:
    letters = ""
    while count > 0:
        count, rest = divmod(count - 1, 26)
        letters = chr(ord("a") + rest) + letters
    return letters


def _bibtex_name(family: str, given: str | None) -> str:
    if given is None:
        return "{" + _bibtex_escape(family) + "}"
    return _bibtex_escape(f"{family}, {given}" if given else family)


def to_bibtex(item: Mapping[str, JsonValue], key: str) -> str:
    """One BibTeX entry for a CSL-JSON item (a fixed serializer, LLD-search-v4 5.9)."""
    csl_type = _string(item, "type") or ""
    entry_type = _BIBTEX_TYPES.get(csl_type, "misc")
    fields: list[tuple[str, str]] = []
    authors = _names(item)
    if authors:
        fields.append(("author", " and ".join(_bibtex_name(f, g) for f, g in authors)))
    editors = _names(item, "editor")
    if editors:
        fields.append(("editor", " and ".join(_bibtex_name(f, g) for f, g in editors)))
    if title := _string(item, "title"):
        fields.append(("title", _bibtex_escape(title)))
    if container := _string(item, "container-title"):
        name = _BIBTEX_CONTAINER.get(entry_type, "howpublished")
        fields.append((name, _bibtex_escape(container)))
    if year := _year(item):
        fields.append(("year", _bibtex_escape(year)))
    for csl_key, bib_key in (("volume", "volume"), ("issue", "number")):
        if value := _string(item, csl_key):
            fields.append((bib_key, _bibtex_escape(value)))
    first, last = _pages(item)
    if first:
        fields.append(("pages", _bibtex_escape(f"{first}--{last}" if last else first)))
    if publisher := _string(item, "publisher"):
        name = _BIBTEX_PUBLISHER.get(entry_type, "publisher")
        fields.append((name, _bibtex_escape(publisher)))
    for csl_key, bib_key in (("DOI", "doi"), ("ISBN", "isbn"), ("URL", "url")):
        if value := _string(item, csl_key):
            fields.append((bib_key, _bibtex_escape(value)))
    body = ",\n".join(f"  {name} = {{{value}}}" for name, value in fields)
    return f"@{entry_type}{{{key},\n{body}\n}}" if body else f"@{entry_type}{{{key}\n}}"


def to_ris(item: Mapping[str, JsonValue]) -> str:
    """One RIS record for a CSL-JSON item (a fixed serializer, LLD-search-v4 5.9)."""
    lines = [("TY", _RIS_TYPES.get(_string(item, "type") or "", "GEN"))]
    for family, given in _names(item):
        lines.append(("AU", f"{family}, {given}" if given else family))
    for family, given in _names(item, "editor"):
        lines.append(("ED", f"{family}, {given}" if given else family))
    for csl_key, tag in (("title", "TI"), ("container-title", "T2")):
        if value := _string(item, csl_key):
            lines.append((tag, value))
    if year := _year(item):
        lines.append(("PY", year))
    for csl_key, tag in (("volume", "VL"), ("issue", "IS")):
        if value := _string(item, csl_key):
            lines.append((tag, value))
    first, last = _pages(item)
    if first:
        lines.append(("SP", first))
    if last:
        lines.append(("EP", last))
    for csl_key, tag in (("publisher", "PB"), ("DOI", "DO"), ("ISBN", "SN"), ("URL", "UR")):
        if value := _string(item, csl_key):
            lines.append((tag, value))
    lines.append(("ER", ""))
    return "\n".join(f"{tag}  - {value}".rstrip() for tag, value in lines)


# ---- text: citeproc-py with the bundled styles ---------------------------------------------

_citeproc_lock = threading.Lock()
_styles: dict[str, Any] = {}
# CSL variables the text styles use; anything else (an abstract, say) is not passed on.
_TEXT_VARIABLES = frozenset(
    {
        "type",
        "title",
        "author",
        "editor",
        "issued",
        "container-title",
        "volume",
        "issue",
        "page",
        "publisher",
        "DOI",
        "URL",
        "ISBN",
    }
)


def _style(style: str) -> Any:
    # The optional ``cite`` extra, imported lazily; citeproc-py ships no type information.
    from citeproc import CitationStylesStyle  # type: ignore[import-untyped]

    loaded = _styles.get(style)
    if loaded is None:
        source = _CITEPROC_BUILTIN.get(style) or str(_STYLE_DIR / f"{style}.csl")
        loaded = CitationStylesStyle(source, validate=False)
        _styles[style] = loaded
    return loaded


def _bibliography(style: Any, items: Sequence[Mapping[str, JsonValue]]) -> list[str]:
    """One bibliography of ``items``, in their order, so the style's batch rules apply: the
    year suffixes of APA, Chicago and Harvard and the reference numbers of IEEE."""
    from citeproc import (
        Citation,
        CitationItem,
        CitationStylesBibliography,
        formatter,
    )
    from citeproc.source.json import CiteProcJSON  # type: ignore[import-untyped]

    data = []
    for index, item in enumerate(items):
        fields = {k: v for k, v in item.items() if k in _TEXT_VARIABLES}
        fields["id"] = f"k{index}"
        data.append(fields)
    bibliography = CitationStylesBibliography(style, CiteProcJSON(data), formatter.plain)
    for fields in data:
        bibliography.register(Citation([CitationItem(fields["id"])]))
    entries = bibliography.bibliography()
    by_key = {
        ref.key: _clean(entry) for ref, entry in zip(bibliography.items, entries, strict=True)
    }
    return [by_key.get(fields["id"], "") for fields in data]


def _render(items: Sequence[Mapping[str, JsonValue]], style: str) -> list[str | None]:
    with _citeproc_lock:
        csl_style = _style(style)
        try:
            texts = _bibliography(csl_style, items)
        except Exception:  # noqa: BLE001 (a malformed snapshot must not cost the others)
            good = [index for index, item in enumerate(items) if _formats(csl_style, item)]
            texts = [""] * len(items)
            batch = _bibliography(csl_style, [items[index] for index in good]) if good else []
            for index, text in zip(good, batch, strict=True):
                texts[index] = text
    return [text or None for text in texts]


def _formats(style: Any, item: Mapping[str, JsonValue]) -> bool:
    try:
        _bibliography(style, [item])
    except Exception:  # noqa: BLE001 (any processor failure marks the item unformattable)
        return False
    return True


def format_text(items: Sequence[Mapping[str, JsonValue]], style: str) -> list[str | None]:
    """Each item in ``style``, formatted as one bibliography in the order given, or ``None``
    for an item the processor could not format. Numbers and year suffixes run over the
    locally formatted items; text that an agency formatted has its own."""
    return _render(items, style)
