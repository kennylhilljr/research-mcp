"""The token and section aware chunker (LLD-cache-v2 5.3)."""

import json
import re

import pytest
from hypothesis import given
from hypothesis import strategies as st

from research_mcp.platform.workers import encode_result, resolve_task
from research_mcp.services.chunking import CHUNKER_VERSION, chunk
from research_mcp.settings import LimitSettings

TOKEN = re.compile(r"\w+|[^\w\s]")


def _sentence(number: int, words: int = 9) -> str:
    """``words`` words and a full stop, so ``words + 1`` tokens."""
    return " ".join(f"w{number}x{i}" for i in range(words)) + "."


def _paragraph(first: int, sentences: int) -> str:
    return " ".join(_sentence(first + i).capitalize() for i in range(sentences))


def _check_offsets(chunks: list[dict], pages: list[str]) -> None:
    source = "\n".join(pages)
    for position, item in enumerate(chunks):
        assert item["ord"] == position
        assert item["content"] == source[item["char_start"] : item["char_end"]]
        assert item["content"] == item["content"].strip()


def test_golden_target_overlap_boundaries_no_split_words_offsets_pages() -> None:
    """@spec CACHE-15: target, overlap, boundaries, whole words, offsets and pages."""
    assert CHUNKER_VERSION == "2.0"
    # Page 1 holds 6 paragraphs of 100 tokens, page 2 one paragraph of 600 tokens.
    first = "\n\n".join(_paragraph(n * 10, 10) for n in range(6))
    second = _paragraph(100, 60)
    pages = [first, second]
    sections = [
        {"title": "Introduction", "page": 1, "char_start": 0},
        {"title": "Methods", "page": 2, "char_start": 0},
    ]

    chunks = chunk(pages, sections, title="A Study")

    _check_offsets(chunks, pages)
    counts = [len(TOKEN.findall(item["content"])) for item in chunks]
    # Introduction: four whole paragraphs, then 50 tokens of overlap and the other two.
    # Methods: whole sentences up to the target, then 50 tokens of overlap and the rest.
    assert counts == [400, 250, 400, 250]
    assert chunks[0]["content"] == "\n\n".join(first.split("\n\n")[:4])
    assert chunks[1]["content"].startswith("W35x0")
    assert chunks[2]["content"].endswith("w139x8.")
    assert chunks[3]["content"].startswith("W135x0")
    for before, after in zip(chunks, chunks[1:], strict=False):
        if before["section"] == after["section"]:
            shared = "\n".join(pages)[after["char_start"] : before["char_end"]]
            assert len(TOKEN.findall(shared)) == 50
        else:
            assert after["char_start"] > before["char_end"]
    assert [item["section"] for item in chunks] == ["Introduction"] * 2 + ["Methods"] * 2
    assert [(item["page_start"], item["page_end"]) for item in chunks] == [
        (1, 1),
        (1, 1),
        (2, 2),
        (2, 2),
    ]
    assert {item["title"] for item in chunks} == {"A Study"}


def test_a_chunk_across_pages_records_both() -> None:
    """@spec CACHE-15: page range and offsets of a chunk that spans pages."""
    pages = ["First page text.", "", "Third page text."]

    [only] = chunk(pages)

    assert (only["page_start"], only["page_end"]) == (1, 3)
    assert (only["char_start"], only["char_end"]) == (0, len("\n".join(pages)))
    assert only["section"] is None
    assert only["title"] == ""
    _check_offsets([only], pages)


def test_a_section_starts_inside_a_page() -> None:
    """@spec CACHE-15: no chunk crosses a section start."""
    page = "Opening words.\n\nResults\nThe numbers rose."

    chunks = chunk([page], [{"title": "Results", "page": 1, "char_start": page.index("Results")}])

    assert [(item["section"], item["content"]) for item in chunks] == [
        (None, "Opening words."),
        ("Results", "Results\nThe numbers rose."),
    ]


def test_a_section_on_an_empty_page_starts_with_the_next_text() -> None:
    """@spec CACHE-15: offset 0 is valid on a page without text."""
    chunks = chunk(["First", "", "Third"], [{"title": "Results", "page": 2}])

    assert [(item["section"], item["content"]) for item in chunks] == [
        (None, "First"),
        ("Results", "Third"),
    ]


