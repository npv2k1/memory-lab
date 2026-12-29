import gzip
import io
import json
import tarfile
import threading
import time
import zipfile
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from memory_lab.drive import stale
from memory_lab.core.models import AccessPolicy
from memory_lab.drive import diff as diff_module
from memory_lab.drive import preview as preview_module
from memory_lab.drive import transcribe as transcribe_module
from memory_lab.drive.archive import ArchiveError, iter_zip_files
from memory_lab.drive.diff import diff_text
from memory_lab.drive.preview import build_preview
from memory_lab.drive.transcribe import TranscriptionClient, TranscriptionError, save_transcript
from memory_lab.observability import action_log
from memory_lab.storage.blob import BlobStoreError
from memory_lab.storage.filesystem.store import QuotaExceeded
from tests.s3_fake import FakeS3
from tests.test_drive import ADMIN, MP4, PNG, add_version, detail, make_app, new_folder, process, upload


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


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (lambda i: f"line {i % 100}", lambda i: f"line {i * 7 % 101}"),  # few distinct lines, all repeated
        (lambda i: f"l{i}", lambda i: f"l{i}" if i % 2 else f"m{i}"),  # thousands of separate changes
    ],
    ids=["few-distinct", "alternating"],
)
def test_diff_gives_up_instead_of_running_for_seconds(old, new):
    a, b = ("\n".join(["head", *(line(i) for i in range(8000)), "tail"]) for line in (old, new))
    started = time.process_time()
    result = diff_text(a, b)
    assert time.process_time() - started < 3  # about half a second; it was up to ten
    kinds = [r["type"] for r in result["rows"]]
    assert result["truncated"] and "same" in kinds[:5] and "add" not in kinds[:4000]


def test_diff_that_gives_up_below_the_row_cap_still_says_so(monkeypatch):
    monkeypatch.setattr(diff_module, "MATCH_BUDGET", 0)
    result = diff_text("a\nb\nc", "a\nx\nc")
    assert result["truncated"] and [r["type"] for r in result["rows"]] == ["same", "del", "add", "same"]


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


# --- endpoints ---


@pytest.fixture
def app(tmp_path):
    return make_app(tmp_path)


def services(app):
    return app.app.state.registry.default_services


