import io
import threading
import time
import traceback

import httpx
import pytest
from apple_fixtures import SCAN, TYPED, FakeSwiftML, note, pdf, png, tiff, tiff_directories
from PIL import Image, TiffImagePlugin

from memory_lab.documents.parsers import apple
from memory_lab.documents.parsers.apple import AppleParser, is_scanned_pdf, redact_payload
from memory_lab.providers.swift_ml import SwiftMLError


def parse(tmp_path, content, fake, name="scan.png", **options):
    path = tmp_path / name
    path.write_bytes(content)
    return AppleParser(fake.client(**options)).parse(path)


def paragraph(identity, text, y=0.1):
    return note(identity, "paragraph", text, at=(0.1, y, 0.5, 0.05))


def cell(identity, text, row, column, **spans):
    return note(identity, "cell", text, parent="t", row=row, column=column,
                rowSpan=spans.get("rows", 1), columnSpan=spans.get("columns", 1))


INVOICE = [
    note("title", "title", "Hoá đơn", at=(0.1, 0.05, 0.5, 0.05)),
    paragraph("p0", "Hoá đơn", 0.05),
    paragraph("p1", "Cửa hàng mẫu", 0.12),
    paragraph("p2", "Gạo", 0.42),
    paragraph("p3", "Cảm ơn quý khách", 0.8),
    note("t", "table", kind="box", at=(0.1, 0.3, 0.8, 0.3)),
    cell("c0", "Hàng", 0, 0),
    cell("c1", "Giá | VND", 0, 1),
    cell("c2", "Tổng", 0, 2),
    cell("c3", "Gạo\nST25", 1, 0, columns=2),
    cell("c4", "", 1, 2),
    note("l", "list", kind="box", at=(0.1, 0.65, 0.8, 0.1)),
    note("i0", "item", "Đổi trả trong 7 ngày", parent="l"),
    note("i1", "item", "- Giữ hoá đơn", parent="l"),
    paragraph("p4", "Giữ hoá đơn", 0.68),
    note("d0", "data:money", "25.000 đ"),
    note("d1", "data:date", "01/02/2026"),
    note("q", "qr", "from-documents", kind="box", at=(0, 0, 0.1, 0.1)),
]


def test_image_blocks_tables_lists_codes_and_artifact(tmp_path):
    fake = FakeSwiftML(
        documents=INVOICE,
        barcodes=[note("b", "qr", "https://example.test/x", kind="box", at=(0.5, 0.5, 0.25, 0.25))],
    )
    parsed = parse(tmp_path, png(), fake)

    assert [(b.type, b.text) for b in parsed.blocks] == [
        ("title", "Hoá đơn"),
        ("text", "Cửa hàng mẫu"),
        ("table", "| Hàng | Giá \\| VND | Tổng |\n| --- | --- | --- |\n| Gạo<br>ST25 |  |  |"),
        ("list", "- Đổi trả trong 7 ngày\n- Giữ hoá đơn"),
        ("text", "Cảm ơn quý khách"),
        ("barcode", "Mã qr: https://example.test/x"),
    ]
    assert len({b.id for b in parsed.blocks}) == len(parsed.blocks)
    assert all(b.page == 1 and b.heading_hierarchy == ["Hoá đơn"] for b in parsed.blocks)
    # Docling's BoundingBox fields, in pixels of the upright image from its top left corner.
    assert parsed.blocks[-1].bbox == {"l": 100.0, "t": 50.0, "r": 150.0, "b": 75.0, "coord_origin": "TOPLEFT"}
    assert parsed.artifact == {"parser": "apple", "pages": [{
        "number": 1, "ocr": True, "width": 200, "height": 100,
        "data": [{"type": "money", "text": "25.000 đ"}, {"type": "date", "text": "01/02/2026"}],
        "codes": [{"symbology": "qr", "payload": "https://example.test/x"}],
        "labels": [],
    }]}
    assert not fake.calls("classify")
    assert fake.calls("documents")[0].url.params["languages"] == "vi-VT,en-US"


