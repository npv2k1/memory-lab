"""Line diff between two versions of a text file, in the shape of GET /drive/files/{id}/diff."""

import re
from difflib import Match, SequenceMatcher
from itertools import accumulate
from typing import Any

MAX_ROWS = 5000
MAX_MATCH_LINES = 8000  # more changed lines than this are not worth setting up a matcher for
# SequenceMatcher is quadratic in the worst case; this many steps of its search take under a second.
MATCH_BUDGET = 3_000_000


def _lines(text: str) -> list[str]:
    """Split on newlines only, so numbers match the text preview (splitlines also splits on form feeds)."""
    lines = re.split(r"\r\n|\r|\n", text)
    return lines[:-1] if lines[-1] == "" else lines


class _OverBudget(Exception):
    pass


class _BudgetedMatcher(SequenceMatcher):
    """Gives up once its searches have taken ``MATCH_BUDGET`` steps."""

    def __init__(self, a: list[str], b: list[str]):
        super().__init__(None, a, b)
        self.left = MATCH_BUDGET
        # A search over a[i:j] visits each of those lines and every place the line has in b.
        self.cost = [0, *accumulate(1 + len(self.b2j.get(line, ())) for line in a)]

    def find_longest_match(self, alo: int = 0, ahi: int | None = None, blo: int = 0, bhi: int | None = None) -> Match:
        ahi = len(self.a) if ahi is None else ahi
        self.left -= self.cost[ahi] - self.cost[alo]
        if self.left < 0:
            raise _OverBudget
        return super().find_longest_match(alo, ahi, blo, bhi)


def _middle(a: list[str], b: list[str]) -> tuple[list[tuple[str, int, int, int, int]], bool]:
    """(opcodes, gave up). Giving up reports every line of ``a`` as deleted and of ``b`` as added."""
    if not a and not b:
        return [], False
    if max(len(a), len(b)) <= MAX_MATCH_LINES:
        try:
            return _BudgetedMatcher(a, b).get_opcodes(), False
        except _OverBudget:
            pass
    return [("replace", 0, len(a), 0, len(b))], True


def _opcodes(a: list[str], b: list[str]) -> tuple[list[tuple[str, int, int, int, int]], bool]:
    """(opcodes, gave up): equal head and tail, and the changed middle between them."""
    start = 0
    while start < min(len(a), len(b)) and a[start] == b[start]:
        start += 1
    end = 0
    while end < min(len(a), len(b)) - start and a[-1 - end] == b[-1 - end]:
        end += 1
    middle, gave_up = _middle(a[start:len(a) - end], b[start:len(b) - end])
    shifted = [(tag, i1 + start, i2 + start, j1 + start, j2 + start) for tag, i1, i2, j1, j2 in middle]
    head = [("equal", 0, start, 0, start)] if start else []
    tail = [("equal", len(a) - end, len(a), len(b) - end, len(b))] if end else []
    return head + shifted + tail, gave_up


def _row(kind: str, text: str, a: int | None, b: int | None) -> dict[str, Any]:
    return {"type": kind, "text": text, "a": a, "b": b}


def diff_text(a: str, b: str, context: int = 3) -> dict[str, Any]:
    """{rows, truncated}. ``a``/``b`` of a row are 1-based line numbers in the old and new text."""
    old, new = _lines(a), _lines(b)
    opcodes, gave_up = _opcodes(old, new)
    rows: list[dict[str, Any]] = []
    for position, (tag, i1, i2, j1, j2) in enumerate(opcodes):
        if len(rows) > MAX_ROWS:
            break
        if tag != "equal":
            rows.extend(_row("del", old[i], i + 1, None) for i in range(i1, min(i2, i1 + MAX_ROWS + 1)))
            rows.extend(_row("add", new[j], None, j + 1) for j in range(j1, min(j2, j1 + MAX_ROWS + 1)))
            continue
        # Context is kept next to a change only, so none before the first or after the last.
        keep_before = context if position else 0
        keep_after = context if position < len(opcodes) - 1 else 0
        hidden = i2 - i1 - keep_before - keep_after
        offsets = range(i2 - i1)
        if hidden > 1:  # a marker for a single line would save nothing
            offsets = [*range(keep_before), None, *range(i2 - i1 - keep_after, i2 - i1)]
        for offset in offsets:
            if offset is None:
                rows.append(_row("skip", f"{hidden} dòng không đổi", i1 + keep_before + 1, j1 + keep_before + 1))
            else:
                rows.append(_row("same", old[i1 + offset], i1 + offset + 1, j1 + offset + 1))
            if len(rows) > MAX_ROWS:
                break
    return {"rows": rows[:MAX_ROWS], "truncated": gave_up or len(rows) > MAX_ROWS}
