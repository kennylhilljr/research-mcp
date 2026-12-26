"""HTML extraction (LLD-cache-v2 5.3)."""

import json
from importlib.metadata import version
from pathlib import Path

import pytest

from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.platform.workers import encode_result, resolve_task
from research_mcp.services.chunking import HARD_CAP_CHARS, chunk
from research_mcp.services.extract import ExtractionResult, extract_html


def _extract(tmp_path: Path, html: str | bytes) -> ExtractionResult:
    path = tmp_path / "page.html"
    path.write_bytes(html.encode() if isinstance(html, str) else html)
    return extract_html(str(path))


def _text(tmp_path: Path, html: str | bytes) -> str:
    return _extract(tmp_path, html)["text_by_page"][0]


def test_headings_kept_and_36kb_single_line_page_is_bounded(tmp_path: Path) -> None:
    """@spec CACHE-16: h1 to h3 stay as sections and every chunk is within the hard cap."""
    titles = ["Title", "Methods", "Details", "Results"]
    levels = [1, 2, 3, 2]
    # One part has no whitespace at all, so only the hard cap can split it.
    bodies = ["word. " * 1000, "x" * 12000, "more text " * 900, "y " * 5000]
    html = "<html><body>" + "".join(
        f"<h{level}>{title}</h{level}><p>{body}</p>"
        for level, title, body in zip(levels, titles, bodies, strict=True)
    )
    html += "</body></html>"
    assert "\n" not in html
    assert len(html.encode()) >= 36 * 1024

    result = _extract(tmp_path, html)
    chunks = chunk(result["text_by_page"], result["sections"])

    text = result["text_by_page"][0]
    assert [section["title"] for section in result["sections"]] == titles
    for section in result["sections"]:
        assert section["page"] == 1
        assert text[section["char_start"] :].startswith(section["title"] + "\n\n")
    assert all(len(item["content"]) <= HARD_CAP_CHARS for item in chunks)
    assert list(dict.fromkeys(item["section"] for item in chunks)) == titles
    for title in titles:
        first = next(item for item in chunks if item["section"] == title)
        assert first["content"].startswith(title)
    assert sum(item["content"].count("x") for item in chunks) >= 12000


def test_chrome_and_code_are_dropped(tmp_path: Path) -> None:
    html = (
        "<html><head><title>Tab</title><style>.a{}</style></head><body>"
        "<header><h1>Site</h1></header><nav><ul><li>Home</li></ul></nav>"
        "<p>Kept<script>var hidden = 1;</script> text<!-- comment -->.</p>"
        "<style>p{}</style><footer>Legal</footer></body></html>"
    )

    result = _extract(tmp_path, html)

    assert result["text_by_page"] == ["Kept text."]
    assert result["sections"] == []


def test_paragraph_breaks_and_inline_text(tmp_path: Path) -> None:
    html = (
        "<div>Intro\n   <b>bo</b>ld <a href='#'>link</a><p>Second</p>tail</div>"
        "<ul><li>one</li><li>two</li></ul><p>a<br>b</p>"
        "<table><tr><td>c</td><td>d</td></tr></table><h4>Minor</h4>"
    )

    result = _extract(tmp_path, html)

    assert result["text_by_page"] == [
        "Intro bold link\n\nSecond\n\ntail\n\none\n\ntwo\n\na\nb\n\nc d\n\nMinor"
    ]
    assert result["sections"] == []


def test_heading_title_is_one_line_from_its_first_block(tmp_path: Path) -> None:
    # The last heading is never closed, so the parser puts the paragraph inside it.
    html = "<h2><div> Nested\n <em>title</em> </div></h2><h2></h2><h3>Open<p>Body</p>"

    result = _extract(tmp_path, html)

    assert result["text_by_page"] == ["Nested title\n\nOpen\n\nBody"]
    assert [section["title"] for section in result["sections"]] == ["Nested title", "Open"]