def test_a_table_or_list_without_content_keeps_the_paragraphs_under_it(tmp_path):
    fake = FakeSwiftML(documents=[
        note("t", "table", kind="box", at=(0, 0, 1, 1)),
        note("l", "list", kind="box", at=(0, 0, 1, 1)),
        paragraph("p", "Vẫn còn đây"),
    ])
    assert [b.text for b in parse(tmp_path, png(), fake).blocks] == ["Vẫn còn đây"]


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ("otpauth://totp/a?secret=ABC", "otpauth://[đã che]"),
        ("OTPAuth-Migration://offline?data=ABC", "OTPAuth-Migration://[đã che]"),
        ("WIFI:T:WPA;S:nha;P:mat\\;khau;;", "WIFI:T:WPA;S:nha;P:[đã che];;"),
        ("wifi:p:abc\\\\;S:nha;;", "wifi:p:[đã che];S:nha;;"),
        ('WIFI:S:nha;P:"ab;cd";;', "WIFI:S:nha;P:[đã che];;"),
        ('WIFI:S:my"net;P:x"y;;', 'WIFI:S:my"net;P:[đã che];;'),
        ("WIFI:S:a\\;P:khong phai;P:that", "WIFI:S:a\\;P:khong phai;P:[đã che]"),
        ("WIFI:T:nopass;S:khach;P:;;", "WIFI:T:nopass;S:khach;P:;;"),
        ("https://example.test/?p=1;P:2", "https://example.test/?p=1;P:2"),
    ],
)
def test_secrets_in_code_payloads_are_redacted(payload, expected):
    assert redact_payload(payload) == expected


def test_secrets_reach_neither_blocks_nor_artifact(tmp_path):
    fake = FakeSwiftML(
        documents=[note("d", "data:url", "otpauth://totp/a?secret=HIDEME")],
        barcodes=[note("b", "qr", "otpauth://totp/a?secret=HIDEME", kind="box")],
    )
    assert "HIDEME" not in parse(tmp_path, png(), fake).model_dump_json()


def test_image_without_text_or_code_gets_labels(tmp_path):
    fake = FakeSwiftML(classify=[note(name, name, kind="label") for name in ("dog", "grass", "sky")])
    parsed = parse(tmp_path, png(), fake)
    assert [b.text for b in parsed.blocks] == ["Nhãn ảnh: dog, grass, sky"]
    assert parsed.artifact["pages"][0]["labels"] == ["dog", "grass", "sky"]

    parsed = parse(tmp_path, png(), FakeSwiftML())
    assert [b.text for b in parsed.blocks] == ["Ảnh không nhận diện được nội dung"]


def test_a_response_without_annotations_is_an_error(tmp_path):
    fake = FakeSwiftML(documents=lambda _: httpx.Response(200, json={"success": True, "data": {}}))
    with pytest.raises(SwiftMLError, match="annotations"):
        parse(tmp_path, png(), fake)


def test_mixed_pdf_reads_text_pages_locally_and_scans_in_order(tmp_path):
    fake = FakeSwiftML(documents=[note("p", "paragraph", "Chữ trong bản scan", at=(0.5, 0.5, 0.5, 0.5))])
    parsed = parse(tmp_path, pdf(TYPED, SCAN, TYPED), fake, name="mixed.pdf")

    assert [(b.page, b.text) for b in parsed.blocks] == [
        (1, "This page has a real text layer."), (2, "Chữ trong bản scan"),
        (3, "This page has a real text layer."),
    ]
    assert len(fake.calls("documents")) == len(fake.calls("barcodes")) == 1
    pages = parsed.artifact["pages"]
    assert [(p["number"], p["ocr"], p["width"], p["height"]) for p in pages] == [
        (1, False, 200, 300), (2, True, 200, 300), (3, False, 200, 300),
    ]
    # Rendered at 200 dpi, while boxes are in points of the page.
    assert Image.open(io.BytesIO(fake.calls("documents")[0].content)).size == (556, 834)
    assert parsed.blocks[1].bbox == {"l": 100.0, "t": 150.0, "r": 200.0, "b": 300.0, "coord_origin": "TOPLEFT"}


