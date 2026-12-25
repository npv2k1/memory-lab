import gzip
import io
import tarfile
import zipfile

import httpx
import pytest

from memory_lab.drive import preview as preview_module
from memory_lab.drive.archive import ArchiveError, iter_zip_files
from memory_lab.drive.diff import diff_text
from memory_lab.drive.preview import build_preview
from memory_lab.drive.transcribe import TranscriptionClient, TranscriptionError
from memory_lab.observability import action_log


def preview(tmp_path, filename, data, *, kind="other", mime="application/octet-stream", blocks=None):
    path = tmp_path / "raw"
    path.write_bytes(data)
    return build_preview(path, filename=filename, mime_type=mime, kind=kind, blocks=blocks)


def make_zip(entries, compression=zipfile.ZIP_DEFLATED):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buffer.getvalue()


def patch_entry_headers(data, offset_local, offset_central, value, width):
    """Overwrite the same header field in the local and central records of a one-entry zip."""
    patched = bytearray(data)
    patched[offset_local:offset_local + width] = value.to_bytes(width, "little")
    central = data.index(b"PK\x01\x02") + offset_central
    patched[central:central + width] = value.to_bytes(width, "little")
    return bytes(patched)


# --- text ---


@pytest.mark.parametrize(
    "data",
    [
        "Chính sách nghỉ phép\nDòng hai".encode("utf-8-sig"),
        "Chính sách nghỉ phép\nDòng hai".encode("utf-16"),
        # cp1258 writes the tone marks as combining characters.
        "Chi\u0301nh sa\u0301ch nghi\u0309 phe\u0301p\nDo\u0300ng hai".encode("cp1258"),
    ],
)
def test_text_encodings(tmp_path, data):
    result = preview(tmp_path, "a.txt", data, kind="document", mime="text/plain")
    assert result["type"] == "text"
    assert result["text"] == "Chính sách nghỉ phép\nDòng hai"
    assert result["line_count"] == 2 and not result["truncated"] and not result["markdown"]


def test_text_truncation_counts_every_line_and_never_splits_a_character(tmp_path):
    line = "đường dẫn\n"
    data = (line * 60_000).encode()
    result = preview(tmp_path, "notes.MD", data, kind="document", mime="text/markdown")
    assert result["truncated"] and result["markdown"] and result["language"] is None
    assert result["line_count"] == 60_000
    assert len(result["text"].encode()) <= 512 * 1024 and "\ufffd" not in result["text"]


@pytest.mark.parametrize(
    ("filename", "language"),
    [("a.json", "json"), ("a.yml", "yaml"), ("a.cpp", "cpp"), ("a.sh", "sh"), ("Dockerfile", "dockerfile"), ("a.log", None)],
)
def test_text_language(tmp_path, filename, language):
    assert preview(tmp_path, filename, b"x = 1\n", kind="code")["language"] == language


def test_binary_and_media_files(tmp_path):
    assert preview(tmp_path, "a.bin", b"\x00\x01\x02" * 100) == {"type": "none", "reason": preview_module.NO_PREVIEW}
    assert preview(tmp_path, "a.pdf", b"%PDF-1.7", mime="application/pdf") == {"type": "pdf"}
    assert preview(tmp_path, "a.pdf", b"\x00junk")["type"] == "none"
    assert preview(tmp_path, "a.png", b"\x89PNG\x00", kind="image") == {"type": "image"}
    assert preview(tmp_path, "a.heic", b"\x00", kind="image")["type"] == "none"
    assert preview(tmp_path, "a.mp4", b"\x00", kind="video") == {"type": "video"}
    assert preview(tmp_path, "a.m4a", b"\x00", kind="audio") == {"type": "audio"}
    assert preview(tmp_path, "a.fig", b"\x00", kind="design")["reason"] == preview_module.DESIGN_REASON
    svg = preview(tmp_path, "a.svg", b"<svg onload='x()'/>", kind="image", mime="image/svg+xml")
    assert svg["type"] == "text" and svg["language"] == "xml"


def test_docx_blocks(tmp_path):
    blocks = [{"id": "1", "type": "title", "text": "Tiêu đề", "page": 1}]
    result = preview(tmp_path, "a.docx", b"PK", kind="document", blocks=blocks)
    assert result == {"type": "blocks", "blocks": [{"type": "title", "text": "Tiêu đề"}]}
    assert preview(tmp_path, "a.docx", b"PK", kind="document")["type"] == "none"


