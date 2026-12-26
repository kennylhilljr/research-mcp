"""PDF extraction (LLD-cache-v2 5.3). The PDFs are generated here with PyMuPDF."""

import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from unittest.mock import Mock

import pymupdf
import pytest

from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.platform.stores import CACHE_MIGRATIONS, Database, Migrator
from research_mcp.platform.workers import WorkerRunner
from research_mcp.services.cache import (
    ChunksRepo,
    DocumentRow,
    DocumentsRepo,
    ExtractionRow,
    FileRow,
)
from research_mcp.services.chunking import CHUNKER_VERSION, chunk
from research_mcp.services.extract import ExtractionResult, run_extract_pdf
from research_mcp.services.extract import extract_pdf as extract_pdf_task
from research_mcp.testing.workers import FakeWorkerRunner


def _pdf(
    tmp_path: Path,
    pages: Sequence[str],
    toc: list[list[object]] | None = None,
    **save: object,
) -> str:
    path = tmp_path / "doc.pdf"
    with pymupdf.open() as doc:
        for text in pages:
            page = doc.new_page()
            if text:
                page.insert_text((72, 72), text)
        if toc:
            doc.set_toc(toc)
        doc.save(path, **save)
    return str(path)


def extract_pdf(path: str, **options: int) -> ExtractionResult:
    """Run the task in this process on a file that is within the page cap."""
    result = extract_pdf_task(path, **options)
    assert "refused" not in result
    return result


def _titles(result: ExtractionResult) -> list[tuple[str, int]]:
    return [(section["title"], section["page"]) for section in result["sections"]]


def _refused(path: str) -> None:
    with pytest.raises(ToolError) as raised:
        extract_pdf_task(path)
    assert raised.value.code is ErrorCode.EXTRACT_FAILED


def test_image_only_pdf_flags_needs_ocr(tmp_path: Path) -> None:
    """@spec CACHE-17: a PDF with no extractable text on any page is flagged needs_ocr."""
    path = tmp_path / "scan.pdf"
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 20, 20))
    pixmap.clear_with(128)
    with pymupdf.open() as doc:
        for _ in range(2):
            doc.new_page().insert_image(pymupdf.Rect(72, 72, 300, 300), pixmap=pixmap)
        doc.save(path)

    result = extract_pdf(str(path))

    assert result["needs_ocr"] is True
    assert result["text_by_page"] == ["", ""]
    assert result["page_count"] == 2
    assert chunk(result["text_by_page"], result["sections"]) == []


def test_one_page_of_text_does_not_need_ocr(tmp_path: Path) -> None:
    result = extract_pdf(_pdf(tmp_path, ["", "Some words"]))

    assert result["needs_ocr"] is False
    assert result["text_by_page"] == ["", "Some words"]


def test_text_is_sorted_into_reading_order(tmp_path: Path) -> None:
    path = tmp_path / "order.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((72, 400), "Lower line")
        page.insert_text((72, 100), "Upper line")
        doc.save(path)

    text = extract_pdf(str(path))["text_by_page"][0]

    assert text.index("Upper line") < text.index("Lower line")