@pytest.mark.parametrize(
    "html",
    [
        "<meta charset='iso-8859-1'><p>café</p>".encode("cp1252"),
        "﻿<p>café</p>".encode("utf-16-le"),
        "﻿<p>café</p>".encode(),
        "<meta charset='utf-16'><p>café</p>".encode(),
        "<meta charset='no-such-codec'><p>café</p>".encode(),
        "<meta charset='base64'><p>café</p>".encode(),
    ],
)
def test_text_is_decoded_by_bom_or_declared_charset(tmp_path: Path, html: bytes) -> None:
    assert _text(tmp_path, html) == "café"


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        (b"", ""),
        (b"   \n ", ""),
        (b"<html><head></head></html>", ""),
        (b"<frameset><frame></frameset>", ""),
        (b"<div><p>open<div>never closed", "open\n\nnever closed"),
        (b"<p>bad \xff byte</p>", "bad � byte"),
        (b"<div>" * 5000 + b"deep", "deep"),
    ],
    ids=["empty", "blank", "no-body", "frameset", "unclosed", "bad-byte", "deep"],
)
def test_malformed_or_empty_html_gives_a_clean_result(
    tmp_path: Path, html: bytes, expected: str
) -> None:
    result = _extract(tmp_path, html)

    assert result["text_by_page"] == [expected]
    assert result["page_count"] == 1
    assert bool(chunk(result["text_by_page"], result["sections"])) is bool(expected)


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_preformatted_text_keeps_indentation_and_blank_lines(tmp_path: Path, newline: str) -> None:
    html = (
        "<p>Before\nit</p><pre>\n    if ready:\n\trun(a,  b)\n\n<b>finish</b>()\n</pre><p>After</p>"
    )

    text = _text(tmp_path, html.replace("\n", newline))

    assert text == "Before it\n\n    if ready:\n\trun(a,  b)\n\nfinish()\n\nAfter"


@pytest.mark.parametrize(
    "inner",
    ["a<br>  b", "<div>a</div><div>  b</div>", "<div>a</div>\n<div>  b</div>"],
    ids=["br", "adjacent-blocks", "blocks-on-lines"],
)
def test_markup_inside_preformatted_text_keeps_its_lines(tmp_path: Path, inner: str) -> None:
    assert _text(tmp_path, f"<pre>{inner}</pre>") == "a\n  b"


def test_headings_stay_sections_after_an_unclosed_pre(tmp_path: Path) -> None:
    result = _extract(tmp_path, "<pre>  code<h2>Next</h2>  more")

    assert result["text_by_page"] == ["  code\n\nNext\n\n  more"]
    assert result["sections"] == [{"title": "Next", "page": 1, "char_start": 8}]


@pytest.mark.parametrize(
    "head",
    [
        "<!-- <meta charset='windows-1252'> --><meta charset='utf-8'>",
        "<!-- <meta charset='windows-1252'> -->",
        "<script>var m = \"<meta charset='windows-1252'>\";</script>",
        "<meta name='description' content='about charset=windows-1252'>",
    ],
    ids=["comment-then-real", "comment-only", "script", "other-meta"],
)
def test_only_a_real_charset_declaration_is_used(tmp_path: Path, head: str) -> None:
    result = _extract(tmp_path, f"{head}<h1>café</h1>".encode())

    assert result["text_by_page"] == ["café"]
    assert result["sections"][0]["title"] == "café"


def test_http_equiv_charset_declaration_is_used(tmp_path: Path) -> None:
    html = "<meta http-equiv='Content-Type' content='text/html; charset=\"cp1252\"'><p>café</p>"

    assert _text(tmp_path, html.encode("cp1252")) == "café"


def test_unreadable_file_is_extract_failed(tmp_path: Path) -> None:
    with pytest.raises(ToolError) as raised:
        extract_html(str(tmp_path / "missing.html"))

    assert raised.value.code is ErrorCode.EXTRACT_FAILED


def test_result_is_json_friendly_for_the_worker(tmp_path: Path) -> None:
    result = _extract(tmp_path, "<h1>T</h1><p>Body</p>")

    assert resolve_task("extract_html") is extract_html
    assert json.loads(encode_result(result)) == {
        "text_by_page": ["T\n\nBody"],
        "sections": [{"title": "T", "page": 1, "char_start": 0}],
        "page_count": 1,
        "needs_ocr": False,
        "parser": "selectolax",
        "parser_version": version("selectolax"),
    }