@pytest.mark.parametrize(
    "abbreviation", ["e.g.", "i.e.", "et al.", "Fig.", "Dr.", "J.", "(cf.", "U.S."]
)
def test_an_abbreviation_does_not_end_a_sentence(abbreviation: str) -> None:
    """@spec CACHE-15: the sentence split has an abbreviation guard."""
    first = _sentence(1, words=30)
    text = f"{first} Seven {abbreviation} Eight {_sentence(2)}"

    chunks = chunk([text], target_tokens=40, overlap_tokens=0)

    assert chunks[0]["content"] == first


def test_without_a_near_boundary_the_window_is_cut_between_words() -> None:
    """@spec CACHE-15: an early boundary does not make a far too small chunk."""
    text = "Short one.\n\n" + " ".join(["word"] * 30)

    chunks = chunk([text], target_tokens=20, overlap_tokens=0)

    assert [len(TOKEN.findall(item["content"])) for item in chunks] == [20, 13]


def test_text_without_whitespace_is_cut_at_the_cap() -> None:
    """@spec CACHE-15: an unbroken run is cut at the hard cap on a character boundary."""
    text = "intro " + "x" * 25

    chunks = chunk([text], hard_cap_chars=10)

    assert [item["content"] for item in chunks] == ["intro", "x" * 10, "x" * 10, "x" * 5]
    _check_offsets(chunks, [text])


def test_default_cap_is_the_setting_default() -> None:
    """@spec CACHE-15: the default cap is limits.chunk_hard_cap_chars."""
    cap = LimitSettings().chunk_hard_cap_chars

    assert [len(item["content"]) for item in chunk(["x" * (cap + 1)])] == [cap, 1]


@pytest.mark.parametrize("pages", [[], [""], [" \n\n "]])
def test_no_text_gives_no_chunks(pages: list[str]) -> None:
    """@spec CACHE-15: blank input has no chunks."""
    assert chunk(pages) == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"target_tokens": 0},
        {"overlap_tokens": -1},
        {"target_tokens": 5, "overlap_tokens": 5},
        {"hard_cap_chars": 0},
        {"sections": [{"title": "Lost", "page": 2}]},
        {"sections": [{"title": "Lost", "page": 0}]},
        {"sections": [{"title": "Lost", "page": 1, "char_start": -1}]},
        {"sections": [{"title": "Lost", "page": 1, "char_start": 4}]},
        {"sections": [{"title": "Lost", "page": 1, "char_start": 99}]},
    ],
)
def test_invalid_arguments_are_refused(arguments: dict) -> None:
    """@spec CACHE-15: limits, section pages and section offsets are checked."""
    with pytest.raises(ValueError):
        chunk(["text"], **arguments)


def test_runs_as_the_chunk_worker_task() -> None:
    """@spec CACHE-15: JSON input and output through the worker's task table."""
    payload = json.loads(json.dumps({"text_by_page": ["Some text."], "title": "T"}))

    result = resolve_task("chunk")(**payload)

    assert json.loads(encode_result(result)) == chunk(["Some text."], title="T")


_words = st.text(alphabet="ab.!?,()é中", min_size=1, max_size=30)
_gaps = st.sampled_from([" ", "  ", "\n", "\n\n", "\t", "\u00a0"])
_pages = st.lists(
    st.one_of(
        st.lists(st.tuples(_words, _gaps), max_size=60).map(
            lambda parts: "".join(word + gap for word, gap in parts)
        ),
        st.text(max_size=200),
    ),
    max_size=4,
)


@given(
    pages=_pages,
    cap=st.integers(min_value=1, max_value=80),
    target=st.integers(min_value=1, max_value=40),
    data=st.data(),
)
def test_property_no_chunk_over_cap_no_split_word(
    pages: list[str], cap: int, target: int, data: st.DataObject
) -> None:
    """@spec CACHE-15: the cap holds, words stay whole and no text is lost."""
    overlap = data.draw(st.integers(min_value=0, max_value=target - 1))

    chunks = chunk(pages, target_tokens=target, overlap_tokens=overlap, hard_cap_chars=cap)

    _check_offsets(chunks, pages)
    source = "\n".join(pages)
    words = [match.span() for match in re.finditer(r"\S+", source)]
    covered: set[int] = set()
    for item in chunks:
        start, end = item["char_start"], item["char_end"]
        assert 0 < len(item["content"]) <= cap
        for word_start, word_end in words:
            if word_end - word_start <= cap:
                assert not word_start < start < word_end
                assert not word_start < end < word_end
        covered.update(range(start, end))
    assert all(set(range(*word)) <= covered for word in words)
    for before, after in zip(chunks, chunks[1:], strict=False):
        assert before["char_start"] < after["char_start"]
        assert before["char_end"] < after["char_end"]