def get_preview(app, doc, **params):
    response = app.get(f"/drive/files/{doc['id']}/preview", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_preview_endpoint_describes_the_version_asked_for(app):
    first = upload(app, "a.csv", b"a,b\n1,2\n")
    second = add_version(app, first["id"], "a.csv", b"a,b\n3,4\n5,6\n").json()
    current = get_preview(app, first)
    assert current["version"] == second["version"] and current["sheets"][0]["row_count"] == 3
    assert (current["kind"], current["type"], current["filename"]) == ("sheet", "sheet", "a.csv")
    old = get_preview(app, first, version=first["version"])
    assert old["sheets"][0]["rows"] == [["a", "b"], ["1", "2"]] and old["size_bytes"] == 8
    assert get_preview(app, upload(app, "p.png", PNG))["type"] == "image"
    assert get_preview(app, upload(app, "v.mp4", MP4))["type"] == "video"
    assert app.get(f"/drive/files/{first['id']}/preview", params={"version": "0" * 64}).status_code == 404
    assert app.get(f"/drive/files/{'0' * 64}/preview").status_code == 404
    app.delete(f"/documents/{first['id']}")
    assert app.get(f"/drive/files/{first['id']}/preview").status_code == 404


def test_preview_of_media_in_s3_does_not_download_it(tmp_path):
    app = make_app(tmp_path, FakeS3().blobs())
    video = upload(app, "v.mp4", MP4)
    assert get_preview(app, video)["type"] == "video"
    assert not (tmp_path / "cache").exists()
    assert get_preview(app, upload(app, "a.txt", b"hello"))["text"] == "hello"


def test_docx_preview_needs_a_run_and_then_shows_its_blocks(app):
    doc = upload(app, "a.docx", make_zip([("word/document.xml", "<w/>")]))
    assert get_preview(app, doc) == get_preview(app, doc) | {"type": "none", "reason": "Tệp chưa được đọc"}
    run_id = "a" * 64
    namespace = services(app).pipeline.namespace
    manifest = {
        "pipeline_run_id": run_id, "document_id": doc["id"], "version": doc["version"], "status": "completed",
        "config": {"embedding_namespace": namespace},
    }
    services(app).store.put(f"runs/{run_id}/manifest.json", manifest)
    services(app).store.put(f"runs/{run_id}/normalized.json", {"blocks": [{"id": "1", "type": "text", "text": "Nội dung"}]})
    assert get_preview(app, doc)["blocks"] == [{"type": "text", "text": "Nội dung"}]


def test_diff_endpoint(app):
    first = upload(app, "a.md", b"one\ntwo\n")
    second = add_version(app, first["id"], "a.md", b"one\nthree\n").json()
    url = f"/drive/files/{first['id']}/diff"
    result = app.get(url, params={"from": first["version"], "to": second["version"]}).json()
    assert (result["from"], result["to"], result["truncated"]) == (first["version"], second["version"], False)
    assert [(r["type"], r["text"]) for r in result["rows"]] == [("same", "one"), ("del", "two"), ("add", "three")]
    assert app.get(url, params={"from": first["version"], "to": "0" * 64}).status_code == 404
    image = upload(app, "p.png", PNG)
    response = app.get(f"/drive/files/{image['id']}/diff", params={"from": image["version"], "to": image["version"]})
    assert response.status_code == 422


def extract_file(app, doc):
    return app.post(f"/drive/files/{doc['id']}/extract")


def files_in(app, folder_id):
    files = app.get("/drive", params={"folder_id": folder_id, "recursive": True}).json()["files"]
    return {"/".join([*(p["name"] for p in f["path"]), f["filename"]]) for f in files}


def test_extract_keeps_the_structure_and_reports_what_is_left_out(app):
    home = new_folder(app, "Nhận")
    upload(app, "old.txt", b"already here")
    data = make_zip([
        ("a.txt", "alpha"), ("sâu/hơn/b.md", "# beta"), ("sâu/c.txt", "gamma"), ("copy.txt", "alpha"),
        ("dup.txt", "already here"), ("empty.txt", ""), ("../evil.txt", "x"),
    ])
    archive = upload(app, "Hồ sơ.zip", data, folder_id=home["id"])
    response = extract_file(app, archive)
    assert response.status_code == 201, response.text
    result = response.json()
    assert result["folder"]["name"] == "Hồ sơ" and result["folder"]["parent_id"] == home["id"]
    assert result["files"] == 3 == len(result["file_ids"]) == result["folder"]["file_count"]
    assert files_in(app, result["folder"]["id"]) == {
        "Nhận/Hồ sơ/a.txt", "Nhận/Hồ sơ/sâu/hơn/b.md", "Nhận/Hồ sơ/sâu/c.txt"
    }
    assert {s["name"] for s in result["skipped"]} == {"copy.txt", "dup.txt", "empty.txt", "../evil.txt"}
    folders = app.get("/drive/folders").json()
    again = extract_file(app, archive)  # nothing new to store: refused, and no empty folder stays behind
    assert again.status_code == 409 and "cùng nội dung" in again.json()["detail"]
    assert app.get("/drive/folders").json() == folders


def test_extract_refuses_what_is_not_a_zip_and_makes_no_folder(app):
    for name, content in (("a.txt", b"x"), ("b.zip", b"PK\x03\x04 broken"), ("c.tar.gz", gzip.compress(b"x"))):
        assert extract_file(app, upload(app, name, content)).status_code == 422
    assert app.get("/drive/folders").json() == []


def test_extract_stops_at_the_quota_and_the_upload_limit(tmp_path):
    app = make_app(tmp_path, max_upload_bytes=1000)
    archive = upload(app, "a.zip", make_zip([("big.txt", "x" * 2000), ("1.txt", "1"), ("2.txt", "2"), ("3.txt", "3")]))
    services(app).store.limits = lambda: {"max_documents": 2, "max_storage_bytes": 10**9}
    result = extract_file(app, archive).json()
    assert result["files"] == 1
    skipped = {s["name"]: s["reason"] for s in result["skipped"]}
    assert set(skipped) == {"big.txt", "2.txt", "3.txt"}
    assert "giới hạn" in skipped["big.txt"] and "hạn mức" in skipped["2.txt"] and "hạn mức" in skipped["3.txt"]


@pytest.mark.parametrize(
    ("error", "status"), [(QuotaExceeded("Tenant max_documents quota reached"), 429), (BlobStoreError("bucket is gone"), 503)]
)
def test_extract_that_fails_on_the_first_file_answers_with_that_error(app, monkeypatch, error, status):
    archive = upload(app, "a.zip", make_zip([("empty.txt", ""), ("1.txt", "1"), ("2.txt", "2")]))

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(services(app).ingestion, "ingest", fail)
    response = extract_file(app, archive)
    assert response.status_code == status and str(error) in response.json()["detail"]
    assert app.get("/drive/folders").json() == []


def test_extract_of_a_restricted_archive_stays_restricted(app):
    archive = upload(app, "a.zip", make_zip([("a.txt", "alpha")]))
    doc = services(app).store.document(archive["id"], archive["version"])
    policy = AccessPolicy(everyone="none", people={"key:1:An": "edit"})
    services(app).store.save_document(doc.model_copy(update={"access": policy}))
    folder_id = extract_file(app, archive).json()["folder"]["id"]
    access = services(app).drive.folder(folder_id).access
    assert access.everyone == "none" and access.people["key:1:An"] == "edit" and access.people["local-dev"] == "edit"


@pytest.mark.parametrize("view_only", ["file", "folder"])
def test_view_only_access_cannot_extract_or_transcribe(app, monkeypatch, view_only):
    folder = new_folder(app, "Chung")
    archive = upload(app, "a.zip", make_zip([("a.txt", "alpha")]), folder_id=folder["id"])
    drive = services(app).drive
    name = "file_detail" if view_only == "file" else "folder_view"
    real = getattr(drive, name)
    monkeypatch.setattr(drive, name, lambda *args: {**real(*args), "my_access": "view"})
    for action in ("extract", "transcribe"):
        assert app.post(f"/drive/files/{archive['id']}/{action}").status_code == 403
    assert get_preview(app, archive)["type"] == "archive"
    assert len(app.get("/drive/folders").json()) == 1


class FakeProvider(BaseHTTPRequestHandler):
    status = 200
    requests: list = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).requests.append((self.path, self.headers.get("Authorization"), body))
        payload = json.dumps({"text": "xin chào cả nhà"}).encode()
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def provider():
    handler = type("Handler", (FakeProvider,), {"requests": [], "status": 200})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    handler.url = f"http://127.0.0.1:{server.server_port}/v1"
    yield handler
    server.shutdown()
    server.server_close()