def test_a_scan_with_a_few_stray_characters_is_still_read_by_ocr(tmp_path):
    content = pdf({"image": True, "text": ["p. 12"]})
    parsed = parse(tmp_path, content, FakeSwiftML(documents=[paragraph("p", "Nội dung thật")]), name="a.pdf")
    assert [b.text for b in parsed.blocks] == ["Nội dung thật"]
    assert parsed.artifact["pages"][0]["ocr"] is True
    assert is_scanned_pdf(tmp_path / "a.pdf")


def test_a_blank_page_needs_no_ocr(tmp_path):
    fake = FakeSwiftML()
    parsed = parse(tmp_path, pdf(TYPED, {}), fake, name="a.pdf")
    assert [b.page for b in parsed.blocks] == [1]
    assert [p["ocr"] for p in parsed.artifact["pages"]] == [False, False]
    assert not fake.requests
    assert not is_scanned_pdf(tmp_path / "a.pdf")


def test_a_rotated_page_is_rendered_and_measured_as_displayed(tmp_path):
    fake = FakeSwiftML(documents=[paragraph("p", "xoay")])
    parsed = parse(tmp_path, pdf({"image": True, "rotation": 90}), fake, name="a.pdf")
    assert Image.open(io.BytesIO(fake.calls("documents")[0].content)).size == (834, 556)
    assert (parsed.artifact["pages"][0]["width"], parsed.artifact["pages"][0]["height"]) == (300, 200)


def test_a_huge_page_is_rendered_at_most_6000_pixels_long(tmp_path):
    fake = FakeSwiftML(documents=[paragraph("p", "to")])
    parse(tmp_path, pdf({"image": True, "size": (7001, 500)}), fake, name="a.pdf")
    assert Image.open(io.BytesIO(fake.calls("documents")[0].content)).width == 6000


def test_pages_are_read_in_parallel_up_to_the_limit_and_kept_in_order(tmp_path):
    lock = threading.Lock()
    running = [0, 0]  # now, most at once

    def documents(request):
        width = Image.open(io.BytesIO(request.content)).width
        with lock:
            running[0] += 1
            running[1] = max(running)
        time.sleep(0.2 if width < 500 else 0.02)  # the first page finishes last
        with lock:
            running[0] -= 1
        return [paragraph("p", f"rộng {width}")]

    sizes = [(100, 200), (200, 200), (300, 200), (400, 200), (500, 200)]
    content = pdf(*({"image": True, "size": size} for size in sizes))
    parsed = parse(tmp_path, content, FakeSwiftML(documents=documents), name="a.pdf", max_parallel=3)
    assert [b.text for b in parsed.blocks] == [f"rộng {w}" for w in (278, 556, 834, 1112, 1389)]
    assert [b.page for b in parsed.blocks] == [1, 2, 3, 4, 5]
    assert running[1] == 3


def test_a_failed_page_fails_the_file_and_is_named(tmp_path):
    def documents(request):
        if Image.open(io.BytesIO(request.content)).width > 500:
            return httpx.Response(503, json={"success": False, "error": {"code": "busy"}})
        return [paragraph("p", "ổn")]

    content = pdf({"image": True, "size": (100, 100)}, {"image": True, "size": (200, 200)})
    with pytest.raises(SwiftMLError, match=r"^Trang 2: swift-ml trả về HTTP 503 \(busy\)"):
        parse(tmp_path, content, FakeSwiftML(documents=documents), name="a.pdf")


def test_the_pdfium_lock_is_free_during_requests(tmp_path):
    def documents(_request):
        assert apple.PDFIUM_LOCK.acquire(blocking=False)
        apple.PDFIUM_LOCK.release()
        return [paragraph("p", "ổn")]

    parse(tmp_path, pdf(SCAN), FakeSwiftML(documents=documents), name="a.pdf")