@pytest.mark.asyncio
async def test_extraction_records_parser_and_versions(tmp_path: Path) -> None:
    """@spec CACHE-18: the extractions row holds parser, parser and chunker version."""
    result = extract_pdf(_pdf(tmp_path, ["Words to record"]))
    assert result["parser"] == "pymupdf"
    assert result["parser_version"] == version("pymupdf")

    now = datetime(2026, 1, 1, tzinfo=UTC)
    db = Database(tmp_path / "cache.db")
    await db.open(Migrator(CACHE_MIGRATIONS))
    async with db.write() as conn:
        await conn.execute(
            "INSERT INTO works (work_id, work_type, title, title_key, csl_json, created_at,"
            " updated_at) VALUES ('w1', 'article', 'T', 't', '{}', ?, ?)",
            (now.isoformat(), now.isoformat()),
        )
        await DocumentsRepo(db).insert(
            conn,
            DocumentRow(
                doc_id="d1",
                work_id="w1",
                kind="pdf",
                source="arxiv",
                fetch_recipe_json="{}",
                state="cached",
                state_changed_at=now,
                cached_at=now,
                expires_at=now,
                extract_status="pending",
            ),
            FileRow(
                file_id="f1",
                doc_id="d1",
                path="doc.pdf",
                sha256="0" * 64,
                size_bytes=1,
                media_type="application/pdf",
                source="arxiv",
                requested_url="https://arxiv.org/pdf/1",
                final_url="https://arxiv.org/pdf/1",
                http_status=200,
                fetched_at=now,
            ),
        )
        await ChunksRepo(db).replace(
            conn,
            "d1",
            ExtractionRow(
                extraction_id="e1",
                file_id="f1",
                parser=result["parser"],
                parser_version=result["parser_version"],
                chunker_version=CHUNKER_VERSION,
                needs_ocr=result["needs_ocr"],
                extracted_at=now,
            ),
            chunk(result["text_by_page"], result["sections"]),
        )
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT parser, parser_version, chunker_version, needs_ocr FROM extractions"
        )
        rows = [tuple(row) for row in await cursor.fetchall()]

    await db.close()

    assert rows == [("pymupdf", version("pymupdf"), CHUNKER_VERSION, 0)]


def test_outline_gives_sections_and_references_are_tagged(tmp_path: Path) -> None:
    pages = [
        "A Study\n1 Introduction\nSee the Methods below.\n2 Methods\nWe measured.",
        "3 Results\nNumbers.\nBibliography\n[1] A paper.",
    ]
    toc = [
        [1, "Introduction", 1],
        [2, "Methods", 1],
        [1, "Results", 2],
        [1, "Bibliography", 2],
    ]

    result = extract_pdf(_pdf(tmp_path, pages, toc))

    assert _titles(result) == [
        ("Introduction", 1),
        ("Methods", 1),
        ("Results", 2),
        ("References", 2),
    ]
    starts = [
        result["text_by_page"][section["page"] - 1][section["char_start"] :].split("\n")[0]
        for section in result["sections"]
    ]
    assert starts == ["1 Introduction", "2 Methods", "3 Results", "Bibliography"]
    chunks = chunk(result["text_by_page"], result["sections"])
    assert chunks[-1]["section"] == "References"
    assert chunks[-1]["content"].startswith("Bibliography")


def test_outline_title_missing_from_the_page_keeps_the_order(tmp_path: Path) -> None:
    pages = ["Preface\nOpening\nwords here."]
    toc = [[1, "Opening", 1], [2, "Not printed", 1]]

    result = extract_pdf(_pdf(tmp_path, pages, toc))

    first, second = result["sections"]
    assert first["char_start"] == second["char_start"] == len("Preface\n")


@pytest.mark.parametrize(
    "sentence",
    ["References to earlier studies are common.", "Referencesand other joined words."],
    ids=["sentence", "longer-word"],
)
def test_heading_line_wins_over_a_line_that_starts_with_the_title(
    tmp_path: Path, sentence: str
) -> None:
    text = f"Discussion\n{sentence}\nMore discussion.\n7. References\n[1] A paper."
    toc = [[1, "Discussion", 1], [1, "References", 1]]

    result = extract_pdf(_pdf(tmp_path, [text], toc))

    assert result["sections"][1] == {
        "title": "References",
        "page": 1,
        "char_start": result["text_by_page"][0].index("7. References"),
    }


def test_heading_that_shares_its_line_is_still_found(tmp_path: Path) -> None:
    pages = ["Preface\nAbstract. We measured things."]

    result = extract_pdf(_pdf(tmp_path, pages, [[1, "Abstract", 1]]))

    assert result["sections"][0]["char_start"] == len("Preface\n")


