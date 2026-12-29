import io
import threading
import time

import httpx
import pytest
from apple_fixtures import SCAN, TYPED, FakeSwiftML, note, pdf, png
from PIL import Image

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
    with pytest.raises(ValueError, match="chỉ đọc ảnh và PDF"):
        parse(tmp_path, b"just text", FakeSwiftML(), name="a.txt")


def test_the_version_follows_the_languages(tmp_path):
    fake = FakeSwiftML()
    assert AppleParser(fake.client()).version != AppleParser(fake.client(languages="ja-JP")).version
