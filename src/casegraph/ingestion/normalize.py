"""Text normalization and fixed-size passage chunking (§6.2, §8.2).

Passage offsets are character offsets into the *normalized* body, which is what
is stored in ``document_versions.body``, so highlights line up exactly.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_WS_RUN = re.compile(r"[ \t]+")
_BLANK_RUN = re.compile(r"\n{3,}")
_TOKEN = re.compile(r"\S+")


@dataclass(frozen=True)
class Passage:
    ordinal: int
    char_start: int
    char_end: int
    text: str


def normalize_body(text: str) -> str:
    """Unicode NFKC, newline normalization, and whitespace collapsing.

    Offsets for downstream passages index into this result.
    """
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [_WS_RUN.sub(" ", line).strip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = _BLANK_RUN.sub("\n\n", text)
    return text.strip()


def chunk_text(
    text: str,
    *,
    chunk_size: int = 512,
    overlap: int = 64,
) -> list[Passage]:
    """Split into fixed-size (token-approximate) chunks with exact char offsets.

    ``chunk_size`` and ``overlap`` are counted in whitespace-delimited tokens,
    which is the shared chunking for systems A, B, C and E (§8.2).
    """
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    if overlap < 0 or overlap >= chunk_size:
        raise ValueError("overlap must satisfy 0 <= overlap < chunk_size")

    matches = list(_TOKEN.finditer(text))
    n = len(matches)
    if n == 0:
        return []

    passages: list[Passage] = []
    start_idx = 0
    ordinal = 0
    while start_idx < n:
        end_idx = min(start_idx + chunk_size, n)
        char_start = matches[start_idx].start()
        char_end = matches[end_idx - 1].end()
        passages.append(
            Passage(ordinal=ordinal, char_start=char_start, char_end=char_end, text=text[char_start:char_end])
        )
        ordinal += 1
        if end_idx >= n:
            break
        start_idx = end_idx - overlap
    return passages