def transcribing_app(tmp_path, provider):
    return make_app(
        tmp_path, transcribe_base_url=provider.url, transcribe_model="whisper-1", transcribe_api_key="test-key-not-real"
    )


def run_job(app):
    state = app.app.state
    return state.job_queue.pop_and_execute(state.registry)


def start(app, doc):
    response = app.post(f"/drive/files/{doc['id']}/transcribe")
    assert response.status_code == 202, response.text
    return response.json()


def test_transcribe_needs_configuration_and_audio(tmp_path, provider):
    unconfigured = make_app(tmp_path / "a")
    audio = upload(unconfigured, "a.mp4", MP4)
    assert unconfigured.post(f"/drive/files/{audio['id']}/transcribe").status_code == 409
    app = transcribing_app(tmp_path / "b", provider)
    text = upload(app, "a.txt", b"x")
    assert app.post(f"/drive/files/{text['id']}/transcribe").status_code == 422
    assert app.post(f"/drive/files/{'0' * 64}/transcribe").status_code == 404


def test_transcribe_writes_a_searchable_file_once(tmp_path, provider):
    app = transcribing_app(tmp_path, provider)
    folder = new_folder(app, "Họp")
    audio = upload(app, "giao ban.mp4", MP4, folder_id=folder["id"])
    record = services(app).store.document(audio["id"], audio["version"])
    policy = AccessPolicy(everyone="view", people={"key:1:An": "edit"})
    services(app).store.save_document(record.model_copy(update={"access": policy}))

    job = start(app, audio)
    assert job["job_type"] == "transcribe" and job["status"] == "queued"
    assert start(app, audio)["id"] == job["id"]
    done = run_job(app)
    assert done["status"] == "completed", done["error"]
    path, auth, body = provider.requests[0]
    assert (path, auth) == ("/v1/audio/transcriptions", "Bearer test-key-not-real") and MP4 in body

    output = detail(app, done["result"]["document_id"])
    assert output["filename"] == "Bản chép lời - giao ban.md" and output["folder_id"] == folder["id"]
    assert output["tags"] == ["chép lời"] and output["shared"]
    assert services(app).store.document(output["id"], output["version"]).access == policy
    assert "xin chào cả nhà" in get_preview(app, output)["text"]

    processed = run_job(app)
    assert processed["id"] == done["result"]["process_job_id"] and processed["status"] == "completed"
    assert detail(app, output["id"])["search"]["state"] == "searchable"
    assert start(app, audio)["id"] == job["id"] and run_job(app) is None and len(provider.requests) == 1

    # A transcript that was trashed comes back when asked for again.
    app.delete(f"/documents/{output['id']}")
    assert start(app, audio)["id"] != job["id"]
    assert run_job(app)["result"]["document_id"] == output["id"]
    assert detail(app, output["id"])["version_count"] == 1


class Speech:
    """Stands in for the provider where the HTTP exchange is not what is tested."""

    def __init__(self, text="bí mật hội đồng"):
        self.text = text

    def transcribe(self, path, **described):
        return self.text


def team_app(tmp_path):
    """Two editors of one tenant."""
    app = make_app(tmp_path, admin_bootstrap_key="s3cret", auth_mode="enterprise", embedded_worker="off")
    for name in ("alice", "bob"):
        key = app.post("/admin/api-keys", json={"name": name, "role": "editor"}, headers=ADMIN).json()
        setattr(app, name, {"X-API-Key": key["api_key"]})
    return app