# --- sheets ---


def test_csv_sniffs_the_delimiter_and_caps_rows_and_columns(tmp_path):
    wide = ";".join(f"c{i}" for i in range(60))
    data = f"{wide}\n" + "a;b;\"x;y\"\n" * 300
    result = preview(tmp_path, "data.CSV", data.encode(), kind="sheet", mime="text/plain")
    sheet = result["sheets"][0]
    assert result["type"] == "sheet" and result["truncated"]
    assert (sheet["row_count"], sheet["column_count"]) == (301, 60)
    assert len(sheet["rows"]) == 200 and len(sheet["rows"][0]) == 50
    assert sheet["rows"][1][:4] == ["a", "b", "x;y", ""]


def test_csv_with_one_column_and_tsv(tmp_path):
    assert preview(tmp_path, "a.csv", b"name\nan\n", kind="sheet")["sheets"][0]["rows"] == [["name"], ["an"]]
    result = preview(tmp_path, "a.tsv", "tên\tsố, lượng\n".encode(), kind="sheet")
    assert result["sheets"][0]["rows"] == [["tên", "số, lượng"]] and not result["truncated"]


MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def make_xlsx(sheets, *, shared=(), styles="", extra_workbook=""):
    """``sheets``: [(name, sheetData inner XML)]; listed in workbook order, stored under reversed part numbers."""
    parts = {}
    entries, rels = [], []
    for index, (name, rows) in enumerate(sheets):
        number = len(sheets) - index
        entries.append(f'<sheet name="{name}" sheetId="{index + 1}" r:id="rId{number}"/>')
        rels.append(f'<Relationship Id="rId{number}" Type="{REL}/worksheet" Target="worksheets/sheet{number}.xml"/>')
        parts[f"xl/worksheets/sheet{number}.xml"] = f'<worksheet xmlns="{MAIN}"><sheetData>{rows}</sheetData></worksheet>'
    parts["xl/workbook.xml"] = (
        f'<workbook xmlns="{MAIN}" xmlns:r="{REL}">{extra_workbook}<sheets>{"".join(entries)}</sheets></workbook>'
    )
    parts["xl/_rels/workbook.xml.rels"] = f'<Relationships xmlns="urn:rels">{"".join(rels)}</Relationships>'
    if shared:
        parts["xl/sharedStrings.xml"] = f'<sst xmlns="{MAIN}">{"".join(shared)}</sst>'
    if styles:
        parts["xl/styles.xml"] = f'<styleSheet xmlns="{MAIN}">{styles}</styleSheet>'
    return make_zip(parts.items())


def test_xlsx_cell_types_dates_and_sheet_order(tmp_path):
    styles = (
        '<numFmts><numFmt numFmtId="164" formatCode="dd/mm/yyyy hh:mm"/><numFmt numFmtId="165" formatCode=\'0 "days"\'/></numFmts>'
        '<cellStyleXfs><xf numFmtId="14"/></cellStyleXfs>'
        '<cellXfs><xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="164"/><xf numFmtId="165"/></cellXfs>'
    )
    rows = (
        '<row r="1"><c r="A1" t="s"><v>1</v></c><c r="B1" t="inlineStr"><is><r><t>nối </t></r><r><t>chuỗi</t></r></is></c>'
        '<c r="C1" t="b"><v>1</v></c><c r="D1" t="str"><v>công thức</v></c></row>'
        '<row r="3"><c r="A3"><v>0.30000000000000004</v></c><c r="B3" s="1"><v>45292</v></c>'
        '<c r="C3" s="2"><v>45292.5</v></c><c r="D3" s="3"><v>12</v></c><c r="F3" s="1"/></row>'
    )
    data = make_xlsx(
        [("Doanh thu", rows), ("Trống", "")],
        shared=["<si><t>không dùng</t></si>", "<si><t>Quý một</t><rPh><t>phiên âm</t></rPh></si>"],
        styles=styles,
    )
    result = preview(tmp_path, "a.xlsx", data, kind="sheet", mime="application/zip")
    first, empty = result["sheets"]
    assert [first["name"], empty["name"]] == ["Doanh thu", "Trống"]
    assert (first["row_count"], first["column_count"]) == (3, 4) and not result["truncated"]
    assert first["rows"] == [
        ["Quý một", "nối chuỗi", "TRUE", "công thức"],
        ["", "", "", ""],
        ["0.3", "2024-01-01", "2024-01-01 12:00", "12"],
    ]
    assert empty["rows"] == [] and empty["row_count"] == 0


