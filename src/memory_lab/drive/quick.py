"""Quick data of a document (UC6): dates, money, phones, emails, addresses and codes, without an LLM.

Apple's data detectors supply them for pages read by OCR; other text is read with the regular expressions
here, which leave addresses out. Vietnamese forms: day/month/year, "125.000 đ", "1,5 triệu". An ambiguous
date or amount keeps its raw text and has no value.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from typing import Any

MAX_ENTRIES = 200  # per list, so that a long spreadsheet cannot grow its record without limit

_DATE = re.compile(
    r"(?<![\w/.-])(?:"
    r"(?P<iso_y>\d{4})-(?P<iso_m>\d{2})-(?P<iso_d>\d{2})"
    r"|(?P<d>\d{1,2})/(?P<m>\d{1,2})/(?P<y>\d{4}|\d{2})"
    r"|(?P<d2>\d{1,2})(?P<sep>[.-])(?P<m2>\d{1,2})(?P=sep)(?P<y2>\d{4})"
    r"|(?:ngày\s+)(?P<d3>\d{1,2})\s+tháng\s+(?P<m3>\d{1,2})\s+năm\s+(?P<y3>\d{4})"
    r")(?![\w/]|[.-]\d)",
    re.IGNORECASE,
)
_NUMBER = r"\d+(?:[.,]\d+)*"
_SCALES = {"nghìn": 10**3, "ngàn": 10**3, "triệu": 10**6, "tỷ": 10**9, "tỉ": 10**9}
_SCALE = "|".join(_SCALES)
_MONEY = re.compile(
    rf"(?:(?<!\w)(?P<prefix>VNĐ|VND|USD|\$)\s?)?(?<![\d.,])(?P<number>{_NUMBER})"
    rf"(?:\s?(?P<scale>{_SCALE})(?!\w))?(?:\s?(?P<suffix>VNĐ|VND|đồng|đ|₫|USD|\$)(?!\w))?",
    re.IGNORECASE,
)
_COUNTED = re.compile(r"\s*(?:người|lượt|cổ phiếu|đô)(?!\w)", re.IGNORECASE)  # "2 triệu người" is no money
_GROUPED = re.compile(r"(\d{1,3})((?:([.,])\d{3})(?:\3\d{3})*)(?:(?!\3)[.,](\d{1,2}))?")
_PHONE = re.compile(r"(?<![\w+.,/-])(?:\+84[ .-]?|\(?0)\d(?:[ .)-]{0,2}\d){7,9}(?!\w|[.,]\d)")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _iso(match: re.Match) -> str | None:
    year, month, day = (
        next((match[name] for name in names if match[name]), "")
        for names in (("iso_y", "y", "y2", "y3"), ("iso_m", "m", "m2", "m3"), ("iso_d", "d", "d2", "d3"))
    )
    if len(year) != 4:  # "15/03/26": which century?
        return None
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return None


def parse_date(text: str) -> str | None:
    """ISO date of the first date written in ``text``."""
    match = _DATE.search(nfc(text))
    return _iso(match) if match else None


def dates_in(text: str) -> set[str]:
    return {value for match in _DATE.finditer(nfc(text)) if (value := _iso(match))}


def _number(token: str) -> tuple[float | None, bool]:
    """(value, is one group of three digits that could also be a decimal part)."""
    if match := _GROUPED.fullmatch(token):
        groups = re.sub(r"[.,]", "", match[2])
        value = int(match[1] + groups) + (float(f"0.{match[4]}") if match[4] else 0)
        return value, len(groups) == 3 and not match[4]
    if re.fullmatch(r"\d+(?:[.,]\d+)?", token):
        return float(token.replace(",", ".")), False
    return None, False


def _amount(match: re.Match) -> tuple[int | None, str | None]:
    marker = (match["prefix"] or match["suffix"] or "").upper()
    scale = (match["scale"] or "").lower()
    currency = "USD" if marker in ("USD", "$") else "VND" if marker or scale else None
    value, doubtful = _number(match["number"])
    if currency != "VND" or value is None or (scale and doubtful):  # "1,500 triệu": 1.5 or 1500?
        return None, currency
    value *= _SCALES.get(scale, 1)
    return (round(value) if abs(value - round(value)) < 1e-6 else None), currency


def parse_money(text: str) -> tuple[int | None, str | None]:
    """(whole đồng or None, currency or None) of the first number in ``text``."""
    match = _MONEY.search(nfc(text))
    return _amount(match) if match else (None, None)


def numbers(text: str) -> set[float]:
    """Every number written in ``text``, outside dates and phone numbers; "1,5 triệu" counts both ways."""
    text = _PHONE.sub(" ", _DATE.sub(" ", nfc(text)))
    found: set[float] = set()
    for match in re.finditer(rf"({_NUMBER})(?:\s?({_SCALE})(?!\w))?", text, re.IGNORECASE):
        value, doubtful = _number(match[1])
        if value is None:
            continue
        found.add(value)
        if match[2] and not doubtful:
            found.add(value * _SCALES[match[2].lower()])
    return found


def _phone(text: str) -> str:
    digits = re.sub(r"[^\d+]", "", text)
    return "0" + digits[3:] if digits.startswith("+84") else digits


def _is_money(match: re.Match, text: str) -> bool:
    if match["prefix"] or match["suffix"]:
        return True
    return (match["scale"] or "").lower() in ("triệu", "tỷ", "tỉ") and not _COUNTED.match(text, match.end())


def _empty() -> dict[str, list]:
    return {"dates": [], "money": [], "phones": [], "emails": [], "addresses": [], "codes": []}


def _add(found: dict[str, list], name: str, entry: dict[str, Any]) -> None:
    if entry not in found[name] and len(found[name]) < MAX_ENTRIES:
        found[name].append(entry)


def find_quick(text: str, page: int | None = None, found: dict[str, list] | None = None) -> dict[str, list]:
    """Quick data of plain text. Addresses need Apple's detectors."""
    found = _empty() if found is None else found
    text = nfc(text)
    for match in _DATE.finditer(text):
        _add(found, "dates", {"text": match[0], "value": _iso(match), "page": page})
    for match in _MONEY.finditer(text):
        if _is_money(match, text):
            value, currency = _amount(match)
            _add(found, "money", {"text": match[0], "value": value, "currency": currency, "page": page})
    for match in _PHONE.finditer(text):
        _add(found, "phones", {"text": match[0], "value": _phone(match[0]), "page": page})
    for match in _EMAIL.finditer(text):
        _add(found, "emails", {"text": match[0], "value": match[0].lower(), "page": page})
    return found


