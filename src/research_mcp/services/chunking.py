"""Token and section aware chunking (LLD-cache-v2 5.3).

Pure functions with JSON input and output, so ``chunk`` runs as the ``chunk`` worker task.
The source of a document is its pages joined with ``PAGE_SEPARATOR``; ``char_start`` and
``char_end`` of a chunk index that string.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from itertools import accumulate
from typing import Any, NamedTuple

CHUNKER_VERSION = "2.0"
PAGE_SEPARATOR = "\n"
# The default of ``limits.chunk_hard_cap_chars``; the caller passes the configured value.
HARD_CAP_CHARS = 4000

_TOKEN = re.compile(r"\w+|[^\w\s]")
_WORD = re.compile(r"\S+")
_BLANK_LINE = re.compile(r"\n[^\S\n]*\n")
_SENTENCE_END = re.compile(r"[.!?][\"')\]\u2019\u201d]*$")
# Initials and dotted forms such as "J.", "e.g." and "U.S.".
_DOTTED = re.compile(r"(?:[^\W\d_]\.)+")
_ABBREVIATIONS = frozenset(
    "al. approx. cf. ch. co. dept. dr. eq. eqs. etc. fig. figs. inc. jr. ltd. mr. mrs. ms. "  # noqa: SIM905
    "no. nos. pp. prof. ref. refs. resp. sec. sr. st. tab. vol. vs.".split()
)

# How good a place to cut is, after an atom.
_IN_SENTENCE, _SENTENCE, _PARAGRAPH = 0, 1, 2


class _Atom(NamedTuple):
    """A word, or a piece of a word longer than the hard cap."""

    start: int
    end: int
    tokens: int
    starts_word: bool


def _atoms(source: str, cap: int) -> list[_Atom]:
    atoms: list[_Atom] = []
    for word in _WORD.finditer(source):
        for start in range(word.start(), word.end(), cap):
            end = min(start + cap, word.end())
            tokens = len(_TOKEN.findall(source, start, end))
            atoms.append(_Atom(start, end, tokens, start == word.start()))
    return atoms


def _break_after(source: str, atom: _Atom, following: _Atom) -> int:
    if _BLANK_LINE.search(source, atom.end, following.start):
        return _PARAGRAPH
    word = source[atom.start : atom.end]
    if not following.starts_word or not _SENTENCE_END.search(word):
        return _IN_SENTENCE
    bare = word.lstrip("([\"'\u2018\u201c")
    if _DOTTED.fullmatch(bare) or bare.lower() in _ABBREVIATIONS:
        return _IN_SENTENCE
    return _IN_SENTENCE if source[following.start].islower() else _SENTENCE


def _spans(
    source: str, atoms: Sequence[_Atom], target: int, overlap: int, cap: int
) -> list[tuple[int, int]]:
    """Character spans of the chunks of one section."""
    # total[j] - total[i] is the token count of atoms[i:j].
    total = list(accumulate((atom.tokens for atom in atoms), initial=0))

    def fits(first: int, last: int) -> bool:
        return (
            total[last + 1] - total[first] <= target and atoms[last].end - atoms[first].start <= cap
        )

    spans: list[tuple[int, int]] = []
    first = 0
    new = 0  # the first atom that no chunk holds yet
    while new < len(atoms):
        last = new
        while last + 1 < len(atoms) and fits(first, last + 1):
            last += 1
        if last + 1 < len(atoms):
            last = _cut(source, atoms, total, first, new, last)
        spans.append((atoms[first].start, atoms[last].end))
        new = last + 1
        if new == len(atoms):
            break
        # Step back over at most ``overlap`` tokens, leaving room for the next new atom.
        next_first = new
        for index in range(last, first, -1):
            if total[new] - total[index] > overlap or not fits(index, new):
                break
            if atoms[index].starts_word:
                next_first = index
        first = next_first
    return spans


def _cut(
    source: str, atoms: Sequence[_Atom], total: Sequence[int], first: int, new: int, last: int
) -> int:
    """The last atom of a full window: a paragraph end, else a sentence end, else ``last``.

    A boundary counts only if the chunk keeps three quarters of the window's tokens
    (300 of the default 400, the lower bound of CACHE-FR-11).
    """
    floor = (total[last + 1] - total[first]) * 3 / 4
    best, best_rank = last, _IN_SENTENCE
    for index in range(last, new - 1, -1):
        if total[index + 1] - total[first] < floor:
            break
        rank = _break_after(source, atoms[index], atoms[index + 1])
        if rank > best_rank:
            best, best_rank = index, rank
    return best


# @spec CACHE-15
def chunk(
    text_by_page: Sequence[str],
    sections: Sequence[Mapping[str, Any]] = (),
    target_tokens: int = 400,
    overlap_tokens: int = 50,
    hard_cap_chars: int = HARD_CAP_CHARS,
    title: str = "",
) -> list[dict[str, Any]]:
    """Split a document into overlapping chunks of about ``target_tokens`` tokens.

    ``text_by_page`` holds one string per page, page 1 first. Each section is
    ``{"title": str, "page": int, "char_start": int}``: where its heading begins, as an
    offset in that page (0 if left out). No chunk, and no overlap, crosses a section start.

    A chunk is ``{"ord", "content", "page_start", "page_end", "char_start", "char_end",
    "section", "title"}``; ``section`` is ``None`` before the first heading.
    """
    if not 0 <= overlap_tokens < target_tokens or hard_cap_chars <= 0:
        raise ValueError("Invalid chunk limits")
    source = PAGE_SEPARATOR.join(text_by_page)
    page_starts = list(
        accumulate((len(page) + len(PAGE_SEPARATOR) for page in text_by_page), initial=0)
    )[:-1]
    headings: list[tuple[int, str]] = []
    for section in sections:
        page = section["page"]
        if not 1 <= page <= len(text_by_page):
            raise ValueError("Section page out of range")
        offset = section.get("char_start", 0)
        # 0 is valid on an empty page; any other offset must point at text of the page.
        if offset != 0 and not 0 < offset < len(text_by_page[page - 1]):
            raise ValueError("Section offset out of range")
        headings.append((page_starts[page - 1] + offset, section["title"]))
    headings.sort(key=lambda heading: heading[0])

    atoms = _atoms(source, hard_cap_chars)
    ends = [atom.end for atom in atoms]
    # An offset inside a word puts the whole word in the new section.
    bounds = [0, *(bisect_right(ends, offset) for offset, _ in headings), len(atoms)]
    names = [None, *(name for _, name in headings)]

    chunks: list[dict[str, Any]] = []
    for name, begin, stop in zip(names, bounds, bounds[1:], strict=False):
        for start, end in _spans(
            source, atoms[begin:stop], target_tokens, overlap_tokens, hard_cap_chars
        ):
            chunks.append(
                {
                    "ord": len(chunks),
                    "content": source[start:end],
                    "page_start": bisect_right(page_starts, start),
                    "page_end": bisect_right(page_starts, end - 1),
                    "char_start": start,
                    "char_end": end,
                    "section": name,
                    "title": title,
                }
            )
    return chunks