def test_xlsx_caps_rows_and_sheets(tmp_path):
    rows = "".join(f'<row r="{n}"><c r="A{n}"><v>{n}</v></c></row>' for n in range(1, 251))
    result = preview(tmp_path, "a.xlsx", make_xlsx([(f"s{n}", rows) for n in range(21)]), kind="sheet")
    assert result["truncated"] and len(result["sheets"]) == 20
    assert result["sheets"][0]["row_count"] == 250 and len(result["sheets"][0]["rows"]) == 200


def test_xlsx_stops_at_the_decompression_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(preview_module, "MAX_SHEET_XML_BYTES", 100_000)
    rows = "".join(f'<row r="{n}"><c r="A{n}"><v>{n}</v></c></row>' for n in range(1, 20_000))
    result = preview(tmp_path, "a.xlsx", make_xlsx([("big", rows), ("next", rows)]), kind="sheet")
    assert result["truncated"] and len(result["sheets"]) == 1
    assert result["sheets"][0]["rows"][0] == ["1"] and result["sheets"][0]["row_count"] < 19_999


@pytest.mark.parametrize(
    "data",
    [
        b"not a zip at all",
        make_zip([("xl/nothing.xml", "<a/>")]),
        make_zip([("xl/workbook.xml", "<workbook"), ("xl/_rels/workbook.xml.rels", "<a/>")]),
        make_zip([
            ("xl/workbook.xml", '<!DOCTYPE a [<!ENTITY x "y">]><workbook/>'),
            ("xl/_rels/workbook.xml.rels", "<a/>"),
        ]),
        make_zip([("xl/workbook.xml", "<workbook/>".encode("utf-16")), ("xl/_rels/workbook.xml.rels", "<a/>")]),
        b"\xd0\xcf\x11\xe0" + b"\x00" * 100,  # password-protected workbook
        patch_entry_headers(make_zip([("xl/workbook.xml", "<workbook/>")]), 6, 8, 1, 2),  # encrypted flag
    ],
    ids=["not-zip", "no-workbook", "bad-xml", "dtd", "utf-16", "ole-encrypted", "zip-encrypted"],
)
def test_broken_xlsx_is_reported_not_raised(tmp_path, data):
    result = preview(tmp_path, "a.xlsx", data, kind="sheet")
    assert result["type"] == "none" and result["reason"]


def test_missing_file_is_not_reported_as_damaged(tmp_path):
    with pytest.raises(FileNotFoundError):
        build_preview(tmp_path / "gone", filename="a.xlsx", mime_type="", kind="sheet")


# --- archive listing ---


def test_zip_listing_decodes_names(tmp_path):
    data = make_zip([("thư mục/", ""), ("thư mục/báo cáo.txt", "12345")])
    # The same names without the UTF-8 flag, as many Windows and macOS tools write them.
    unflagged = data
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = 0
        while (start := unflagged.find(signature, start)) >= 0:
            unflagged = unflagged[:start + offset] + b"\x00\x00" + unflagged[start + offset + 2:]
            start += 4
    for content in (data, unflagged):
        result = preview(tmp_path, "a.zip", content, kind="archive", mime="application/zip")
        assert result["entries"] == [
            {"path": "thư mục", "dir": True, "size": 0},
            {"path": "thư mục/báo cáo.txt", "dir": False, "size": 5},
        ]
        assert (result["file_count"], result["total_size"]) == (1, 5)
        assert result["extractable"] and not result["truncated"]


def test_zip_listing_is_capped_and_encrypted_zip_not_extractable(tmp_path):
    data = make_zip([(f"{n}.txt", "x") for n in range(1005)])
    result = preview(tmp_path, "a.zip", data, kind="archive")
    assert len(result["entries"]) == 1000 and result["file_count"] == 1005 and result["truncated"]
    locked = patch_entry_headers(make_zip([("a.txt", "x")]), 6, 8, 1, 2)
    assert preview(tmp_path, "a.zip", locked, kind="archive")["extractable"] is False