def _detected(found: dict[str, list], kind: str, text: str, page: int) -> None:
    """One result of Apple's data detectors, normalised the same way."""
    entry: dict[str, Any] = {"text": text, "page": page}
    if kind == "date":
        _add(found, "dates", {**entry, "value": parse_date(text)})
    elif kind == "money":
        value, currency = parse_money(text)
        _add(found, "money", {**entry, "value": value, "currency": currency})
    elif kind == "phone":
        _add(found, "phones", {**entry, "value": _phone(text)})
    elif kind == "email":
        _add(found, "emails", {**entry, "value": text.lower()})
    elif kind == "address":
        _add(found, "addresses", {**entry, "value": text})


def quick_data(blocks: list[dict], artifact: dict) -> dict[str, list]:
    """``blocks`` of the normalised document and the ``artifact`` of its parser."""
    pages = artifact.get("pages") if artifact.get("parser") == "apple" else None
    scanned = {page["number"] for page in pages or [] if page.get("ocr")}
    found = _empty()
    for page in pages or []:
        for item in page.get("data") or []:
            _detected(found, item["type"], item["text"], page["number"])
        for code in page.get("codes") or []:
            _add(found, "codes", {**code, "page": page["number"]})
    for block in blocks:
        if block.get("page") not in scanned:
            find_quick(block["text"], block.get("page"), found)
    for entries in found.values():
        entries.sort(key=lambda entry: entry["page"] or 0)
    return found
