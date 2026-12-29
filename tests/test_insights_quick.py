"""Dates, money, phones and emails read from text with regular expressions (UC6)."""

import time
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


def test_apple_pages_add_what_their_detectors_alone_found():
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
    assert [(d["value"], d["page"]) for d in found["dates"]] == [("2020-01-01", 1), ("2026-03-15", 1), ("2026-11-20", 2)]
    assert [(m["value"], m["page"]) for m in found["money"]] == [(125000, 1), (90000, 2)]
    assert [(a["text"], a["page"]) for a in found["addresses"]] == [("12 đường Láng, Hà Nội", 1)]
    assert found["codes"] == [{"symbology": "qr", "payload": "hello", "page": 1}]
    assert [p["value"] for p in found["phones"]] == ["02412345678"]


def test_numbers_of_a_text_leave_out_dates_and_phones():
    found = numbers("Ngày 15/03/2026, gọi 0903 123 456: 10 cái, 50.000 đ, 1,5 triệu, 2,5 kg")
    assert {10, 50000, 1500000, 2.5} <= found
    assert not {15, 3, 2026, 903, 456} & found


@pytest.mark.parametrize(("text", "values"), [
    ("1 250 000 đ", [1250000]), ("Tổng cộng: 1 250 000 đ", [1250000]), ("Thành tiền 1\u00a0250\u00a0000 VND", [1250000]),
    ("1 triệu 500 nghìn đồng", [1500000]), ("1 tỷ 200 triệu", [1200000000]), ("2 triệu rưỡi", [2500000]),
    ("1 tỷ 200 triệu 500 nghìn đ", [1200500000]), ("-125.000 đ", [-125000]), ("Hoàn lại -125.000 đ", [-125000]),
    ("Giá 10.000-125.000 đ", [125000]), ("- 125.000 đ", [125000]), ("Bút 10 125.000 đ", [125000]),
    # Unclear: kept as text, without a value.
    ("2 triệu 5", [None]), ("2 triệu 500.000 đồng", [None]), ("1 tỷ 2 trăm triệu", [None]),
    ("1 tỷ hai trăm triệu", [None]), ("SL 2 125 000 đ", [None]), ("1.250 000 đ", [None]),
])
def test_amounts_are_right_or_empty(text, values):
    assert [entry["value"] for entry in find_quick(text)["money"]] == values


def test_two_amounts_in_a_row_stay_two():
    assert [e["value"] for e in find_quick("2 triệu, 500 nghìn đồng và 1 triệu 2 triệu")["money"]] == [
        2000000, 500000, 1000000,
    ]


def test_a_compound_amount_counts_only_as_a_whole():
    found = numbers("Cọc 1 triệu 500 nghìn đồng, phí 1 250 000 đ")
    assert {1500000, 1250000} <= found and not {1000000, 500000} & found


@pytest.mark.parametrize(("text", "currency"), [("€45", "EUR"), ("US$ 120", "USD"), ("120 GBP", "GBP")])
def test_other_currencies_have_no_dong_value(text, currency):
    assert parse_money(text) == (None, currency)


def test_scanned_pages_are_read_by_both_the_detectors_and_the_expressions():
    blocks = [{"text": "Ngày 15/03/2026. Cọc 1,5 triệu, tổng 1 triệu 500 nghìn đồng và 125.000 đ", "page": 1}]
    artifact = {"parser": "apple", "pages": [{"number": 1, "ocr": True, "codes": [], "data": [
        {"type": "date", "text": "15/03/2026"}, {"type": "money", "text": "125.000 đ"},
        {"type": "money", "text": "1 triệu"},  # a fragment of the compound amount
    ]}]}
    found = quick_data(blocks, artifact)
    assert sorted(m["value"] for m in found["money"]) == [125000, 1500000]
    assert [d["value"] for d in found["dates"]] == ["2026-03-15"]


@pytest.mark.parametrize("text", [
    "a" * 200_000, "1" * 200_000, "1." * 100_000, "1 000" * 40_000, "a." * 100_000 + "@", "a@" + "b." * 100_000,
    "0 " * 100_000, "ngày " + " " * 200_000, "1 triệu " * 20_000, "-" * 100_000 + "1", "(" * 100_000 + "0",
])
def test_a_long_unbroken_input_is_read_quickly(text):
    started = time.perf_counter()
    find_quick(text)
    numbers(text)
    assert time.perf_counter() - started < 5


@pytest.mark.parametrize(("text", "values"), [
    ("Giá 1tr5", [1500000]), ("1,5tr", [1500000]), ("phí 1tr/tháng", [1000000]), ("Cọc 500k", [500000]),
    ("500K một suất", [500000]), ("lương 15tr", [15000000]), ("-500k", [-500000]),
    # Sizes, product codes, other units and counts are no money.
    ("TV 4K", []), ("Màn hình 8K", []), ("điện trở 10k Ω", []), ("10kΩ", []), ("mã A500k", []), ("500k-A", []),
    ("SP-500k", []), ("100k người theo dõi", []), ("500kg gạo", []), ("tốc độ 500k/s", []), ("1tr200", []),
    ("1tr 500k", [None, None]), ("xem 5tr. 12", []),
])
def test_short_vietnamese_amounts(text, values):
    assert [entry["value"] for entry in find_quick(text)["money"]] == values


def test_a_short_amount_counts_as_its_value():
    assert numbers("Cọc 1tr5 và 500k") == {1500000, 500000}


TABLE = "| Mặt hàng | SL | Thành tiền |\n| --- | --- | --- |\n"


@pytest.mark.parametrize(("text", "values"), [
    ("| 10 125 000 đ |", [None]), ("| Tổng đài | 10 125 000 đ |", [None]), ("| Bút | 10 125 000 đ |", [None]), ("| 1 | Bút | 10 125 000 đ |", [None]),
    ("SL: 2 125 000 đ", [None]), ("Số lượng: 2 125 000 đ", [None]),
    # Only one reading is possible, or the other cells of the table settle it.
    ("| 125 000 đ |", [125000]), ("| 10 000 000 đ |", [10000000]), ("| Tổng cộng | 1 250 000 đ |", [1250000]),
    (TABLE + "| Bút | 2 | 1 250 000 đ |", [1250000]), (TABLE + "| Bút |  | 10 125 000 đ |", [None]),
])
def test_a_quantity_is_never_merged_into_a_price(text, values):
    assert [entry["value"] for entry in find_quick(text)["money"]] == values


def test_an_ambiguous_table_cell_is_not_a_known_number():
    assert 10125000 not in numbers("| Bút | 10 125 000 |")
    assert 1250000 in numbers(TABLE + "| Bút | 2 | 1 250 000 |")


@pytest.mark.parametrize(("text", "values"), [
    ("5 triệu 10%", [5000000]), ("lương 10 triệu 13 tháng", [10000000]), ("giá 3 triệu 2 phòng", [3000000]),
    ("thuê 4 triệu 1 căn", [4000000]), ("lãi 2 triệu 12,5 % một năm", [2000000]),
    ("2 triệu 5", [None]), ("2 triệu 5 đồng", [None]), ("2 triệu 5 trăm", [None]),
])
def test_a_percentage_or_count_after_an_amount_is_not_part_of_it(text, values):
    assert [entry["value"] for entry in find_quick(text)["money"]] == values


@pytest.mark.parametrize(("text", "value"), [("50k/kg", 50000), ("30k/ly", 30000), ("15k/cốc", 15000)])
def test_a_short_amount_per_unit_of_goods(text, value):
    assert [m["value"] for m in find_quick(f"Giá {text}")["money"]] == [value]
