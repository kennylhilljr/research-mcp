"""Text extraction from stored documents (LLD-cache-v2 5.3).

The functions take a file path and return JSON-friendly data, so they run as worker tasks.
``extract_pdf`` needs the optional ``pdf`` extra and imports PyMuPDF only when it runs.
The daemon calls it through ``run_extract_pdf``, which logs why a file was refused.
"""

from __future__ import annotations

import codecs
import logging
import re
from collections.abc import Iterator
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypedDict

from selectolax.lexbor import LexborHTMLParser, LexborNode

from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.platform.workers import WorkerRunner, extract_failed

if TYPE_CHECKING:
    import pymupdf

_log = logging.getLogger(__name__)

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
# The default of ``limits.pdf_pages``; the caller passes the configured value.
PDF_PAGES = 500
# A heading may carry a number: "2", "2.1.", "IV." or "A.".
_NUMBERING = r"(?:(?:\d+(?:\.\d+)*\.?|[IVXLC]+\.|[A-Z]\.)[ \t]+)?"
_REFERENCES = r"(?:references(?:[ \t]+and[ \t]+notes)?|bibliography|works cited|literature cited)"
_REFERENCES_TITLE = re.compile(_NUMBERING + _REFERENCES, re.IGNORECASE)
# A whole line of page text, so that "references" in running text is not a heading.
_REFERENCES_LINE = re.compile(
    rf"^[ \t]*{_NUMBERING}{_REFERENCES}[ \t]*$", re.IGNORECASE | re.MULTILINE
)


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


class Refusal(TypedDict):
    """What ``extract_pdf`` returns instead of text for a file over the page cap.

    It is a result because the log of the worker process is discarded.
    """

    refused: Literal["page_cap"]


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


def _heading_start(text: str, title: str, after: int) -> int:
    """Where the heading line of ``title`` starts, searching from ``after``.

    A line that is the whole title wins over one that only begins with it. A title that
    the page does not print stays at ``after``, so sections keep their order.
    """
    words = r"\s+".join(re.escape(word) for word in title.split())
    for ending in (r"[ \t]*$", r"(?!\w)"):
        pattern = rf"^[ \t]*{_NUMBERING}{words}{ending}"
        if found := re.compile(pattern, re.IGNORECASE | re.MULTILINE).search(text, after):
            return found.start()
    return after


def _pdf_sections(toc: list[list[object]], pages: list[str]) -> list[Section]:
    """The outline as sections, with the references section titled ``References``."""
    sections: list[Section] = []
    previous: dict[int, int] = {}
    for _, raw, number in toc:
        title = " ".join(str(raw).split())
        # An entry without a target in the document has page -1.
        if not title or not isinstance(number, int) or not 1 <= number <= len(pages):
            continue
        start = _heading_start(pages[number - 1], title, previous.get(number, 0))
        previous[number] = start
        if _REFERENCES_TITLE.fullmatch(title):
            title = "References"
        sections.append({"title": title, "page": number, "char_start": start})
    if not any(section["title"] == "References" for section in sections):
        # No outline entry names them: take the last such heading in the text.
        for number in range(len(pages), 0, -1):
            if found := list(_REFERENCES_LINE.finditer(pages[number - 1])):
                start = found[-1].start()
                sections.append({"title": "References", "page": number, "char_start": start})
                break
    return sorted(sections, key=lambda section: (section["page"], section["char_start"]))


def _read_pdf(doc: pymupdf.Document, max_pages: int) -> tuple[list[str], list[Section]] | None:
    """The text by page and the sections, or None for a file over the page cap."""
    # A file with only an owner password opens without one (``needs_pass`` is false), and
    # its metadata still names the encryption.
    encrypted = doc.needs_pass or (doc.metadata or {}).get("encryption")
    if not doc.is_pdf or encrypted or doc.page_count == 0:
        raise extract_failed()
    if doc.page_count > max_pages:
        return None
    pages = [
        page.get_text("text", sort=True).rstrip()
        for page in map(doc.load_page, range(doc.page_count))
    ]
    toc = doc.get_toc()
    # MuPDF repairs damaged files as it reads them, so this is checked after reading.
    if doc.is_repaired:
        raise extract_failed()
    return pages, _pdf_sections(toc, pages)


# @spec CACHE-17
# @spec CACHE-18
def extract_pdf(path: str, max_pages: int = PDF_PAGES) -> ExtractionResult | Refusal:
    """The text of a stored PDF file by page, with the sections of its outline.

    ``needs_ocr`` is set when no page has text. A file of more than ``max_pages`` pages gives
    a ``Refusal`` before any page is read. Raises ``ToolError(EXTRACT_FAILED)`` for an
    encrypted, malformed or unreadable file.
    """
    import pymupdf

    try:
        with pymupdf.open(path, filetype="pdf") as doc:  # type: ignore[no-untyped-call]
            content = _read_pdf(doc, max_pages)
        if content is None:
            return {"refused": "page_cap"}
        pages, sections = content
        return {
            "text_by_page": pages,
            "sections": sections,
            "page_count": len(pages),
            "needs_ocr": not any(pages),
            "parser": "pymupdf",
            "parser_version": version("pymupdf"),
        }
    except ToolError:
        raise
    except Exception:  # noqa: BLE001 (any input must end as a clean failure)
        raise extract_failed() from None


async def run_extract_pdf(
    runner: WorkerRunner, path: str, max_pages: int = PDF_PAGES
) -> ExtractionResult:
    """Run ``extract_pdf`` in a worker, for the daemon.

    Raises ``ToolError(EXTRACT_FAILED)`` when the task fails or the file is over the page
    cap. The cap is logged here, in the form ``WorkerRunner`` uses for its own reasons.
    """
    result: ExtractionResult | Refusal = await runner.run(
        "extract_pdf", {"path": path, "max_pages": max_pages}
    )
    if "refused" in result:
        _log.warning(
            "worker.failed",
            extra={
                "operation": "extract_pdf",
                "error_code": ErrorCode.EXTRACT_FAILED.value,
                "reason": "page_cap",
            },
        )
        raise extract_failed()
    return result
