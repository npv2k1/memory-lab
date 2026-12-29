"""Dates, money, phones and emails read from text with regular expressions (UC6)."""

import unicodedata

import pytest

from memory_lab.drive.quick import find_quick, numbers, parse_date, parse_money, quick_data


@pytest.mark.parametrize(("text", "value"), [
    ("15/03/2026", "2026-03-15"), ("5-4-2026", "2026-04-05"), ("15.03.2026", "2026-03-15"),
    ("2026-03-15", "2026-03-15"), ("ngày 5 tháng 3 năm 2026", "2026-03-05"),
    ("Ngày 05 Tháng 12 Năm 2025", "2025-12-05"),
    ("15/03/26", None), ("04/15/2026", None), ("31/02/2026", None), ("tuần sau", None),
])
def test_dates_are_day_month_year(text, value):
    assert parse_date(text) == value


@pytest.mark.parametrize(("text", "value", "currency"), [
    ("125.000 đ", 125000, "VND"), ("125.000đ", 125000, "VND"), ("125,000 VND", 125000, "VND"),
    ("VND 2,000,000", 2000000, "VND"), ("1.250.000,00 VNĐ", 1250000, "VND"), ("500000 đồng", 500000, "VND"),
    ("1,5 triệu", 1500000, "VND"), ("1.5 triệu đồng", 1500000, "VND"), ("2 tỷ", 2000000000, "VND"),
    ("350 nghìn đồng", 350000, "VND"), ("75.000₫", 75000, "VND"),
    ("1,500 triệu", None, "VND"), ("1,5 đ", None, "VND"), ("$45.50", None, "USD"), ("45 USD", None, "USD"),
    ("50.000", None, None),
])
def test_money_is_whole_dong_only_when_it_is_clear(text, value, currency):
    assert parse_money(text) == (value, currency)


def test_text_is_read_for_dates_money_phones_and_emails():
    text = unicodedata.normalize("NFD", (
        "Ngày 15/03/2026, hạn 01/04/26. Liên hệ 024 1234 5678 hoặc +84 903 123 456, Mau@Example.com.\n"
        "Tổng 125.000 đ, cọc 1,5 triệu. Mã số 0012. Có 2 triệu người, giao 5 đến 7 ngày, phiên bản 3.1.12."
    ))
    found = find_quick(text, 2)
    assert [(d["value"], d["page"]) for d in found["dates"]] == [("2026-03-15", 2), (None, 2)]
    assert found["dates"][1]["text"] == "01/04/26"
    assert [m["value"] for m in found["money"]] == [125000, 1500000]
    assert [p["value"] for p in found["phones"]] == ["02412345678", "0903123456"]
    assert [e["value"] for e in found["emails"]] == ["mau@example.com"]
    assert found["addresses"] == []


def test_apple_pages_use_their_detector_data_and_typed_pages_the_text():
    blocks = [
        {"text": "Scan says 01/01/2020 in a place the detector skipped", "page": 1},
        {"text": "Typed page: 20/11/2026 và 90.000 đ", "page": 2},
    ]
    artifact = {"parser": "apple", "pages": [
        {"number": 1, "ocr": True, "codes": [{"symbology": "qr", "payload": "hello"}], "data": [
            {"type": "date", "text": "15/03/2026"}, {"type": "money", "text": "125.000 đ"},
            {"type": "address", "text": "12 đường Láng, Hà Nội"}, {"type": "phone", "text": "024 1234 5678"},
            {"type": "email", "text": "mau@example.com"}, {"type": "url", "text": "example.com"},
        ]},
        {"number": 2, "ocr": False, "codes": [], "data": []},
    ]}
    found = quick_data(blocks, artifact)
    assert [(d["value"], d["page"]) for d in found["dates"]] == [("2026-03-15", 1), ("2026-11-20", 2)]
    assert [(m["value"], m["page"]) for m in found["money"]] == [(125000, 1), (90000, 2)]
    assert [(a["text"], a["page"]) for a in found["addresses"]] == [("12 đường Láng, Hà Nội", 1)]
    assert found["codes"] == [{"symbology": "qr", "payload": "hello", "page": 1}]
    assert [p["value"] for p in found["phones"]] == ["02412345678"]


def test_numbers_of_a_text_leave_out_dates_and_phones():
    found = numbers("Ngày 15/03/2026, gọi 0903 123 456: 10 cái, 50.000 đ, 1,5 triệu, 2,5 kg")
    assert {10, 50000, 1500000, 2.5} <= found
    assert not {15, 3, 2026, 903, 456} & found
