"""Quick data of a document (UC6): dates, money, phones, emails, addresses and codes, without an LLM.

Apple's data detectors supply them for pages read by OCR; other text is read with the regular expressions
here, which leave addresses out; pages read by OCR get both. Vietnamese forms: day/month/year, "125.000 đ",
"1 250 000 đ", "1,5 triệu", "1 triệu 500 nghìn", "2 triệu rưỡi", "1tr5", "500k". An ambiguous date or amount keeps its raw
text and has no value: an empty value is better than a wrong one.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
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
_SPACE = "[ \u00a0\u202f]"
_SPACED = rf"\d{{1,3}}(?:{_SPACE}\d{{3}})+(?!\d|[.,]\d)"  # "1 250 000"
_SCALES = {"nghìn": 10**3, "ngàn": 10**3, "triệu": 10**6, "tỷ": 10**9, "tỉ": 10**9}
_SCALE = "|".join(_SCALES)
_CURRENCIES = {
    "VNĐ": "VND", "VND": "VND", "ĐỒNG": "VND", "Đ": "VND", "₫": "VND", "USD": "USD", "US$": "USD", "$": "USD",
    "EUR": "EUR", "€": "EUR", "GBP": "GBP", "£": "GBP", "JPY": "JPY", "¥": "JPY", "CNY": "CNY", "SGD": "SGD",
    "AUD": "AUD",
}
_PREFIX = r"VNĐ|VND|USD|US\$|EUR|GBP|JPY|CNY|SGD|AUD|\$|€|£|¥"
_SUFFIX = rf"(?:\s?(?P<suffix>{_PREFIX}|đồng|đ|₫)(?!\w))?"
_MONEY = re.compile(
    rf"(?:(?<!\w)(?P<prefix>{_PREFIX})\s?)?(?<![\d.,])(?P<number>{_SPACED}|{_NUMBER})"
    rf"(?:\s?(?P<scale>{_SCALE})(?!\w)|(?P<short>k|tr\d?)(?!\w))?{_SUFFIX}",
    re.IGNORECASE,
)
# "500k" and "1tr5" are amounts; "4K", "10k Ω", "A500k" and "500k-A" are sizes and product codes.
_PERIOD = (  # "500k/tháng", "50k/kg"
    r"tháng|người|ngày|giờ|cái|chiếc|suất|vé|lần|năm|tuần|đêm|phòng|căn|m2|kg|ly|cốc|chai|lon|gói|hộp|phần|bộ|lít"
)
_NOT_AFTER_SHORT = re.compile(
    rf"-\w|/(?!(?:{_PERIOD})(?!\w))|\s*(?:Ω|\u2126|ohm|k?hz|rpm|dpi|view|follow|sub|like|lượt|người|km|bước|sao|token)"
    r"(?!\w)",
    re.IGNORECASE,
)
_AFTER_TR = re.compile(r"[ \t]+\d{1,3}k?(?![\w.,/%-])", re.IGNORECASE)  # "1tr 200": not understood
# Counted things and percentages after an amount are not part of it: "lương 10 triệu 13 tháng".
_COUNT = (
    r"%|(?:phần|tháng|phòng|người|cái|chiếc|năm|ngày|tuần|giờ|lần|căn|suất|vé|m2|m²|đợt|kỳ|bộ|hộp|thùng|kg"
    r"|tầng|ghế|xe|con|quyển|cuốn|gói)(?!\w)"
)
# What may follow "1 triệu": smaller parts, "rưỡi", or something that is not understood.
_PART = re.compile(
    rf"{_SPACE}+(?P<number>\d{{1,3}})(?![\d.,]){_SPACE}?(?P<scale>{_SCALE})(?!\w){_SUFFIX}", re.IGNORECASE
)
_HALF = re.compile(rf"{_SPACE}+rư(?:ỡ|ở)i(?!\w){_SUFFIX}", re.IGNORECASE)
_TAIL = re.compile(
    rf"{_SPACE}+(?:(?:lẻ|linh){_SPACE}+)?(?:"
    rf"(?:{_NUMBER})(?![\d/.,-])(?!\s?(?:{_COUNT}))(?:\s?(?:trăm|chục|mươi|{_SCALE})(?!\w))*"
    rf"|(?:(?:một|hai|ba|bốn|năm|sáu|bảy|tám|chín|vài|mấy)\s+)?(?:trăm|chục|mươi|mười)(?!\w)(?:\s+(?:{_SCALE})(?!\w))?"
    rf"){_SUFFIX}",
    re.IGNORECASE,
)
# "một triệu 500 nghìn": the number goes on from words. After "1 triệu" it is another amount.
_CONTINUES = re.compile(rf"(?:(?<!\d\s)(?<!\w)(?:{_SCALE})|trăm|mươi|mười|\dtr\d?)\s+$", re.IGNORECASE)
# A spaced number is one amount only where a quantity cannot stand before it: "Bút 10 125 000 đ".
_BEFORE_SPACED = re.compile(
    r"(?:^|[\n:=(|+*•\-]|(?<!\w)(?:tổng|cộng|tiền|giá|phí|cọc|là|trị|toán|trả|thu|chi|lương|nộp|thuế|giảm))[ \t]*$",
    re.IGNORECASE,
)
# "10 125 000" may be 10 of 125.000: in a table, or after a word for a quantity.
_QUANTITY_LABEL = re.compile(r"(?<!\w)(?:SL|số lượng|qty|quantity)\s*[:=|(\-]*\s*$", re.IGNORECASE)
_QUANTITY_HEADER = re.compile(r"(?:sl|số lượng|qty|quantity)(?!\w)", re.IGNORECASE)
# The whole cell: a row labelled "Tổng đài" is no total row.
_TOTAL_CELL = re.compile(r"(?:tổng(?: cộng| tiền| thanh toán)?|cộng(?: tiền hàng)?|thành tiền|total)\s*:?$", re.IGNORECASE)
_MAX_ROW = 1000  # a longer line is not read as a table row
_SIGN = re.compile(r"(?:^|(?<=[\s(:=|]))[-−]$")
# Codes only as whole uppercase words, and not beside a number: that is an amount.
_NAMED = re.compile(r"(?<!\d)(?<!\d[ \t])(?<!\w)(USD|EUR|GBP|JPY|CNY|AUD|US\$|\$|€|£|¥)(?![ \t]?\d)(?!\w)")
_NAMED_SGD = re.compile(r"\(\s*SGD\s*\)|(?i:currency|đơn vị(?: tính)?|tiền tệ|loại tiền)\s*:?\s*SGD(?!\w)")
# A currency written out, or in lower case, only counts after a label: "Đơn vị tính: cái" is a unit of goods.
_LABEL = (
    r"(?:(?<!\w)(?:currency|đơn vị(?: tính| tiền(?: tệ)?)?|đvt|tiền tệ|loại tiền|thanh toán bằng"
    r"|(?:amounts?|prices?)(?: are)? in)|\(\s*in(?!\w))"
    r"\s*[:=\-]?\s*\(?\s*(?:(?:1[.,]000|nghìn|ngàn|triệu|thousands?(?: of)?|millions?(?: of)?)\s+)?"
)
_WORDS = (  # the specific names first
    ("SGD", r"sgd|singapore dollars?|đô[ -]?la sing(?:apore)?"),
    ("AUD", r"aud|australian dollars?|đô[ -]?la úc"),
    ("HKD", r"hkd|hong kong dollars?|đô[ -]?la hồng k[ôo]ng"),
    ("CAD", r"cad|canadian dollars?|đô[ -]?la canada"),
    ("NZD", r"nzd|new zealand dollars?"),
    ("EUR", r"eur|euros?|đồng euro|ơ[ -]?rô"),
    ("GBP", r"gbp|pounds?(?: sterling)?|bảng anh"),
    ("JPY", r"jpy|yen|yên(?: nhật)?"),
    ("CNY", r"cny|rmb|yuan|nhân dân tệ"),
    ("THB", r"thb|(?:thai )?baht|bạt thái"),
    ("KRW", r"krw|(?:korean )?won"),
    ("CHF", r"chf|(?:swiss )?francs?"),
    ("MYR", r"myr|ringgit"),
    ("IDR", r"idr|rupiah"),
    ("INR", r"inr|(?:indian )?rupees?"),
    ("TWD", r"twd"),
    ("USD", r"usd|us\$|u\.s\.\s?dollars?|(?:us |american )?dollars?|đô[ -]?la(?: mỹ)?|đô mỹ|mỹ kim|đô(?=\s*(?:[).,;]|$))"),
)
_WORDED = re.compile(
    _LABEL + "(?:" + "|".join(f"(?P<{code}>{words})" for code, words in _WORDS) + r")(?!\w)",
    re.IGNORECASE | re.MULTILINE,
)
# A statement that the amounts are in đồng: after a label, in brackets, or at the end of the amount in words.
_DONG = re.compile(
    _LABEL + r"(?:vnđ|vnd|₫|(?:việt nam )?đồng(?! (?:euro|đô|yên|nhân)))(?!\w)"
    r"|\(\s*(?:đvt\s*:?\s*)?(?:vnđ|vnd|đồng)\s*\)"
    r"|(?:(?:nghìn|ngàn|triệu|tỷ|tỉ|trăm|mươi|mười)|bằng chữ[^\n]*?) +đồng(?: chẵn)?(?=\s*(?:[./)|]|$))",
    re.IGNORECASE | re.MULTILINE,
)
# The currency of a bank account says nothing about the amounts.
_ACCOUNT_LINE = re.compile(
    r"(?<!\w)(?:số\s*t/?k|stk|tài khoản|a/c|account|swift|iban|ngân hàng|bank|beneficiary)(?!\w)", re.IGNORECASE
)
_COUNTED = re.compile(r"\s*(?:người|lượt|cổ phiếu|đô)(?!\w)", re.IGNORECASE)  # "2 triệu người" is no money
_GROUPED = re.compile(r"(\d{1,3})((?:([.,])\d{3})(?:\3\d{3})*)(?:(?!\3)[.,](\d{1,2}))?")
_PHONE = re.compile(r"(?<![\w+.,/-])(?:\+84[ .-]?|\(?0)\d(?:[ .)-]{0,2}\d){7,9}(?!\w|[.,]\d)")
# Anchored and bounded: a long unbroken string must not be scanned again from each of its characters.
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}")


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


def _plain(token: str) -> tuple[float | None, bool]:
    """``_number`` that also takes spaces between the thousands. "000" is a piece of a number, not zero."""
    if len(token) > 1 and token[0] == "0" and token[1] not in ".,":
        return None, False
    if re.search(_SPACE, token):
        return float(re.sub(_SPACE, "", token)), False
    return _number(token)


def _settled(text: str, start: int, line_start: int, line: str) -> bool:
    """Whether other cells show that no quantity is inside this one: a total row, or a filled quantity column."""
    cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
    column = text[line_start:start].count("|") - 1
    if any(_TOTAL_CELL.match(cell) for index, cell in enumerate(cells) if index != column):
        return True
    block = text.rfind("\n\n", 0, line_start) + 1
    head = text[block : block + _MAX_ROW].lstrip("\n")
    if not head.startswith("|"):
        return False
    names = [cell.strip() for cell in head.split("\n", 1)[0].strip().strip("|").split("|")]
    return any(
        _QUANTITY_HEADER.match(name) and index != column and index < len(cells) and cells[index].isdigit()
        for index, name in enumerate(names)
    )


def _ambiguous(text: str, start: int, token: str) -> bool:
    """Whether the spaced number at ``start`` could as well be a quantity followed by a price."""
    groups = re.split(_SPACE, token)
    if len(groups) < 3 or groups[1].startswith("0"):  # "000 000" is no price
        return False
    line_start = text.rfind("\n", max(0, start - _MAX_ROW), start) + 1
    end = text.find("\n", start, line_start + _MAX_ROW)
    line = text[line_start : end if end >= 0 else line_start + _MAX_ROW]
    if line.lstrip().startswith("|"):
        return not _settled(text, start, line_start, line)
    return bool(_QUANTITY_LABEL.search(text[max(0, start - 24) : start]))


def _short_scale(text: str, match: re.Match, token: str) -> int | None:
    """The value of "k" or "tr5" after the number, None where the token is something else."""
    short = match["short"].lower()
    start = match.start()
    attached = start > 0 and (text[start - 1].isalnum() or text[start - 1] in "_./,-")
    if attached and not _SIGN.search(text[max(0, start - 2) : start]):
        return None
    page = short != "k" and re.match(r"\.\s*\d", text[match.end("short") : match.end("short") + 4])  # "tr. 12"
    if page or _NOT_AFTER_SHORT.match(text, match.end("short")):
        return None
    if short == "k":
        whole = re.split(r"[.,]", token)[0]
        return 1000 if match["suffix"] or match["prefix"] or int(whole) >= 10 or whole != token else None
    return None if len(short) == 3 and not token.isdigit() else 10**6


def _own_amount(text: str, position: int, last: float) -> bool:
    """Whether another amount with its own, not smaller, unit starts here: "1 triệu 2 triệu"."""
    following = _PART.match(text, position)
    return bool(following) and _SCALES[following["scale"].lower()] >= last


def _amount(text: str, match: re.Match) -> dict[str, Any]:
    """The amount that starts with ``match``, with the parts that follow it."""
    token, scale = match["number"], (match["scale"] or "").lower()
    marker = match["suffix"] or match["prefix"]
    end = match.end()
    number_value, doubtful = _plain(token)
    short = (match["short"] or "").lower()
    multiplier = _SCALES.get(scale, 1)
    rejected = False
    if short:
        if found := _short_scale(text, match, token):
            multiplier, scale = found, short
        else:
            rejected, short = True, ""
    # "1,500 triệu": 1.5 or 1500?  A rejected "k" beside "đ" leaves the number unknown.
    unclear = number_value is None or (bool(scale) and doubtful) or (rejected and bool(marker))
    value = 0.0 if unclear else number_value * multiplier
    if short.startswith("tr"):
        value += int(short[2:] or 0) * 10**5
        if _AFTER_TR.match(text, match.end()):
            unclear = True
    before = text[max(0, match.start() - 24) : match.start()]
    if re.search(_SPACE, token) and not match["prefix"]:
        unclear = unclear or not _BEFORE_SPACED.search(before) or _ambiguous(text, match.start("number"), token)
    if _CONTINUES.search(before):
        unclear = True
    largest = scale
    if scale in _SCALES and not match["suffix"]:
        last = _SCALES[scale]
        while (part := _PART.match(text, end)) and _SCALES[part["scale"].lower()] < last:
            last = _SCALES[part["scale"].lower()]
            value += int(part["number"]) * last
            end, marker = part.end(), part["suffix"] or marker
            if part["suffix"]:
                break
        else:
            if half := _HALF.match(text, end):
                value += last / 2
                end, marker = half.end(), half["suffix"] or marker
            elif (tail := _TAIL.match(text, end)) and not _own_amount(text, end, last):
                unclear = True
                end, marker = tail.end(), tail["suffix"] or marker
    currency = _CURRENCIES.get(marker.upper()) if marker else "VND" if scale else None
    sign = -1 if _SIGN.search(before) else 1
    if re.search(r"\d[ \t]+[-−]$", before):  # "10.000 -125.000": a sign or a range?
        unclear = True
    number = None if unclear else sign * value
    whole = number is not None and currency == "VND" and abs(number - round(number)) < 1e-6
    return {
        "start": match.start(), "end": end, "currency": currency, "scale": largest, "short": bool(short),
        "number": number, "value": round(number) if whole else None,
    }


def _amounts(text: str) -> Iterator[dict[str, Any]]:
    """Every number of ``text`` read as an amount, compound ones as a whole."""
    position = 0
    while match := _MONEY.search(text, position):
        found = _amount(text, match)
        position = found["end"]
        yield {**found, "marked": bool(match["prefix"] or match["suffix"])}


def _is_money(amount: dict[str, Any], text: str) -> bool:
    if amount["marked"] or amount["short"] or (amount["currency"] and amount["currency"] != "VND"):
        return True
    return amount["scale"] in ("triệu", "tỷ", "tỉ") and not _COUNTED.match(text, amount["end"])


def money_in(text: str) -> list[tuple[float | None, str]]:
    """(number or None when unclear, currency) of every amount of money written in ``text``."""
    text = nfc(text)
    return [(a["number"], a["currency"] or "VND") for a in _amounts(text) if _is_money(a, text)]


def _in_account_line(text: str, position: int) -> bool:
    start = text.rfind("\n", 0, position) + 1
    end = text.find("\n", position)
    return bool(_ACCOUNT_LINE.search(text, start, len(text) if end < 0 else end))


def named_currencies(text: str) -> tuple[list[str], list[str]]:
    """Other currencies named away from a number ("Đơn vị tính: USD", "Total (USD)", "Currency: Euro", a
    lone "€"): (those that speak for the amounts, those on the line of a bank account)."""
    text = nfc(text)
    found = [(match.start(), _CURRENCIES[match[1]]) for match in _NAMED.finditer(text)]
    # Bare "SGD" is also a bank's "Sở Giao Dịch".
    found += [(match.start(), "SGD") for match in _NAMED_SGD.finditer(text)]
    found += [(match.start(match.lastgroup), match.lastgroup) for match in _WORDED.finditer(text)]
    amounts, accounts = {}, {}
    for position, currency in sorted(found):
        (accounts if _in_account_line(text, position) else amounts)[currency] = None
    return list(amounts), list(accounts)


def states_dong(text: str) -> bool:
    """Whether the text says away from a number that its amounts are in đồng."""
    text = nfc(text)
    return any(not _in_account_line(text, match.end() - 1) for match in _DONG.finditer(text))


def parse_money(text: str) -> tuple[int | None, str | None]:
    """(whole đồng or None, currency or None) of the first number in ``text``."""
    found = next(_amounts(nfc(text)), None)
    return (found["value"], found["currency"]) if found else (None, None)


def _strip(text: str) -> str:
    return _PHONE.sub(" ; ", _DATE.sub(" ; ", nfc(text)))


def numbers(text: str) -> set[float]:
    """Every number written in ``text``, outside dates and phone numbers; "1,5 triệu" counts both ways.

    A compound amount counts only as a whole, and an unclear one not at all.
    """
    text = _strip(text)
    found: set[float] = set()
    pieces, last = [], 0
    for amount in _amounts(text):
        chunk = text[amount["start"] : amount["end"]]
        # Each number is taken whole with its unit, so a long one is not scanned from every digit.
        parts = sum(bool(m[1]) for m in re.finditer(rf"{_NUMBER}(\s?(?:{_SCALE})(?!\w))?", chunk, re.IGNORECASE))
        spaced = re.search(rf"\d{_SPACE}\d{{3}}", chunk)
        money = _is_money(amount, text)
        short = amount["short"]
        if not short and parts <= 1 and not (spaced and money) and (amount["number"] is not None or not money):
            continue  # an ordinary number, read below
        if amount["number"] is not None:
            found.add(abs(amount["number"]))
        pieces.append(text[last : amount["start"]])
        last = amount["end"]
    rest = " ; ".join([*pieces, text[last:]])
    # A cell or line that is one spaced number.
    for match in re.finditer(rf"(?:^|(?<=[|\n;]))[ \t]*({_SPACED})[ \t]*(?=[|\n;]|$)", text):
        if not _ambiguous(text, match.start(1), match[1]):
            found.add(float(re.sub(_SPACE, "", match[1])))
    for match in re.finditer(rf"({_NUMBER})(?:\s?({_SCALE})(?!\w))?", rest, re.IGNORECASE):
        value, doubtful = _number(match[1])
        if value is None:
            continue
        found.add(value)
        if match[2] and not doubtful:
            found.add(value * _SCALES[match[2].lower()])
    return found


def claimed_numbers(text: str) -> list[float | None]:
    """What each number of ``text`` states ("12 triệu" states 12000000), None when it is unclear."""
    text = _strip(text)
    claimed = []
    for amount in _amounts(text):
        number = amount["number"]
        if number is None and not _is_money(amount, text):  # "07" of "HĐ-07" is not money, just 7
            number = _number(text[amount["start"] : amount["end"]].strip())[0]
        claimed.append(None if number is None else abs(number))
    return claimed


def _phone(text: str) -> str:
    digits = re.sub(r"[^\d+]", "", text)
    return "0" + digits[3:] if digits.startswith("+84") else digits


def _empty() -> dict[str, list]:
    return {"dates": [], "money": [], "phones": [], "emails": [], "addresses": [], "codes": []}


def _add(found: dict[str, list], name: str, entry: dict[str, Any], seen: set | None = None) -> None:
    """Once per value and page; without a value, once per text. ``seen`` notes every text that was read."""
    if seen is not None:
        seen.add((name, entry.get("page"), entry.get("text")))

    def key(item: dict) -> tuple:
        value = item.get("value")
        return (item.get("text") if value is None else value, item.get("currency"), item.get("page"))

    if len(found[name]) < MAX_ENTRIES and all(key(old) != key(entry) for old in found[name]):
        found[name].append(entry)


def find_quick(
    text: str, page: int | None = None, found: dict[str, list] | None = None, seen: set | None = None
) -> dict[str, list]:
    """Quick data of plain text. Addresses need Apple's detectors."""
    found = _empty() if found is None else found
    text = nfc(text)
    for match in _DATE.finditer(text):
        _add(found, "dates", {"text": match[0], "value": _iso(match), "page": page}, seen)
    for amount in _amounts(text):
        if _is_money(amount, text):
            entry = {"text": text[amount["start"] : amount["end"]], "value": amount["value"]}
            _add(found, "money", {**entry, "currency": amount["currency"], "page": page}, seen)
    for match in _PHONE.finditer(text):
        _add(found, "phones", {"text": match[0], "value": _phone(match[0]), "page": page}, seen)
    for match in _EMAIL.finditer(text):
        _add(found, "emails", {"text": match[0], "value": match[0].lower(), "page": page}, seen)
    return found


_DETECTED = {"date": "dates", "money": "money", "phone": "phones", "email": "emails", "address": "addresses"}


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
    """``blocks`` of the normalised document and the ``artifact`` of its parser.

    The expressions read every block. Apple's detectors add what they alone found on the pages read by OCR.
    """
    found = _empty()
    seen: set = set()  # repeated values included
    for block in blocks:
        find_quick(block["text"], block.get("page"), found, seen)
    pages = artifact.get("pages") if artifact.get("parser") == "apple" else None
    for page in pages or []:
        number = page["number"]
        for item in page.get("data") or []:
            name = _DETECTED.get(item["type"])
            # A piece of what the expressions read ("1 triệu" of "1 triệu 500 nghìn") is not a second entry.
            piece = nfc(item["text"])
            if name and not any(piece in text for kind, at, text in seen if (kind, at) == (name, number)):
                _detected(found, item["type"], item["text"], number)
        for code in page.get("codes") or []:
            entry = {**code, "page": number}
            if entry not in found["codes"] and len(found["codes"]) < MAX_ENTRIES:
                found["codes"].append(entry)
    for entries in found.values():
        entries.sort(key=lambda entry: entry["page"] or 0)
    return found