def test_unreadable_files(tmp_path):
    with pytest.raises(ValueError, match="mã hoá hoặc hỏng"):
        parse(tmp_path, b"%PDF-1.4 damaged", FakeSwiftML(), name="a.pdf")
    assert not is_scanned_pdf(tmp_path / "a.pdf")
    with pytest.raises(ValueError, match="chỉ đọc ảnh và PDF.*chọn trình đọc .auto."):
        parse(tmp_path, b"just text", FakeSwiftML(), name="a.txt")


def test_the_version_follows_the_languages(tmp_path):
    fake = FakeSwiftML()
    assert AppleParser(fake.client()).version != AppleParser(fake.client(languages="ja-JP")).version


# --- Shapes measured on the live server -----------------------------------------------------------

ZERO = (0, 0, 0, 0)


def line(identity, text, x, y, width, height):
    return note(identity, "paragraph", text, at=(x, y, width, height))


def table_cell(identity, text, row, column, at):
    return note(identity, "cell", text, at=at, parent="t", row=row, column=column, rowSpan=1, columnSpan=1)


def live_invoice():
    """An invented invoice as the server returns it: the empty cell has a zero box, which stretches the
    table's own box to the top left corner of the page."""
    cells = [
        ("Mặt hàng", 0, 0, (0.088, 0.217, 0.106, 0.019)),
        ("Thành tiền", 0, 1, (0.638, 0.216, 0.118, 0.020)),
        ("Vở kẻ ngang", 1, 0, (0.088, 0.296, 0.139, 0.021)),
        ("", 1, 1, ZERO),
    ]
    return [
        note("title", "title", "HÓA ĐƠN BÁN HÀNG", at=ZERO),
        line("p0", "HÓA ĐƠN BÁN HÀNG", 0.082, 0.044, 0.453, 0.031),
        line("p1", "Ngày 15/03/2026. Khách hàng: Trần Thị Mẫu.", 0.076, 0.102, 0.765, 0.023),
        line("p2", "Điện thoại: 024 1234 5678.", 0.076, 0.121, 0.585, 0.021),
        *(line(f"c{i}p", text, *at) for i, (text, _, _, at) in enumerate(cells) if text),
        line("p3", "Ghi chú: đổi trả trong 7 ngày.", 0.079, 0.41, 0.756, 0.023),
        note("t", "table", kind="box", at=(0, 0, 0.756, 0.357)),
        *(table_cell(f"c{i}", *cell) for i, cell in enumerate(cells)),
    ]


def test_text_above_a_table_stretched_by_an_empty_cell_is_kept(tmp_path):
    parsed = parse(tmp_path, png(1000, 1000), FakeSwiftML(documents=live_invoice()))
    assert [b.text for b in parsed.blocks] == [
        "HÓA ĐƠN BÁN HÀNG",
        "Ngày 15/03/2026. Khách hàng: Trần Thị Mẫu.",
        "Điện thoại: 024 1234 5678.",
        "| Mặt hàng | Thành tiền |\n| --- | --- |\n| Vở kẻ ngang |  |",
        "Ghi chú: đổi trả trong 7 ngày.",
    ]
    title, table = parsed.blocks[0], parsed.blocks[3]
    assert (title.bbox["l"], title.bbox["t"], title.bbox["b"]) == (82.0, 44.0, 75.0)
    assert (table.bbox["l"], table.bbox["t"], table.bbox["r"], table.bbox["b"]) == (88.0, 216.0, 756.0, 317.0)


def test_only_text_the_table_or_list_holds_is_dropped_under_it(tmp_path):
    inside = (0.1, 0.5, 0.2, 0.02)
    fake = FakeSwiftML(documents=[
        line("a", "Gạo  tám", *inside),
        line("b", "Gạo tám", *inside),  # one cell, so the second stays
        line("c", "Ghi chú trong khung bảng", *inside),
        line("d", "1", *inside),  # part of "10", not a word of it
        line("e", "loại một", *inside),
        line("f", "mục lồng bên trong", 0.1, 0.8, 0.2, 0.02),
        note("t", "table", kind="box", at=(0, 0.4, 1, 0.2)),
        table_cell("c0", "Gạo\ntám", 0, 0, (0, 0.4, 1, 0.2)),
        table_cell("c1", "10 kg loại một", 0, 1, (0, 0.4, 1, 0.2)),
        note("l", "list", kind="box", at=(0, 0.7, 1, 0.2)),
        note("i", "item", "mục ngoài", parent="l"),
    ])
    assert [b.text for b in parse(tmp_path, png(), fake).blocks] == [
        "| Gạo<br>tám | 10 kg loại một |\n| --- | --- |",
        "Gạo tám", "Ghi chú trong khung bảng", "1",
        "- mục ngoài", "mục lồng bên trong",
    ]


