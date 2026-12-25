"""Line diff between two versions of a text file, in the shape of GET /drive/files/{id}/diff."""

import re
from difflib import SequenceMatcher
from typing import Any

MAX_ROWS = 5000
MAX_MATCH_LINES = 8000  # SequenceMatcher is quadratic in the worst case


def _lines(text: str) -> list[str]:
    """Split on newlines only, so numbers match the text preview (splitlines also splits on form feeds)."""
    lines = re.split(r"\r\n|\r|\n", text)
    return lines[:-1] if lines[-1] == "" else lines


def _opcodes(a: list[str], b: list[str]) -> list[tuple[str, int, int, int, int]]:
    """SequenceMatcher opcodes over the changed middle; a huge middle is reported as fully replaced."""
    start = 0
    while start < min(len(a), len(b)) and a[start] == b[start]:
        start += 1
    end = 0
    while end < min(len(a), len(b)) - start and a[-1 - end] == b[-1 - end]:
        end += 1
    mid_a, mid_b = a[start:len(a) - end], b[start:len(b) - end]
    if max(len(mid_a), len(mid_b)) > MAX_MATCH_LINES:
        middle = [("replace", 0, len(mid_a), 0, len(mid_b))]
    else:
        middle = SequenceMatcher(None, mid_a, mid_b).get_opcodes() if mid_a or mid_b else []
    shifted = [(tag, i1 + start, i2 + start, j1 + start, j2 + start) for tag, i1, i2, j1, j2 in middle]
    head = [("equal", 0, start, 0, start)] if start else []
    tail = [("equal", len(a) - end, len(a), len(b) - end, len(b))] if end else []
    return head + shifted + tail


def _row(kind: str, text: str, a: int | None, b: int | None) -> dict[str, Any]:
    return {"type": kind, "text": text, "a": a, "b": b}


def diff_text(a: str, b: str, context: int = 3) -> dict[str, Any]:
    """{rows, truncated}. ``a``/``b`` of a row are 1-based line numbers in the old and new text."""
    old, new = _lines(a), _lines(b)
    opcodes = _opcodes(old, new)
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
    return {"rows": rows[:MAX_ROWS], "truncated": len(rows) > MAX_ROWS}