def transcribed(app, recording):
    return save_transcript(services(app), Speech(), recording["id"], recording["version"])


def set_sharing(app, identity, access):
    response = app.put(f"/drive/files/{identity}/access", json={"access": access}, headers=app.alice)
    assert response.status_code == 200, response.text


def seen_by_bob(app, *files):
    return [app.get(f"/drive/files/{f.id}", headers=app.bob).status_code == 200 for f in files]


NOBODY = {"everyone": "none", "people": {}}


def test_sharing_a_recording_shares_its_transcripts_the_same_way(tmp_path):
    app = team_app(tmp_path)
    recording = upload(app, "họp.mp4", MP4, headers=app.alice)
    first = transcribed(app, recording)
    newer = app.post(
        f"/drive/files/{recording['id']}/versions", files={"file": ("họp.mp4", MP4 + b"more")}, headers=app.alice
    ).json()
    second = transcribed(app, newer)
    assert seen_by_bob(app, first, second) == [True, True]
    # A transcript in the trash and one whose version of the recording is gone are still its transcripts.
    services(app).store.put(f"drive/transcripts/{recording['id']}-{recording['version']}.json", {"job_id": "x"})
    app.delete(f"/documents/{recording['id']}", params={"version": recording["version"], "purge": True}, headers=app.alice)
    app.delete(f"/documents/{second.id}", headers=app.alice)

    set_sharing(app, recording["id"], NOBODY)
    app.post(f"/documents/{second.id}/restore", headers=app.alice)
    assert seen_by_bob(app, first, second) == [False, False]
    source = app.get(f"/documents/{first.id}/versions/{first.version}/source", headers=app.bob)
    assert source.status_code == 404
    assert app.get(f"/drive/files/{first.id}", headers=app.alice).status_code == 200

    set_sharing(app, recording["id"], None)
    assert seen_by_bob(app, first, second) == [True, True]
    app.delete(f"/documents/{recording['id']}", headers=app.alice)  # trashing leaves the transcripts alone
    assert seen_by_bob(app, first, second) == [True, True]


def test_sharing_cannot_change_while_a_transcript_is_being_written(tmp_path, monkeypatch):
    app = team_app(tmp_path)
    recording = upload(app, "a.mp4", MP4, headers=app.alice)
    ingestion = services(app).ingestion
    real = ingestion.ingest
    restrict = threading.Thread(target=set_sharing, args=(app, recording["id"], NOBODY))
    waited = []

    def ingest_while_being_restricted(*args, **kwargs):
        restrict.start()
        restrict.join(0.5)
        waited.append(restrict.is_alive())
        return real(*args, **kwargs)

    monkeypatch.setattr(ingestion, "ingest", ingest_while_being_restricted)
    transcript = transcribed(app, recording)
    restrict.join(10)
    assert waited == [True] and seen_by_bob(app, transcript) == [False]


def test_a_transcript_is_processed_when_apple_is_the_default_parser(tmp_path, provider):
    app = make_app(
        tmp_path, transcribe_base_url=provider.url, transcribe_model="whisper-1",
        transcribe_api_key="test-key-not-real", default_parser="apple",
    )
    recording = upload(app, "a.mp4", MP4)
    start(app, recording)
    transcribed_job = run_job(app)
    assert transcribed_job["status"] == "completed", transcribed_job["error"]
    processed = run_job(app)
    assert processed["status"] == "completed", processed["error"]
    assert processed["result"]["config"]["parser"] == "text"


def test_transcribe_failure_is_on_the_job_and_can_be_retried(tmp_path, provider):
    app = transcribing_app(tmp_path, provider)
    audio = upload(app, "a.mp4", MP4)
    provider.status = 413
    job = start(app, audio)
    failed = run_job(app)
    assert failed["status"] == "failed" and "HTTP 413" in failed["error"] and "quá lớn" in failed["error"]
    assert app.get(f"/jobs/{job['id']}").json()["status"] == "failed"
    provider.status = 200
    assert start(app, audio)["id"] != job["id"]
    assert run_job(app)["status"] == "completed"


def test_a_job_whose_worker_died_is_replaced(tmp_path, provider, monkeypatch):
    app = transcribing_app(tmp_path, provider)
    audio = upload(app, "a.mp4", MP4)
    job = start(app, audio)
    app.app.state.job_queue.store.update_job(job["id"], status="running", progress=25)
    assert start(app, audio)["id"] == job["id"]
    monkeypatch.setattr(stale, "limit", lambda: timedelta(seconds=-60))
    assert start(app, audio)["id"] != job["id"]