def test_a_list_inside_a_table_is_kept_unless_the_cells_hold_its_items(tmp_path):
    table = [
        note("t", "table", kind="box", at=(0, 0, 1, 1)),
        table_cell("c", "một hai", 0, 0, (0, 0, 1, 1)),
        note("l", "list", kind="box", at=(0.1, 0.1, 0.5, 0.5)),
    ]
    held = FakeSwiftML(documents=[*table, note("i", "item", "hai", parent="l")])
    assert [b.type for b in parse(tmp_path, png(), held).blocks] == ["table"]
    other = FakeSwiftML(documents=[*table, note("i", "item", "ba", parent="l")])
    assert [b.type for b in parse(tmp_path, png(), other).blocks] == ["table", "list"]


def test_no_block_stores_a_zero_size_box_or_is_ordered_by_one(tmp_path):
    fake = FakeSwiftML(
        documents=[
            note("title", "title", "Tiêu đề", at=ZERO),
            line("p", "không có vị trí", *ZERO),
            line("q", "dưới bảng", 0.1, 0.9, 0.2, 0.02),
            note("t", "table", kind="box", at=(0, 0, 1, 1)),
            table_cell("c", "ô", 0, 0, (0.1, 0.5, 0.2, 0.02)),
        ],
        barcodes=[note("b", "qr", "mã", kind="box", at=ZERO)],
    )
    blocks = parse(tmp_path, png(), fake).blocks
    assert [b.text for b in blocks] == ["Tiêu đề", "không có vị trí", "| ô |\n| --- |", "dưới bảng", "Mã qr: mã"]
    assert [b.bbox is None for b in blocks] == [True, True, False, False, True]


def test_cells_without_a_position_or_sharing_one_keep_all_their_text(tmp_path):
    fake = FakeSwiftML(documents=[
        note("t", "table", kind="box"),
        note("a", "cell", "một", parent="t"),
        note("b", "cell", "hai", parent="t"),
        note("c", "cell", "ba", parent="t", row=1, column=0, rowSpan=0, columnSpan=0),
        note("d", "cell", "bốn", parent="t", row=1, column=0),
    ])
    assert parse(tmp_path, png(), fake).blocks[0].text == "| một<br>hai |\n| --- |\n| ba<br>bốn |"


def test_a_second_title_is_kept_as_text(tmp_path):
    fake = FakeSwiftML(documents=[note("a", "title", "Phần một"), note("b", "title", "Phần hai")])
    assert [(b.type, b.text) for b in parse(tmp_path, png(), fake).blocks] == [
        ("title", "Phần một"), ("text", "Phần hai"),
    ]


@pytest.mark.parametrize(
    "payload",
    [
        "WIFI:S:nha;P:pa;ss",
        'WIFI:S:nha;P:"sec;ret',
        "WIFI: P:secret",
        "WIFI:S:nha;\nP:secret",
        "\ufeffWIFI:S:nha;P:secret;;",
        "WIFI:S:nha; p :secret",
        "WIFI:S:nha;K:secret;;",
        'WIFI:S:"nha;T:WPA;P:secret";;',
        "WIFI:P:;secret",
        "\ufeff otpauth://totp/a?secret=ABC",
    ],
)
def test_redaction_fails_closed(payload):
    redacted = redact_payload(payload)
    for secret in ("secret", "ss", "ret", "ABC"):
        assert secret not in redacted.replace("?secret", "")


