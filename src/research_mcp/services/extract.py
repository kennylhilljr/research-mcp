"""Text extraction from stored documents (LLD-cache-v2 5.3).

The functions take a file path and return JSON-friendly data, so they run as worker tasks.
HTML is here; ``extract_pdf`` returns the same ``ExtractionResult``.
"""

from __future__ import annotations

import codecs
import re
from collections.abc import Iterator
from importlib.metadata import version
from pathlib import Path
from typing import TypedDict

from selectolax.lexbor import LexborHTMLParser, LexborNode

from research_mcp.platform.workers import extract_failed

_DROPPED = frozenset({"nav", "header", "footer", "script", "style"})
_HEADINGS = frozenset({"h1", "h2", "h3"})
# A paragraph ends where one of these elements starts or ends.
_BLOCKS = _HEADINGS | frozenset(
    "address article aside blockquote body caption dd details dialog div dl dt fieldset "  # noqa: SIM905
    "figcaption figure form h4 h5 h6 hr li main menu nav header footer ol p pre section "
    "summary table tbody tfoot thead tr ul".split()
)
_CONTENT_CHARSET = re.compile(r"charset\s*=\s*[\"']?\s*([^\s\"';]+)", re.IGNORECASE)
_CHARSET_SCAN_BYTES = 4096
_BREAK = "\n\n"


class Section(TypedDict):
    """Where a heading begins, as ``chunking.chunk`` takes it."""

    title: str
    page: int
    char_start: int


class ExtractionResult(TypedDict):
    """What HTML and PDF extraction return. ``text_by_page`` holds page 1 first."""

    text_by_page: list[str]
    sections: list[Section]
    page_count: int
    needs_ocr: bool
    parser: str
    parser_version: str


class _Page:
    """Collects the paragraphs of one page and where its headings begin."""

    def __init__(self) -> None:
        self.paragraphs: list[str] = []
        self.sections: list[Section] = []
        self.pieces: list[str] = []
        self.length = 0
        # Set inside a heading until its first paragraph, which is the section title.
        self.heading = False
        # How many ``pre`` elements are open; their white space is kept as written.
        self.pre = 0

    def end_paragraph(self) -> None:
        text = "".join(self.pieces)
        self.pieces.clear()
        if self.pre:
            paragraph = _trim_blank_lines(text)
        else:
            lines = (" ".join(line.split()) for line in text.split("\n"))
            paragraph = "\n".join(line for line in lines if line)
        if not paragraph:
            return
        start = self.length + len(_BREAK) if self.paragraphs else 0
        if self.heading:
            title = " ".join(paragraph.split())
            self.sections.append({"title": title, "page": 1, "char_start": start})
            self.heading = False
        self.paragraphs.append(paragraph)
        self.length = start + len(paragraph)

    def add_text(self, text: str) -> None:
        # Outside ``pre``, line breaks in the source are only white space.
        self.pieces.append(text if self.pre else text.replace("\n", " "))

    def open(self, tag: str) -> None:
        # Inside ``pre`` a block only starts a new line. Headings still end the paragraph,
        # so that an unclosed ``pre`` does not hide the sections after it.
        if self.pre and tag in _BLOCKS - _HEADINGS - {"pre"}:
            if self.pieces and not self.pieces[-1].endswith("\n"):
                self.pieces.append("\n")
        elif tag in _BLOCKS:
            self.end_paragraph()
        if tag == "pre":
            self.pre += 1
        if tag in _HEADINGS:
            self.heading = True
        elif tag == "br":
            self.pieces.append("\n")
        elif tag in ("td", "th"):
            self.pieces.append(" ")

    def close(self, tag: str) -> None:
        if tag in _BLOCKS and (not self.pre or tag in _HEADINGS or tag == "pre"):
            self.end_paragraph()
        if tag == "pre":
            self.pre -= 1
        if tag in _HEADINGS:
            self.heading = False


def _trim_blank_lines(text: str) -> str:
    """Drop blank lines at both ends, keeping the indentation of the first line."""
    lines = text.split("\n")
    filled = [index for index, line in enumerate(lines) if line.strip()]
    return "\n".join(lines[filled[0] : filled[-1] + 1]).rstrip() if filled else ""


def _walk(root: LexborNode, page: _Page) -> None:
    """Visit ``root`` in document order, without recursion, so deep nesting is safe."""
    # An entry is a node still to open, or the tag of an element to close.
    stack: list[LexborNode | str] = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            page.close(node)
            continue
        if node.is_text_node:
            page.add_text(node.text_content or "")
            continue
        if node.is_comment_node:
            continue
        tag = node.tag or ""
        if tag in _DROPPED:
            if tag in _BLOCKS and not page.pre:
                page.end_paragraph()
            continue
        page.open(tag)
        stack.append(tag)
        children: list[LexborNode | str] = []
        child = node.child
        while child is not None:
            children.append(child)
            child = child.next
        stack.extend(reversed(children))


def _declared_charsets(data: bytes) -> Iterator[str]:
    """The charsets that ``meta`` elements near the start of the file declare.

    The HTML parser reads them, so one in a comment or a script does not count. Latin-1
    maps every byte to a character, and the tags themselves are ASCII.
    """
    head = data[:_CHARSET_SCAN_BYTES].decode("latin-1")
    for meta in LexborHTMLParser(head).css("meta"):
        attributes = meta.attributes
        content_type = (attributes.get("http-equiv") or "").lower() == "content-type"
        if charset := attributes.get("charset"):
            yield charset.strip()
        elif content_type and (found := _CONTENT_CHARSET.search(attributes.get("content") or "")):
            yield found[1]


def _decode(data: bytes) -> str:
    """Decode by the byte order mark, else the declared charset, else UTF-8."""
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", errors="replace")
    if not data.startswith(codecs.BOM_UTF8):
        for charset in _declared_charsets(data):
            try:
                name = codecs.lookup(charset).name
                # As browsers do: Latin-1 means Windows-1252, and a page whose meta tag
                # can be read as ASCII is not UTF-16 or UTF-32.
                if name in ("iso8859-1", "ascii"):
                    name = "cp1252"
                if name.startswith(("utf-16", "utf-32")):
                    break
                return data.decode(name, errors="replace")
            except (LookupError, ValueError):
                continue  # an unknown or non-text codec
    return data.decode("utf-8-sig", errors="replace")


# @spec CACHE-16
def extract_html(path: str) -> ExtractionResult:
    """The text of a stored HTML file as one page, with its h1 to h3 sections.

    ``nav``, ``header``, ``footer``, ``script`` and ``style`` are dropped. Paragraphs are
    separated by a blank line. A page with no text gives one empty page. Raises
    ``ToolError(EXTRACT_FAILED)`` when the file cannot be read or parsed.
    """
    try:
        body = LexborHTMLParser(_decode(Path(path).read_bytes())).body
        page = _Page()
        if body is not None:
            _walk(body, page)
            page.end_paragraph()
        return {
            "text_by_page": [_BREAK.join(page.paragraphs)],
            "sections": page.sections,
            "page_count": 1,
            "needs_ocr": False,
            "parser": "selectolax",
            "parser_version": version("selectolax"),
        }
    except Exception:  # noqa: BLE001 (any input must end as a clean failure)
        raise extract_failed() from None