@pytest.mark.parametrize(
    "heading", ["References", "REFERENCES", "7. References", "VI. Bibliography", "Works Cited"]
)
def test_references_heading_is_tagged_without_an_outline(tmp_path: Path, heading: str) -> None:
    pages = ["Body that cites\nreferences in passing.", f"More body.\n{heading}\n[1] A paper."]

    result = extract_pdf(_pdf(tmp_path, pages))

    assert _titles(result) == [("References", 2)]
    start = result["sections"][0]["char_start"]
    assert result["text_by_page"][1][start:].startswith(heading)


def test_page_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _pdf(tmp_path, ["a", "b", "c"])
    assert extract_pdf(path, max_pages=3)["page_count"] == 3
    # Calls are recorded, not raised: extract_pdf turns any error into extract_failed.
    load_page, get_text = Mock(), Mock()
    monkeypatch.setattr(pymupdf.Document, "load_page", load_page)
    monkeypatch.setattr(pymupdf.Page, "get_text", get_text)

    assert extract_pdf_task(path, max_pages=2) == {"refused": "page_cap"}

    load_page.assert_not_called()
    get_text.assert_not_called()


@pytest.mark.asyncio
async def test_page_cap_reason_reaches_the_log_from_the_worker(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = _pdf(tmp_path, ["a", "b"])
    runner = WorkerRunner()

    with caplog.at_level(logging.WARNING):
        result = await run_extract_pdf(runner, path, max_pages=2)
        assert result == extract_pdf(path)
        assert caplog.records == []
        with pytest.raises(ToolError) as raised:
            await run_extract_pdf(runner, path, max_pages=1)

    assert raised.value.code is ErrorCode.EXTRACT_FAILED
    [record] = caplog.records
    assert record.getMessage() == "worker.failed"
    assert vars(record)["operation"] == "extract_pdf"
    assert vars(record)["error_code"] == "extract_failed"
    assert vars(record)["reason"] == "page_cap"


@pytest.mark.asyncio
async def test_worker_failure_is_not_logged_as_page_cap(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    runner = FakeWorkerRunner(failure="crash")

    with caplog.at_level(logging.WARNING), pytest.raises(ToolError) as raised:
        await run_extract_pdf(runner, str(tmp_path / "doc.pdf"), max_pages=7)

    assert raised.value.code is ErrorCode.EXTRACT_FAILED
    assert caplog.records == []
    assert runner.calls == [("extract_pdf", {"path": str(tmp_path / "doc.pdf"), "max_pages": 7})]


@pytest.mark.parametrize("user_pw", ["user", ""], ids=["user-password", "owner-password-only"])
def test_encrypted_pdf_is_extract_failed(tmp_path: Path, user_pw: str) -> None:
    path = _pdf(
        tmp_path,
        ["secret"],
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        user_pw=user_pw,
        owner_pw="owner",
    )

    _refused(path)


@pytest.mark.parametrize("pages", [["Readable words"], [""]], ids=["text", "no-text"])
def test_repaired_pdf_is_extract_failed(tmp_path: Path, pages: list[str]) -> None:
    path = Path(_pdf(tmp_path, pages))
    data = path.read_bytes()
    # Point the cross-reference offset nowhere, so that MuPDF has to rebuild the table.
    start = data.rindex(b"startxref")
    path.write_bytes(data[:start] + b"startxref\n1\n%%EOF\n")
    with pymupdf.open(path) as doc:
        assert doc.is_repaired
        assert doc[0].get_text().strip() == pages[0]

    _refused(str(path))


@pytest.mark.parametrize(
    "data",
    [b"", b"not a pdf", b"%PDF-1.7\n garbage", b"<html><body>page</body></html>"],
    ids=["empty", "text", "header-only", "html"],
)
def test_malformed_file_is_extract_failed(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "bad.pdf"
    path.write_bytes(data)

    _refused(str(path))


def test_missing_file_is_extract_failed(tmp_path: Path) -> None:
    _refused(str(tmp_path / "missing.pdf"))