def test_redaction_keeps_the_fields_after_a_password():
    assert redact_payload("WIFI:P:pa;ss;S:nha;H:true;;") == "WIFI:P:[đã che];[đã che];S:nha;H:true;;"


@pytest.mark.parametrize(
    "answers",
    [
        {"documents": [{"id": "p", "kind": "text", "label": "paragraph", "text": "a", "box": {"y": 0.1}},
                       {"id": "t", "kind": "box", "label": "table", "box": {"x": 0, "y": 0, "width": 1, "height": 1}},
                       {"id": "c", "parentId": "t", "kind": "text", "text": "a"}]},
        {"documents": [note("p", "paragraph", 5)]},
        {"documents": [note("t", "table", kind="box"), note("c", "cell", "a", parent="t", row="x")]},
        {"barcodes": [note("b", "qr", 5, kind="box")]},
        {"documents": ["not an object"]},
    ],
)
def test_a_malformed_annotation_is_a_provider_error_naming_the_page(tmp_path, answers):
    with pytest.raises(SwiftMLError, match=r"^Trang 1: swift-ml trả về annotations"):
        parse(tmp_path, png(), FakeSwiftML(**answers))
    with pytest.raises(SwiftMLError, match=r"^Trang 2: swift-ml trả về annotations"):
        parse(tmp_path, pdf(TYPED, SCAN), FakeSwiftML(**answers), name="a.pdf")


@pytest.mark.parametrize("prefix", [b"junk\n", b"\x00\x00junk"])
def test_a_pdf_with_bytes_before_its_header_is_read(tmp_path, prefix):
    parsed = parse(tmp_path, prefix + pdf(SCAN), FakeSwiftML(documents=[line("p", "ổn", 0, 0, 1, 1)]), name="a.pdf")
    assert is_scanned_pdf(tmp_path / "a.pdf")
    assert [b.text for b in parsed.blocks] == ["ổn"]


def test_a_list_is_skipped_only_when_a_table_holds_each_item_as_whole_words(tmp_path):
    def blocks(cell_text, *items):
        fake = FakeSwiftML(documents=[
            note("t", "table", kind="box", at=(0, 0, 1, 1)),
            table_cell("c", cell_text, 0, 0, (0, 0, 1, 1)),
            note("l", "list", kind="box", at=(0.1, 0.1, 0.5, 0.5)),
            *(note(f"i{n}", "item", text, parent="l") for n, text in enumerate(items)),
        ])
        return [b.type for b in parse(tmp_path, png(), fake).blocks]

    assert blocks("Tổng 125 bao", "12", "ba") == ["table", "list"]
    assert blocks("ba", "ba", "ba") == ["table", "list"]
    assert blocks("ba và ba", "ba", "ba") == ["table"]


def test_a_list_overlapping_another_list_is_kept(tmp_path):
    fake = FakeSwiftML(documents=[
        note("a", "list", kind="box", at=(0, 0, 1, 1)),
        note("i", "item", "Táo đỏ", parent="a"),
        note("b", "list", kind="box", at=(0.1, 0.1, 0.5, 0.5)),
        note("j", "item", "Táo", parent="b"),
    ])
    assert [b.text for b in parse(tmp_path, png(), fake).blocks] == ["- Táo đỏ", "- Táo"]


def test_an_unknown_token_after_a_password_stays_hidden_past_known_fields():
    assert redact_payload("WIFI:P:pa;H:x;rest") == "WIFI:P:[đã che];H:x;[đã che]"


@pytest.mark.parametrize(
    ("cell_text", "paragraph_text", "kept"),
    [
        ("1.500", "500", True), ("1.500", "1", True), ("2,75", "75", True), ("2,75", "2", True),
        ("giá 500.", "500", False), ("1.500 đ", "1.500", False), ("loại A,5 cái", "5", False),
    ],
)
def test_digits_of_a_formatted_number_are_not_a_word_of_their_own(tmp_path, cell_text, paragraph_text, kept):
    at = (0.1, 0.5, 0.2, 0.02)
    fake = FakeSwiftML(documents=[
        line("p", paragraph_text, *at),
        note("t", "table", kind="box"),
        table_cell("c", cell_text, 0, 0, at),
    ])
    assert (paragraph_text in [b.text for b in parse(tmp_path, png(), fake).blocks]) is kept