@pytest.mark.parametrize(("suffix", "mode"), [(".tar", "w"), (".tar.GZ", "w:gz"), (".tar.bz2", "w:bz2"), (".tar.xz", "w:xz")])
def test_tar_listing(tmp_path, suffix, mode):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode=mode) as archive:
        for name in ("một.txt", "hai.txt"):
            info = tarfile.TarInfo(name)
            info.size = 3
            archive.addfile(info, io.BytesIO(b"abc"))
    result = preview(tmp_path, f"a{suffix}", buffer.getvalue(), kind="archive")
    assert [e["path"] for e in result["entries"]] == ["một.txt", "hai.txt"]
    assert result["total_size"] == 6 and not result["extractable"] and not result["truncated"]


def test_tar_bomb_stops_at_the_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(preview_module, "MAX_TAR_BYTES", 100_000)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name in ("zeros", "after"):
            info = tarfile.TarInfo(name)
            info.size = 1_000_000
            archive.addfile(info, io.BytesIO(bytes(info.size)))
    result = preview(tmp_path, "a.tar.gz", gzip.compress(buffer.getvalue()), kind="archive")
    assert result["truncated"] and [e["path"] for e in result["entries"]] == ["zeros"]


@pytest.mark.parametrize("name", ["a.zip", "a.tar.gz", "a.rar"])
def test_broken_archive(tmp_path, name):
    result = preview(tmp_path, name, b"PK\x03\x04 broken", kind="archive")
    assert result["type"] == "none" and result["reason"]


# --- extraction ---


def extract(tmp_path, data, **limits):
    path = tmp_path / "a.zip"
    path.write_bytes(data)
    skipped = []
    limits = {"max_total_bytes": 10_000_000, "max_file_bytes": 1_000_000, **limits}
    files = [("/".join(parts), handle.read()) for parts, handle in iter_zip_files(path, skipped=skipped, **limits)]
    return files, {s["name"]: s["reason"] for s in skipped}


def test_extract_skips_unsafe_entries(tmp_path):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("docs/", "")
        archive.writestr("docs/./a.txt", "ok")
        archive.writestr("win\\b.txt", "ok too")
        for name in ("../evil.txt", "/etc/passwd", "C:\\x.txt", "a/../../b", "__MACOSX/a.txt", "docs/.DS_Store"):
            archive.writestr(name, "bad")
        link = zipfile.ZipInfo("link")
        link.external_attr = 0o120777 << 16
        archive.writestr(link, "/etc/passwd")
    files, skipped = extract(tmp_path, buffer.getvalue())
    assert files == [("docs/a.txt", b"ok"), ("win/b.txt", b"ok too")]
    assert set(skipped) == {"../evil.txt", "/etc/passwd", "C:\\x.txt", "a/../../b", "__MACOSX/a.txt", "docs/.DS_Store", "link"}
    assert all(skipped.values())


def test_extract_skips_encrypted_entries(tmp_path):
    files, skipped = extract(tmp_path, patch_entry_headers(make_zip([("a.txt", "x")]), 6, 8, 1, 2))
    assert files == [] and "mật khẩu" in skipped["a.txt"]


def test_extract_limits(tmp_path):
    data = make_zip([("big", bytes(3000)), ("a", bytes(600)), ("b", bytes(600)), ("c", bytes(10))])
    files, skipped = extract(tmp_path, data, max_file_bytes=1000, max_total_bytes=1000)
    assert [name for name, _ in files] == ["a"]
    assert set(skipped) == {"big", "b", "1 tệp còn lại"}
    files, skipped = extract(tmp_path, data, max_files=2, max_file_bytes=5000)
    assert [name for name, _ in files] == ["big", "a"] and list(skipped) == ["2 tệp còn lại"]


def test_extract_does_not_trust_a_forged_size(tmp_path):
    # Local header size field at 22, central directory at 24: both claim 10 bytes.
    forged = patch_entry_headers(make_zip([("bomb", bytes(5_000_000))]), 22, 24, 10, 4)
    files, skipped = extract(tmp_path, forged, max_file_bytes=1000)
    assert files == [] and list(skipped) == ["bomb"]


