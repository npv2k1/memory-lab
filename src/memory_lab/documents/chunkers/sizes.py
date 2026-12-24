"""Chunk sizes in characters or tokens.

Tokens are counted with tiktoken when it is installed and can load its vocabulary, else as characters / 4.
"""

import logging
from bisect import bisect_left, bisect_right
from functools import lru_cache
from typing import Any

logger = logging.getLogger(__name__)
ENCODING = "cl100k_base"
CHARS_PER_TOKEN = 4


@lru_cache(maxsize=1)
def _encoding() -> Any:
    try:
        import tiktoken

        return tiktoken.get_encoding(ENCODING)  # downloads the vocabulary on first use
    except ImportError:
        return None
    except Exception as exc:
        logger.warning("tiktoken_unavailable, counting characters / %d: %s", CHARS_PER_TOKEN, exc)
        return None


def tokenizer_name() -> str:
    return ENCODING if _encoding() else f"chars/{CHARS_PER_TOKEN}"


def _encode(text: str) -> list[int] | None:
    encoding = _encoding()
    try:
        return encoding.encode(text, disallowed_special=()) if encoding else None
    except ValueError:  # e.g. a million spaces in a row
        return None


def count_tokens(text: str) -> int:
    tokens = _encode(text)
    return -(-len(text) // CHARS_PER_TOKEN) if tokens is None else len(tokens)


class Ruler:
    """Measures ranges of one text in the unit chunk sizes are given in."""

    def __init__(self, text: str, unit: str):
        self._end = len(text)
        self._starts: list[int] | None = None  # offset of every token
        tokens = _encode(text) if unit == "tokens" else None
        if tokens is not None:
            _text, self._starts = _encoding().decode_with_offsets(tokens)
        self._chars = CHARS_PER_TOKEN if unit == "tokens" else 1

    def length(self, start: int, end: int) -> int:
        if end <= start:
            return 0
        if self._starts is None:
            return -(-(end - start) // self._chars)
        return bisect_left(self._starts, end) - bisect_right(self._starts, start) + 1

    def forward(self, start: int, size: int) -> int:
        """Furthest offset at most ``size`` after ``start``; always moves by at least one character."""
        if self._starts is None:
            return min(start + size * self._chars, self._end)
        at = bisect_right(self._starts, start) - 1 + size
        return max(start + 1, self._starts[at]) if at < len(self._starts) else self._end

    def back(self, end: int, size: int) -> int:
        """Earliest offset at most ``size`` before ``end``."""
        if self._starts is None:
            return max(0, end - size * self._chars)
        at = bisect_left(self._starts, end) - size
        return self._starts[at] if size and at >= 0 else 0 if size else end
