# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from __future__ import annotations

import re
import unicodedata
from typing import NamedTuple

# Unicode DOUBLE quote characters → normalized to ASCII ", the phrase delimiter.
# The single ones are deliberately absent: a phone keyboard types an apostrophe
# as U+2019, so folding it here turned "huile d’olive" into a phrase opening
# after "d" and left the rest of the query unbalanced.
_QUOTE_CHARS = re.compile(r'["\u00AB\u00BB\u201C\u201D\u201E\u201F\u2039\u203A\u300C\u300D\u300E\u300F\uFF02]')

# Apostrophes, in every form a keyboard produces them → a word separator.
# Keeping them inside the word emitted `d'olive:*`, where tsquery reads the
# quote as a lexeme delimiter and answers `syntax error at or near "olive"`.
# Splitting matches what to_tsvector does with French elision anyway: "huile
# d'olive" indexes as `huil` and `oliv`, the `d` being a stop word.
_APOSTROPHE_CHARS = re.compile(r"['\u2018\u2019\u201A\u201B\u02B9\u02BC\u2032]")


def _normalize_input(raw: str) -> str:
    """
    Normalize search input:
    - Convert Unicode double quote variants to ASCII "
    - Turn every apostrophe form into a separator
    - Keep +, -, alphanumeric, spaces, and ASCII "
    - Turn a character that expands to punctuation (½ → 1⁄2) into a separator
    - Strip everything else
    """
    # Normalize quotes, then split on apostrophes
    raw = _QUOTE_CHARS.sub('"', raw)
    raw = _APOSTROPHE_CHARS.sub(" ", raw)

    # Keep only: alphanumeric, spaces, ", +, -
    result = []
    for ch in raw:
        if (ch.isalnum() and unicodedata.normalize("NFKC", ch).isalnum()) or ch in (" ", '"', "+", "-"):
            result.append(ch)
        else:
            result.append(" ")

    return "".join(result)


def parse_search_input(raw: str) -> str:
    """
    Parse a Google-style search string into a PostgreSQL tsquery expression.

    Rules:
    - Bare words → prefix match with :*
    - "quoted phrases" → exact phrase match (proximity <->), no :*
    - +word → mandatory (AND)
    - -word → excluded (NOT)
    - Multiple bare words → OR between them
    - +/- terms are combined with AND to the rest
    """
    return "".join(piece.text for piece in search_pieces(raw))


FUZZY_MAX_CORRECTIONS = 8


class SearchPiece(NamedTuple):
    text: str
    correctable: bool = False


def search_pieces(raw: str, max_corrections: int = FUZZY_MAX_CORRECTIONS) -> list[SearchPiece]:
    """
    The tsquery of `parse_search_input` cut into pieces whose texts, joined, give it back.
    The first `max_corrections` words are flagged `correctable`: a fuzzy search swaps each
    of them for its closest word of the vocabulary before joining.
    """
    words = 0

    def word(text: str) -> SearchPiece:
        nonlocal words
        words += 1
        return SearchPiece(text, words <= max_corrections)

    def joined(groups: list[list[SearchPiece]], separator: str) -> list[SearchPiece]:
        return [piece for i, group in enumerate(groups) for piece in [SearchPiece(separator)][:i] + group]

    optional: list[list[SearchPiece]] = []
    mandatory: list[list[SearchPiece]] = []
    excluded: list[list[SearchPiece]] = []

    for token in _tokenize(_normalize_input(raw.strip())):
        if token.type == "phrase":
            phrase = joined([[word(text)] for text in token.value.split(" <-> ")], " <-> ")
            mandatory.append([SearchPiece("("), *phrase, SearchPiece(")")])
            continue

        term = [word(token.value.removesuffix(":*")), SearchPiece(":*")]

        if token.type == "mandatory":
            mandatory.append([SearchPiece("("), *term, SearchPiece(")")])
        elif token.type == "excluded":
            excluded.append([SearchPiece("!("), *term, SearchPiece(")")])
        else:
            optional.append(term)

    parts = mandatory + excluded

    if optional:
        either = joined(optional, " | ")
        parts.insert(0, [SearchPiece("("), *either, SearchPiece(")")] if len(optional) > 1 else either)

    return joined(parts, " & ")


class _Token:
    __slots__ = ("type", "value")

    def __init__(self, type: str, value: str):
        self.type = type
        self.value = value


def _tokenize(raw: str) -> list[_Token]:
    """Tokenize the normalized search input into typed tokens."""
    tokens = []
    i = 0

    while i < len(raw):
        ch = raw[i]

        if ch.isspace():
            i += 1
            continue

        # Quoted phrase
        if ch == '"':
            end = raw.find('"', i + 1)
            if end == -1:
                end = len(raw)
            phrase = raw[i + 1 : end].strip()
            if phrase:
                words = phrase.split()
                words = [w for w in words if w]
                if words:
                    tokens.append(_Token("phrase", " <-> ".join(words)))
            i = end + 1
            continue

        # +word or + word (mandatory)
        if ch == "+":
            # Skip spaces between + and word
            j = i + 1
            while j < len(raw) and raw[j].isspace():
                j += 1
            if j < len(raw) and raw[j].isalnum():
                word, i = _read_word(raw, j)
                if word:
                    tokens.append(_Token("mandatory", f"{word}:*"))
                continue
            i += 1
            continue

        # -word or - word (excluded)
        if ch == "-":
            j = i + 1
            while j < len(raw) and raw[j].isspace():
                j += 1
            if j < len(raw) and raw[j].isalnum():
                word, i = _read_word(raw, j)
                if word:
                    tokens.append(_Token("excluded", f"{word}:*"))
                continue
            i += 1
            continue

        # Skip non-alphanumeric
        if not ch.isalnum():
            i += 1
            continue

        # Bare word
        word, i = _read_word(raw, i)
        if word:
            tokens.append(_Token("bare", f"{word}:*"))

    return tokens


def _read_word(raw: str, start: int) -> tuple[str, int]:
    """Read a word (alphanumeric + hyphens) from position start."""
    end = start
    while end < len(raw) and (raw[end].isalnum() or raw[end] == "-"):
        end += 1
    word = raw[start:end].strip("-")
    return word, end


__all__ = [
    "parse_search_input",
]