def test_extract_rejects_a_file_that_is_not_a_zip(tmp_path):
    with pytest.raises(ArchiveError):
        extract(tmp_path, b"nope")


# --- diff ---


def test_diff_collapses_equal_runs():
    old = "".join(f"line {n}\n" for n in range(1, 21))
    new = old.replace("line 10\n", "changed\n")
    result = diff_text(old, new)
    assert not result["truncated"]
    assert [r["type"] for r in result["rows"]] == ["skip", *["same"] * 3, "del", "add", *["same"] * 3, "skip"]
    assert result["rows"][0] == {"type": "skip", "text": "6 dòng không đổi", "a": 1, "b": 1}
    assert result["rows"][4] == {"type": "del", "text": "line 10", "a": 10, "b": None}
    assert result["rows"][5] == {"type": "add", "text": "changed", "a": None, "b": 10}
    assert result["rows"][-1]["a"] == 14


def test_diff_edges():
    assert diff_text("", "") == {"rows": [], "truncated": False}
    assert [r["type"] for r in diff_text("a\nb\n", "a\r\nb\r\n")["rows"]] == ["skip"]
    assert diff_text("", "a")["rows"] == [{"type": "add", "text": "a", "a": None, "b": 1}]
    # A single hidden line is shown rather than replaced by a marker.
    rows = diff_text("x\n1\n2\n3\n4\n5\n6\n7\ny", "X\n1\n2\n3\n4\n5\n6\n7\nY")["rows"]
    assert "skip" not in [r["type"] for r in rows]


def test_diff_is_bounded_on_huge_inputs():
    old = "".join(f"{n % 7}\n" for n in range(200_000))
    new = "".join(f"{n % 5}\n" for n in range(1, 200_000))
    result = diff_text(old, new)
    assert result["truncated"] and len(result["rows"]) == 5000


# --- transcription ---


def client(handler, **kwargs):
    return TranscriptionClient("https://stt.example/v1/", "whisper-1", transport=httpx.MockTransport(handler), **kwargs)


def test_transcribe_posts_multipart(tmp_path):
    seen = {}

    def handler(request):
        seen.update(url=str(request.url), auth=request.headers.get("authorization"), body=request.content)
        return httpx.Response(200, json={"text": " xin chào "})

    audio = tmp_path / "raw"
    audio.write_bytes(b"AUDIO-BYTES")
    text = client(handler, api_key="test-key-not-real").transcribe(audio, filename="họp.m4a", mime_type="audio/mp4")
    assert text == "xin chào"
    assert seen["url"] == "https://stt.example/v1/audio/transcriptions"
    assert seen["auth"] == "Bearer test-key-not-real"
    assert b"AUDIO-BYTES" in seen["body"] and b"whisper-1" in seen["body"] and "họp.m4a".encode() in seen["body"]
    entry = action_log.query(kind="provider", q="transcribe", limit=1)[0]
    assert entry["attrs"]["http_status"] == 200 and "test-key-not-real" not in str(entry)


@pytest.mark.parametrize(
    "response",
    [httpx.Response(500, text="boom"), httpx.Response(200, text="<html>"), httpx.Response(200, json={"text": "  "}),
     httpx.Response(200, json=["x"])],
    ids=["http-500", "not-json", "empty", "wrong-shape"],
)
def test_transcribe_errors(tmp_path, response):
    audio = tmp_path / "raw"
    audio.write_bytes(b"x")
    with pytest.raises(TranscriptionError):
        client(lambda request: response).transcribe(audio, filename="a.mp3", mime_type="audio/mpeg")


def test_transcribe_unreachable_and_unconfigured(tmp_path):
    def refuse(request):
        raise httpx.ConnectError("refused")

    audio = tmp_path / "raw"
    audio.write_bytes(b"x")
    with pytest.raises(TranscriptionError, match="ConnectError"):
        client(refuse).transcribe(audio, filename="a.mp3", mime_type="audio/mpeg")
    unconfigured = TranscriptionClient("", "")
    assert not unconfigured.configured
    with pytest.raises(TranscriptionError):
        unconfigured.transcribe(audio, filename="a.mp3", mime_type="audio/mpeg")