# --- Scans with a little text of their own ---------------------------------------------------------

STAMP = ["Signed by A. Nguyen, 2026-03-15", "Scanned with a free scanner app"]
TYPED_PAGE = ["This is a typed page with plenty of its own text."] * 5


@pytest.mark.parametrize("form", [False, True])
def test_a_full_page_scan_with_a_stamp_is_read_by_ocr(tmp_path, form):
    content = pdf({"image": True, "form": form, "size": (600, 800), "text": STAMP})
    parsed = parse(tmp_path, content, FakeSwiftML(documents=[paragraph("p", "Toàn bộ hợp đồng")]), name="a.pdf")
    assert [b.text for b in parsed.blocks] == ["Toàn bộ hợp đồng"]
    assert is_scanned_pdf(tmp_path / "a.pdf")


def test_stamped_and_plain_scans_are_both_read_by_ocr(tmp_path):
    fake = FakeSwiftML(documents=[paragraph("p", "trang quét")])
    stamped = {"image": 0.75, "size": (600, 800), "text": STAMP}
    parsed = parse(tmp_path, pdf(stamped, SCAN), fake, name="a.pdf")
    assert [(p["number"], p["ocr"]) for p in parsed.artifact["pages"]] == [(1, True), (2, True)]


@pytest.mark.parametrize(
    "page",
    [
        {"image": True, "size": (600, 800), "text": TYPED_PAGE},  # 200 characters or more
        {"image": 0.6, "size": (600, 800), "text": STAMP},  # the picture leaves room for more
    ],
)
def test_a_typed_page_with_a_picture_keeps_its_text_layer(tmp_path, page):
    fake = FakeSwiftML()
    parsed = parse(tmp_path, pdf(page), fake, name="a.pdf")
    assert parsed.artifact["pages"][0]["ocr"] is False
    assert not fake.requests
    assert not is_scanned_pdf(tmp_path / "a.pdf")


# --- Multi-page TIFF (the server reads only the first page of a file) ------------------------------


def by_width(request):
    return [paragraph("p", f"rộng {Image.open(io.BytesIO(request.content)).width}")]


def test_every_frame_of_a_tiff_is_a_page(tmp_path):
    lock = threading.Lock()
    running = [0, 0]  # now, most at once

    def documents(request):
        with lock:
            running[0] += 1
            running[1] = max(running)
        width = Image.open(io.BytesIO(request.content)).width
        time.sleep(0.1 if width == 100 else 0.02)  # the first page finishes last
        with lock:
            running[0] -= 1
        return by_width(request)

    fake = FakeSwiftML(documents=documents)
    widths = [100, 200, 300, 400, 500]
    content = tiff(*((w, 50) for w in widths), compression="tiff_deflate")
    parsed = parse(tmp_path, content, fake, name="a.tif", max_parallel=2)
    assert [(b.page, b.text) for b in parsed.blocks] == [(n, f"rộng {w}") for n, w in enumerate(widths, start=1)]
    assert [(p["number"], p["width"], p["height"]) for p in parsed.artifact["pages"]] == [
        (n, w, 50) for n, w in enumerate(widths, start=1)
    ]
    assert len({b.id for b in parsed.blocks}) == 5
    assert running[1] == 2
    assert all(Image.open(io.BytesIO(r.content)).format == "PNG" for r in fake.calls("documents"))


def test_a_tiff_over_20_mb_is_read_frame_by_frame(tmp_path):
    content = tiff((5000, 4400), (4400, 5000))
    assert len(content) > 40 * 1024 * 1024
    parsed = parse(tmp_path, content, FakeSwiftML(documents=by_width), name="a.tif")
    assert [(b.page, b.text) for b in parsed.blocks] == [(1, "rộng 5000"), (2, "rộng 4400")]


