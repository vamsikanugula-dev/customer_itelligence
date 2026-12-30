"""Versioned exact normalisation with an offset map for quote verification."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

NORMALISATION_POLICY_VERSION = "nfkc_ws_punct_v1"

PUNCTUATION_MAP = {
    "\u2018": "'",
    "\u2019": "'",
    "\u201a": "'",
    "\u201b": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u201e": '"',
    "\u201f": '"',
    "\u2013": "-",
    "\u2014": "-",
    "\u2212": "-",
    "\u2026": "...",
    "\u00a0": " ",
    "\u200b": "",
}


@dataclass(frozen=True, slots=True)
class NormalisedText:
    text: str
    # Each output character maps to (raw_start, raw_end) in the input string.
    offset_map: tuple[tuple[int, int], ...]


def _ascii_punctuation(char: str) -> str:
    return PUNCTUATION_MAP.get(char, char)


def normalise_with_map(text: str) -> NormalisedText:
    """Apply the pinned policy and map every output character to input offsets.

    Policy nfkc_ws_punct_v1:
    - Unicode NFKC and case folding
    - whitespace runs collapse to one ASCII space and edges are trimmed
    - curly quotes/dashes/ellipsis normalise to ASCII punctuation
    """

    output: list[str] = []
    offset_map: list[tuple[int, int]] = []
    pending_space: tuple[int, int] | None = None
    last_was_space = True

    index = 0
    while index < len(text):
        start = index
        index += 1
        # NFKC can compose across combining marks and across characters that
        # have no combining class, such as Hangul Jamo L+V+T. Keep any
        # adjacent characters in the same cluster when normalizing them
        # together differs from normalizing them separately.
        while index < len(text):
            if unicodedata.combining(text[index]) != 0:
                index += 1
                continue
            prefix = text[start:index]
            candidate = text[index]
            combined = unicodedata.normalize("NFKC", prefix + candidate)
            separate = unicodedata.normalize("NFKC", prefix) + unicodedata.normalize(
                "NFKC", candidate
            )
            if combined != separate:
                index += 1
                continue
            break
        normalized = unicodedata.normalize("NFKC", text[start:index]).casefold()
        for char in normalized:
            char = _ascii_punctuation(char)
            if not char:
                continue
            if char.isspace():
                if last_was_space:
                    continue
                last_was_space = True
                pending_space = (start, index)
                continue
            if pending_space is not None:
                output.append(" ")
                offset_map.append(pending_space)
                pending_space = None
            last_was_space = False
            for piece in char:
                output.append(piece)
                offset_map.append((start, index))
    # Trailing pending whitespace is dropped.
    return NormalisedText(text="".join(output), offset_map=tuple(offset_map))


def normalise_text(
    text: str, policy_version: str = NORMALISATION_POLICY_VERSION
) -> str:
    if policy_version != NORMALISATION_POLICY_VERSION:
        raise ValueError(f"Unsupported normalisation policy version: {policy_version}")
    return normalise_with_map(text).text


@dataclass(frozen=True, slots=True)
class ExactMatch:
    char_start: int
    char_end: int
    normalised_start: int
    normalised_end: int


def find_exact_normalised(
    quote: str,
    source_text: str,
    policy_version: str = NORMALISATION_POLICY_VERSION,
) -> ExactMatch | None:
    """Locate a quote by exact normalised search.

    No fuzzy alignment, edit distance, or partial token matching is used.
    Returns source offsets for the matched range, or None.
    """

    if policy_version != NORMALISATION_POLICY_VERSION:
        raise ValueError(f"Unsupported normalisation policy version: {policy_version}")
    normalised_quote = normalise_with_map(quote).text
    if not normalised_quote:
        return None
    normalised_source = normalise_with_map(source_text)
    mapping = normalised_source.offset_map
    if not mapping:
        return None
    position = normalised_source.text.find(normalised_quote)
    while position >= 0:
        end_position = position + len(normalised_quote)
        if end_position <= len(mapping):
            # Reject matches that cut through one source character's
            # normalised expansion (for example one dot of an ellipsis).
            starts_cleanly = position == 0 or mapping[position] != mapping[position - 1]
            ends_cleanly = (
                end_position == len(mapping)
                or mapping[end_position] != mapping[end_position - 1]
            )
            if starts_cleanly and ends_cleanly:
                char_start = mapping[position][0]
                char_end = mapping[end_position - 1][1]
                if 0 <= char_start < char_end <= len(source_text) and char_start >= 0:
                    return ExactMatch(
                        char_start=char_start,
                        char_end=char_end,
                        normalised_start=position,
                        normalised_end=end_position,
                    )
        position = normalised_source.text.find(normalised_quote, position + 1)
    return None