def test_a_failing_tiff_frame_names_its_page(tmp_path, monkeypatch):
    def documents(request):
        if Image.open(io.BytesIO(request.content)).width == 200:
            return httpx.Response(503)
        return by_width(request)

    with pytest.raises(SwiftMLError, match="^Trang 2: swift-ml trả về HTTP 503"):
        parse(tmp_path, tiff((100, 50), (200, 50)), FakeSwiftML(documents=documents), name="a.tif")
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 6000)
    with pytest.raises(ValueError, match="^Trang 2: Ảnh có quá nhiều điểm ảnh"):
        parse(tmp_path, tiff((100, 50), (200, 50)), FakeSwiftML(documents=by_width), name="a.tif")


def test_a_malformed_annotation_leaves_no_document_text_in_the_traceback(tmp_path):
    fake = FakeSwiftML(documents=[
        note("t", "table", kind="box"), note("c", "cell", "a", parent="t", row="BI-MAT-42"),
    ])
    with pytest.raises(SwiftMLError) as caught:
        parse(tmp_path, png(), fake)
    assert "BI-MAT-42" not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("compression", [None, "tiff_deflate"])
@pytest.mark.parametrize(("orientation", "turn"), [(6, Image.Transpose.ROTATE_270), (8, Image.Transpose.ROTATE_90)])
def test_turned_tiff_pages_arrive_upright(tmp_path, orientation, turn, compression):
    stored = Image.new("L", (300, 100), 255)
    stored.paste(0, (0, 0, 60, 20))  # one corner, to tell the turns apart
    buffer = io.BytesIO()
    stored.save(
        buffer, "TIFF", save_all=True, append_images=[stored], compression=compression, tiffinfo={274: orientation}
    )
    fake = FakeSwiftML(documents=[paragraph("p", "trang")])
    parsed = parse(tmp_path, buffer.getvalue(), fake, name="a.tif")
    assert [(p["width"], p["height"]) for p in parsed.artifact["pages"]] == [(100, 300)] * 2
    for request in fake.calls("documents"):
        sent = Image.open(io.BytesIO(request.content))
        assert sent.size == (100, 300)
        assert sent.convert("L").tobytes() == stored.transpose(turn).tobytes()


def test_a_tiff_of_more_than_500_pages_is_refused_before_any_request(tmp_path, monkeypatch):
    known = TiffImagePlugin.TiffImageFile.n_frames.fget

    def counted(image):
        assert image._n_frames is not None, "n_frames walks the whole file"
        return known(image)

    monkeypatch.setattr(TiffImagePlugin.TiffImageFile, "n_frames", property(counted))
    fake = FakeSwiftML()
    with pytest.raises(ValueError, match="^Tệp TIFF có hơn 500 trang"):
        parse(tmp_path, tiff(*[(4, 4)] * 501), fake, name="a.tif")
    assert not fake.requests
    assert len(parse(tmp_path, tiff(*[(4, 4)] * 500), fake, name="b.tif").artifact["pages"]) == 500


@pytest.mark.parametrize(
    ("directories", "widths"),
    [
        ([((100, 50), None), ((20, 10), 1), ((200, 50), 2), ((20, 10), 3)], [100, 200]),
        ([((20, 10), 1), ((100, 50), 0)], [100]),  # the file as a whole would be read as its thumbnail
        ([((100, 50), 1), ((200, 50), 1)], [100, 200]),  # never skip all of them
    ],
)
def test_reduced_copies_in_a_tiff_are_not_pages(tmp_path, directories, widths):
    parsed = parse(tmp_path, tiff_directories(*directories), FakeSwiftML(documents=by_width), name="a.tif")
    assert [(b.page, b.text) for b in parsed.blocks] == [(n, f"rộng {w}") for n, w in enumerate(widths, start=1)]


def test_thumbnails_do_not_count_toward_the_page_cap(tmp_path):
    content = tiff_directories(*[((4, 4), None), ((2, 2), 1)] * 300)
    assert len(parse(tmp_path, content, FakeSwiftML(), name="a.tif").artifact["pages"]) == 300
