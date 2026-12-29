"""Drive core: any file type, folders, versions, listing, spaces, trash and the S3 copy (docs/drive.md)."""

import threading

import httpx
import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from apps.api.main import create_app
from memory_lab.cli import migrate_blobs, reindex_catalog
from memory_lab.core.config import Settings
from memory_lab.core.models import AccessPolicy, Document, PipelineConfig
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.documents.web.crawler import WebCrawler
from memory_lab.documents.web.fetcher import FetchResult
from memory_lab.documents.web.sources import WebSource, WebSourceStore
from memory_lab.drive.service import person
from memory_lab.storage.filesystem.folders import FolderStore
from memory_lab.storage.filesystem.mime import clean_filename, file_kind, sniff_mime
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.qdrant.index import QdrantIndex
from tests.s3_fake import FakeS3

CONFIG = {"parser": "text", "chunker": "fixed", "enrich": True}
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(range(64))
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + bytes(range(256)) * 4
ADMIN = {"X-Admin-Secret": "s3cret"}


class Embeddings:
    def embed(self, texts):
        return [[1.0, float(len(t) % 7), 0.5] for t in texts]


def make_app(tmp_path, blobs=None, **settings):
    pipeline = DocumentPipeline(
        FileStore(tmp_path, blobs), Embeddings(), QdrantIndex(QdrantClient(":memory:"), "docs"), "fake"
    )
    client = TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path, **settings), pipeline))
    client.pipeline = pipeline
    return client


@pytest.fixture
def app(tmp_path):
    return make_app(tmp_path)


def upload(app, name, content, *, headers=None, **params):
    response = app.post("/documents", files={"file": (name, content)}, params=params, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def process(app, doc, **headers):
    url = f"/documents/{doc['id']}/versions/{doc['version']}/process"
    response = app.post(url, json=CONFIG, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def new_folder(app, name, parent_id=None, bank_id="default", **headers):
    body = {"name": name, "parent_id": parent_id, "bank_id": bank_id}
    response = app.post("/drive/folders", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def add_version(app, identity, name, content):
    return app.post(f"/drive/files/{identity}/versions", files={"file": (name, content)})


def listing(app, **params):
    response = app.get("/drive", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def names(app, **params):
    return sorted(f["filename"] for f in listing(app, **params)["files"])


def detail(app, identity):
    return app.get(f"/drive/files/{identity}").json()


def found(app, query="Qdrant", **params):
    hits = app.get("/search", params={"q": query, "mode": "sparse", **params}).json()
    return [hit["chunk"] for hit in hits]


# --- File types -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "content", "mime", "kind", "state"),
    [
        ("a.png", PNG, "image/png", "image", "storage_only"),
        ("v.mp4", MP4, "video/mp4", "video", "storage_only"),
        ("a.zip", b"PK\x03\x04rest", "application/zip", "archive", "storage_only"),
        ("a.fig", b"fig-kiwi\x00\x01", "application/octet-stream", "design", "storage_only"),
        ("du-lieu.csv", b"a,b\n1,2\n", "text/csv", "sheet", "storage_only"),
        ("c.yaml", b"a: 1\n", "text/plain", "code", "storage_only"),
        ("Makefile", b"all:\n\techo\n", "text/plain", "document", "storage_only"),
        ("firmware.bin", b"\x00\x01\x02", "application/octet-stream", "other", "storage_only"),
        ("note.md", b"# Title", "text/markdown", "document", "not_indexed"),
        ("tool.py", b"x = 1", "text/x-python", "code", "not_indexed"),
        ("fake.txt", b"\x00\x01binary", "application/octet-stream", "document", "storage_only"),
    ],
)
def test_any_file_type_is_stored_and_classified(app, name, content, mime, kind, state):
    doc = upload(app, name, content)
    file = detail(app, doc["id"])
    assert (file["mime_type"], file["kind"], file["search"]["state"]) == (mime, kind, state)
    assert file["auto_index"] is (state == "not_indexed")
    source = app.get(f"/documents/{doc['id']}/versions/{doc['version']}/source")
    assert source.content == content


def test_sniffing_and_names():
    assert sniff_mime("x.svg", b"<svg/>") == "image/svg+xml"
    assert sniff_mime("x.xml", b"<a/>") == "text/plain"  # XML can run scripts, so never text/xml
    assert sniff_mime("x.mp3", b"\x00\x00junk") == "audio/mpeg"
    assert sniff_mime("x.md", bytes(range(1, 32)) * 10) == "application/octet-stream"
    assert sniff_mime("x.xlsx", b"PK\x03\x04").endswith("spreadsheetml.sheet")
    assert sniff_mime("x.csv", b"ID3,name\n1,a\n") == "text/csv"  # text that only looks like a signature
    assert sniff_mime("x.txt", b"the ftyp box") == "text/plain"
    assert file_kind("x.psd", "image/vnd.adobe.photoshop") == "design"
    assert file_kind("x.webm", "video/webm") == "video"
    assert clean_filename("../../etc\\pass\x00wd\n") == "passwd"
    long = clean_filename("a" * 400 + ".pdf")
    assert len(long) == 255 and long.endswith(".pdf")
    assert clean_filename("..") == ""


def test_long_and_unicode_names_are_stored(app):
    doc = upload(app, "ả" * 300 + ".txt", b"hello")
    assert len(doc["filename"]) == 255 and doc["filename"].endswith(".txt")
    assert app.get(f"/documents/{doc['id']}/versions/{doc['version']}/source").content == b"hello"


@pytest.mark.parametrize(
    ("name", "content", "disposition"),
    [
        ("a.png", PNG, "inline"),
        ("v.mp4", MP4, "inline"),
        ("a.csv", b"a,b", "inline"),
        ("a.svg", b"<svg onload='x'/>", "attachment"),
        ("a.html", b"<script></script>", "attachment"),
        ("a.zip", b"PK\x03\x04", "attachment"),
    ],
)
def test_source_opens_only_what_cannot_run_scripts(app, name, content, disposition):
    doc = upload(app, name, content)
    response = app.get(f"/documents/{doc['id']}/versions/{doc['version']}/source")
    assert response.headers["content-disposition"].startswith(disposition)
    assert response.headers["x-content-type-options"] == "nosniff"


def test_source_answers_range_requests(tmp_path):
    for blobs in (None, FakeS3().blobs()):
        app = make_app(tmp_path / str(bool(blobs)), blobs)
        doc = upload(app, "v.mp4", MP4)
        url = f"/documents/{doc['id']}/versions/{doc['version']}/source"
        response = app.get(url, headers={"Range": "bytes=10-19"})
        assert response.status_code == 206 and response.content == MP4[10:20]
        assert response.headers["content-range"] == f"bytes 10-19/{len(MP4)}"


def test_presigned_link_sets_the_type_of_this_file_not_of_the_shared_object(tmp_path):
    app = make_app(tmp_path, FakeS3().blobs())
    page = upload(app, "a.html", b"<p>x</p>")
    text = upload(app, "a.txt", b"<p>x</p>", bank_id="work")
    assert page["storage_key"] == text["storage_key"]
    url = f"/documents/{text['id']}/versions/{text['version']}/source"
    location = app.get(url, params={"presign": True}, follow_redirects=False).headers["location"]
    assert httpx.URL(location).params["response-content-type"] == "text/plain; charset=utf-8"


def test_s3_originals_are_downloaded_in_pieces_and_verified(tmp_path):
    s3 = FakeS3()
    store = FileStore(tmp_path, s3.blobs())
    content = bytes(range(256)) * 12_000  # 3 MB
    doc = store.ingest("a.bin", content)
    store.blobs.store.get = lambda _key: pytest.fail("the whole object was read into memory")
    assert store.raw_path(doc).read_bytes() == content
    store.raw_path(doc).unlink()
    s3.objects[doc.storage_key] = b"tampered"
    with pytest.raises(RuntimeError, match="hash"):
        store.raw_path(doc)
    assert not list((tmp_path / "cache/blobs").iterdir())
    del s3.objects[doc.storage_key]
    with pytest.raises(FileNotFoundError):
        store.raw_path(doc)


def test_upload_limit(tmp_path):
    app = make_app(tmp_path, max_upload_bytes=4)
    assert app.post("/documents", files={"file": ("a.bin", b"12345")}).status_code == 413
    doc = upload(app, "a.bin", b"1234")
    assert add_version(app, doc["id"], "a.bin", b"12345").status_code == 413
    assert add_version(app, doc["id"], "a.bin", b"").status_code == 422


def test_storage_only_files_are_never_processed(tmp_path):
    app = make_app(tmp_path, max_index_bytes=20)
    for name, content in (("a.png", PNG), ("big.txt", b"x" * 21)):
        doc = upload(app, name, content)
        url = f"/documents/{doc['id']}/versions/{doc['version']}"
        for response in (
            app.post(f"{url}/process", json=CONFIG),
            app.post(f"{url}/process", json=CONFIG, params={"background": True}),
            app.post(f"{url}/process", json=CONFIG, params={"async_mode": True}),
            app.post("/jobs/process", json={"document_id": doc["id"], "version": doc["version"]}),
        ):
            assert response.status_code == 422 and "chỉ lưu trữ" in response.json()["detail"]
        assert detail(app, doc["id"])["search"]["state"] == "storage_only"
    assert app.get("/runs").json() == [] and app.get("/jobs").json() == []


def test_metadata_written_before_drive_still_loads():
    doc = Document.model_validate({"id": "a", "version": "b", "filename": "a.txt", "content_hash": "b"})
    assert (doc.folder_id, doc.access, doc.trashed_at) == (None, None, None)


# --- Folders ----------------------------------------------------------------------------------


def test_folders_nest_reject_duplicates_and_cycles(app):
    top = new_folder(app, "Sổ tay")
    child = new_folder(app, "Quy trình", top["id"])
    leaf = new_folder(app, "2026", child["id"])
    assert [p["name"] for p in leaf["path"]] == ["Sổ tay", "Quy trình"]
    assert top["owner"] == {"principal": "local-dev", "name": "Bạn"}
    assert new_folder(app, "Sổ tay", bank_id="work")["bank_id"] == "work"  # another space
    assert new_folder(app, "Sổ tay", top["id"])  # another level

    create = {"name": "SỔ TAY", "bank_id": "default"}
    assert app.post("/drive/folders", json=create).status_code == 409
    assert app.post("/drive/folders", json={**create, "name": "a/b"}).status_code == 422
    assert app.post("/drive/folders", json={**create, "parent_id": "nope"}).status_code == 404
    assert app.post("/drive/folders", json={**create, "bank_id": "work", "parent_id": top["id"]}).status_code == 422
    for parent in (top["id"], leaf["id"]):
        assert app.patch(f"/drive/folders/{top['id']}", json={"parent_id": parent}).status_code == 422
    assert app.patch(f"/drive/folders/{child['id']}", json={"parent_id": None, "name": "sổ tay"}).status_code == 409
    moved = app.patch(f"/drive/folders/{child['id']}", json={"parent_id": None}).json()
    assert moved["parent_id"] is None and moved["path"] == []
    assert app.patch(f"/drive/folders/{child['id']}", json={"name": "QUY TRÌNH"}).json()["name"] == "QUY TRÌNH"
    assert app.patch("/drive/folders/nope", json={}).status_code == 404
    assert len(app.get("/drive/folders").json()) == 5
    assert len(app.get("/drive/folders", params={"bank_id": "work"}).json()) == 1


def test_damaged_parents_never_loop(app, tmp_path):
    first, second = new_folder(app, "a"), new_folder(app, "b")
    records = FolderStore(app.pipeline.store)
    for folder, parent in ((first, second), (second, first)):
        records.save_folder(records.folders()[folder["id"]].model_copy(update={"parent_id": parent["id"]}))
    drive = app.app.state.registry.default_services.drive
    assert [f.name for f in drive.ancestors(first["id"])] == ["b"]
    assert app.get("/drive/folders").status_code == 200
    assert app.delete(f"/drive/folders/{first['id']}").json()["folders"] == 2


def test_upload_into_a_folder_takes_its_space(app):
    folder = new_folder(app, "Vận hành", bank_id="ops")
    doc = upload(app, "a.txt", b"hello", folder_id=folder["id"], bank_id="other")
    assert (doc["bank_id"], doc["folder_id"]) == ("ops", folder["id"])
    missing = app.post("/documents", files={"file": ("b.txt", b"x")}, params={"folder_id": "nope"})
    assert missing.status_code == 404
    again = upload(app, "a.txt", b"hello", folder_id=folder["id"])
    assert again["id"] == doc["id"] and len(app.get("/documents").json()) == 1


def test_listing_recursive_search_and_kind(app):
    top = new_folder(app, "Ảnh")
    child = new_folder(app, "Đội xe", top["id"])
    upload(app, "so-tay.md", b"root file")
    upload(app, "Đơn hàng.png", PNG, folder_id=top["id"])
    upload(app, "kế hoạch.csv", b"a,b", folder_id=child["id"])

    root = listing(app)
    assert [f["name"] for f in root["folders"]] == ["Ảnh"] and names(app) == ["so-tay.md"]
    assert root["folder"] is None and root["space"]["file_count"] == 3
    assert root["folders"][0]["file_count"] == 2 and root["folders"][0]["kinds"] == {"image": 1, "sheet": 1}
    assert root["usage"]["bytes"] > 0 and root["usage"]["backend"] == "local"

    inside = listing(app, folder_id=top["id"])
    assert inside["folder"]["name"] == "Ảnh" and [f["name"] for f in inside["folders"]] == ["Đội xe"]
    assert names(app, folder_id=top["id"]) == ["Đơn hàng.png"]
    assert names(app, folder_id=top["id"], recursive=True) == ["kế hoạch.csv", "Đơn hàng.png"]
    assert names(app, recursive=True) == ["kế hoạch.csv", "so-tay.md", "Đơn hàng.png"]
    assert names(app, recursive=True, q="DON HANG") == ["Đơn hàng.png"]
    assert names(app, recursive=True, q="ke hoach") == ["kế hoạch.csv"]
    assert names(app, recursive=True, kind="sheet") == ["kế hoạch.csv"]
    assert [p["name"] for p in listing(app, folder_id=child["id"])["files"][0]["path"]] == ["Ảnh", "Đội xe"]
    assert app.get("/drive", params={"folder_id": top["id"], "bank_id": "work"}).status_code == 404
    assert app.get("/drive", params={"kind": "nope"}).status_code == 422
    assert listing(app, bank_id="empty")["files"] == []


def test_delete_folder_trashes_files_and_restore_returns_them_to_the_root(app):
    top = new_folder(app, "Cũ")
    child = new_folder(app, "Trong", top["id"])
    doc = upload(app, "a.txt", b"Qdrant inside.", folder_id=child["id"])
    add_version(app, doc["id"], "a.txt", b"Qdrant inside, second.")
    process(app, detail(app, doc["id"]))
    upload(app, "keep.txt", b"outside")

    result = app.delete(f"/drive/folders/{top['id']}").json()
    assert result == {"deleted": True, "trashed_files": 1, "folders": 2}
    assert app.get("/drive/folders").json() == [] and names(app, recursive=True) == ["keep.txt"]
    assert found(app) == [] and app.get(f"/drive/files/{doc['id']}").status_code == 404
    rows = app.get("/documents", params={"status": "trashed"}).json()
    assert len(rows) == 2 and all(row["trashed_at"] and row["purge_after"] for row in rows)
    assert sorted(row["chunk_count"] for row in rows) == [0, 1]

    assert app.post(f"/documents/{doc['id']}/restore").status_code == 200
    file = detail(app, doc["id"])
    assert (file["folder_id"], file["path"], file["version_count"]) == (None, [], 2)
    assert names(app) == ["a.txt", "keep.txt"] and len(found(app)) == 1


def test_uploading_a_trashed_file_again_puts_it_where_it_was_uploaded(app):
    old, new = new_folder(app, "Cũ"), new_folder(app, "Mới")
    doc = upload(app, "a.txt", b"back again", folder_id=old["id"])
    app.delete(f"/documents/{doc['id']}")
    again = upload(app, "a.txt", b"back again", folder_id=new["id"])
    assert (again["id"], again["status"], again["folder_id"]) == (doc["id"], "active", new["id"])
    assert again["trashed_at"] is None


def test_empty_trash(app):
    doc = upload(app, "a.txt", b"one")
    add_version(app, doc["id"], "a.txt", b"two")
    upload(app, "keep.txt", b"keep")
    gone = upload(app, "gone.bin", b"\x00gone")
    app.delete(f"/documents/{doc['id']}")
    app.delete(f"/documents/{gone['id']}")
    assert app.get("/drive/summary").json()["trash"] == 2
    assert app.post("/drive/trash/empty").json() == {"purged": 2}
    assert app.post("/drive/trash/empty").json() == {"purged": 0}
    assert app.get("/documents", params={"status": "trashed"}).json() == []
    assert names(app) == ["keep.txt"]


# --- Rename, move, tags -----------------------------------------------------------------------


def test_rename_keeps_the_extension_and_search_shows_new_name_and_tags(app):
    doc = upload(app, "cu.txt", b"Qdrant stores vectors.")
    add_version(app, doc["id"], "cu.txt", b"Qdrant stores many vectors.")
    current = detail(app, doc["id"])
    process(app, current)
    url = f"/drive/files/{doc['id']}"

    assert app.patch(url, json={"filename": "moi.pdf"}).status_code == 422
    assert app.patch(url, json={"filename": "a/.."}).status_code == 422
    renamed = app.patch(url, json={"filename": "Báo cáo 1.2", "tags": ["ops", " ops ", "kho"]}).json()
    assert renamed["filename"] == "Báo cáo 1.2.txt" and renamed["tags"] == ["ops", "kho"]
    assert renamed["version"] == current["version"]
    (chunk,) = found(app)
    assert (chunk["filename"], chunk["title"], chunk["tags"]) == ("Báo cáo 1.2.txt", "Báo cáo 1.2", ["ops", "kho"])
    assert [h["chunk"]["filename"] for h in app.get("/search", params={"q": "Qdrant", "tag": "kho"}).json()] == [
        "Báo cáo 1.2.txt"
    ]
    assert {row["filename"] for row in app.get("/documents").json()} == {"Báo cáo 1.2.txt"}  # every version
    process(app, renamed)  # the run's stored chunks carry the new name too
    assert found(app)[0]["filename"] == "Báo cáo 1.2.txt"
    for row in app.get("/documents").json():
        source = app.get(f"/documents/{row['id']}/versions/{row['version']}/source")
        assert source.status_code == 200


def test_a_rename_during_processing_reaches_the_index(app):
    doc = upload(app, "a.txt", b"Qdrant stores vectors.")
    drive = app.app.state.registry.default_services.drive
    index = app.pipeline.indexing.index

    def rename_then_index(chunks, *args, **kwargs):
        stored = app.pipeline.store.document(doc["id"], doc["version"])
        app.pipeline.store.save_document(stored.model_copy(update={"filename": "b.txt"}), keep_order=True)
        return index(chunks, *args, **kwargs)

    app.pipeline.indexing.index = rename_then_index
    process(app, doc)
    assert found(app)[0]["filename"] == "b.txt" and drive.resolve_file(doc["id"]).filename == "b.txt"


def test_rename_does_not_wait_for_a_working_run(app):
    doc = upload(app, "a.txt", b"Qdrant stores vectors.")
    index = app.pipeline.indexing.index
    renamed = []

    def rename_then_index(chunks, *args, **kwargs):
        # The run holds its lock here: a rename that waited for it would never return.
        thread = threading.Thread(
            target=lambda: renamed.append(app.patch(f"/drive/files/{doc['id']}", json={"filename": "b"}))
        )
        thread.start()
        thread.join(10)
        assert renamed and renamed[0].status_code == 200
        return index(chunks, *args, **kwargs)

    app.pipeline.indexing.index = rename_then_index
    process(app, doc)
    assert found(app)[0]["filename"] == "b.txt"


def test_move_keeps_versions_together_and_stays_in_its_space(app):
    target = new_folder(app, "Đích")
    other = new_folder(app, "Khác", bank_id="work")
    doc = upload(app, "a.txt", b"one")
    add_version(app, doc["id"], "a.txt", b"two")
    url = f"/drive/files/{doc['id']}"
    assert app.patch(url, json={"folder_id": other["id"]}).status_code == 422
    assert app.patch(url, json={"folder_id": "nope"}).status_code == 404
    assert app.patch(url, json={"folder_id": target["id"]}).json()["folder_id"] == target["id"]
    assert names(app) == [] and names(app, folder_id=target["id"]) == ["a.txt"]
    assert {row["folder_id"] for row in app.get("/documents").json()} == {target["id"]}
    assert [v["number"] for v in detail(app, doc["id"])["versions"]] == [2, 1]  # still in upload order
    assert app.patch(url, json={"folder_id": None}).json()["folder_id"] is None


# --- Versions ---------------------------------------------------------------------------------


def test_new_versions_inherit_and_are_numbered_from_the_oldest(app):
    folder = new_folder(app, "Hợp đồng")
    doc = upload(app, "a.md", b"# one", folder_id=folder["id"], tags=["luat"])
    store = app.pipeline.store
    access = AccessPolicy(everyone="view", people={"x": "edit"})
    store.save_document(store.document(doc["id"], doc["version"]).model_copy(update={"access": access}))

    assert add_version(app, doc["id"], "b.txt", b"# two").status_code == 422
    assert add_version(app, "nope", "a.md", b"x").status_code == 404
    response = add_version(app, doc["id"], "upload-name.MD", b"# two")
    assert response.status_code == 201
    second = response.json()
    assert (second["id"], second["filename"], second["folder_id"], second["tags"]) == (
        doc["id"], "a.md", folder["id"], ["luat"]
    )
    assert (second["version_number"], second["version_count"], second["shared"]) == (2, 2, True)
    assert store.document(doc["id"], second["version"]).access == access

    third = app.post(
        "/documents", files={"file": ("a.md", b"# three")}, params={"document_id": "00000000-0000-0000-0000-000000000001"}
    )
    assert third.json()["folder_id"] is None  # a new document, not a version

    versions = detail(app, doc["id"])["versions"]
    assert [(v["number"], v["current"]) for v in versions] == [(2, True), (1, False)]
    assert versions[1]["version"] == doc["version"] and versions[1]["size_bytes"] == 5

    # The same content again is no new version; older content becomes current again.
    assert add_version(app, doc["id"], "a.md", b"# two").json()["version_count"] == 2
    back = add_version(app, doc["id"], "a.md", b"# one").json()
    assert (back["version"], back["version_number"], back["version_count"]) == (doc["version"], 2, 2)
    drive = app.app.state.registry.default_services.drive
    assert drive.resolve_file(doc["id"]).version == doc["version"]
    assert drive.resolve_file(doc["id"], second["version"]).version == second["version"]
    with pytest.raises(FileNotFoundError):
        drive.resolve_file(doc["id"], "0" * 64)


def test_new_version_through_documents_inherits_too(app):
    folder = new_folder(app, "f")
    identity = "00000000-0000-0000-0000-000000000002"
    upload(app, "a.txt", b"one", document_id=identity, folder_id=folder["id"], tags=["x"])
    second = upload(app, "a.txt", b"two", document_id=identity)
    assert (second["folder_id"], second["tags"]) == (folder["id"], ["x"])
    third = upload(app, "a.txt", b"three", document_id=identity, tags=["y"])
    assert third["tags"] == ["y"]


# --- Search state, spaces, summary ------------------------------------------------------------


def test_search_state_and_excluded_folders(app):
    folder = new_folder(app, "Riêng")
    inner = new_folder(app, "Trong", folder["id"])
    doc = upload(app, "a.txt", b"Qdrant stores vectors.", folder_id=inner["id"])
    run = process(app, doc)
    search = detail(app, doc["id"])["search"]
    assert (search["state"], search["chunk_count"], search["run_id"]) == ("searchable", 1, run["pipeline_run_id"])
    assert search["progress"] == 100 and search["stages"]["index"] == "completed" and search["updated_at"]

    assert app.patch(f"/drive/folders/{folder['id']}", json={"index_enabled": False}).json()["index_enabled"] is False
    assert detail(app, doc["id"])["search"]["state"] == "excluded"
    app.patch(f"/drive/folders/{inner['id']}", json={"index_enabled": True})  # the nearest setting wins
    assert detail(app, doc["id"])["search"]["state"] == "searchable"
    app.patch(f"/drive/folders/{inner['id']}", json={"index_enabled": None})
    app.patch(f"/drive/folders/{folder['id']}", json={"index_enabled": None})
    space = app.patch("/drive/spaces/default", json={"index_enabled": False}).json()
    assert space["index_enabled"] is False
    assert detail(app, doc["id"])["search"]["state"] == "excluded"
    assert app.patch("/drive/spaces/unknown", json={"index_enabled": False}).status_code == 404


def test_failed_processing_is_reported(app):
    doc = upload(app, "a.txt", b"\xff\xfe not utf-8")
    url = f"/documents/{doc['id']}/versions/{doc['version']}/process"
    assert app.post(url, json=CONFIG).status_code == 422
    search = detail(app, doc["id"])["search"]
    assert search["state"] == "failed" and search["error"] and search["run_id"]


def test_spaces_summary_and_settings(app):
    assert [s["bank_id"] for s in app.get("/drive/spaces").json()] == ["default"]
    app.post("/memory/banks", json={"id": "ops", "name": "Vận hành", "description": "Kho"})
    app.post("/memory/store", json={"content": "Qdrant là kho vector.", "bank_id": "ops"})
    new_folder(app, "f", bank_id="plans")
    process(app, upload(app, "a.txt", b"Qdrant stores vectors for Memory Lab.", bank_id="ops"))
    upload(app, "b.png", PNG, bank_id="ops")
    upload(app, "c.txt", b"not yet")

    spaces = {s["bank_id"]: s for s in app.get("/drive/spaces").json()}
    assert sorted(spaces) == ["default", "ops", "plans"]
    assert spaces["ops"]["name"] == "Vận hành" and spaces["ops"]["description"] == "Kho"
    assert spaces["ops"]["file_count"] == 2 and spaces["ops"]["bytes"] == 37 + len(PNG)

    ops = app.get("/drive/summary", params={"bank_id": "ops"}).json()
    counted = ("files", "indexed_files", "storage_only_files", "processing", "failed", "chunks", "memories", "trash")
    assert [ops[k] for k in counted] == [2, 1, 1, 0, 0, 1, 1, 0]
    assert ops["entities"] > 0 and ops["relations"] >= 0
    assert (ops["size_unit"], ops["chunk_size"], ops["overlap"]) == ("tokens", 512, 64)
    assert app.get("/drive/summary").json()["files"] == 3

    settings = app.get("/drive/settings").json()
    assert settings == {
        "transcription": False, "swift_ml": False,
        "max_upload_bytes": 512 * 1024 * 1024, "max_index_bytes": 50 * 1024 * 1024,
        "backend": "local", "auth_enabled": False, "my_role": "admin",
        "me": {"principal": "local-dev", "name": "Bạn", "role": "admin"},
    }
    assert person(None)["name"] == "Hệ thống" and person("key:ab:Minh Anh")["name"] == "Minh Anh"
    assert person("user-1")["name"] == "user-1"


def test_tenants_do_not_see_each_others_files(tmp_path):
    app = make_app(tmp_path, admin_bootstrap_key="s3cret", auth_mode="enterprise")
    acme, other = ({**ADMIN, "X-Tenant-ID": name} for name in ("acme", "other"))
    folder = new_folder(app, "Bí mật", **acme)
    doc = upload(app, "a.txt", b"secret", headers=acme, folder_id=folder["id"])

    assert app.get("/drive", headers=other).json()["folders"] == []
    assert app.get("/drive/folders", headers=other).json() == []
    assert app.get("/drive/summary", headers=other).json()["files"] == 0
    assert app.get(f"/drive/files/{doc['id']}", headers=other).status_code == 404
    assert app.patch(f"/drive/files/{doc['id']}", json={"tags": []}, headers=other).status_code == 404
    assert app.delete(f"/drive/folders/{folder['id']}", headers=other).status_code == 404
    moved = app.post("/documents", files={"file": ("b.txt", b"x")}, params={"folder_id": folder["id"]}, headers=other)
    assert moved.status_code == 404
    mine = app.get(f"/drive/files/{doc['id']}", headers=acme).json()
    assert mine["owner"]["principal"] == "platform-admin" and mine["path"][0]["name"] == "Bí mật"
    assert app.get("/drive").status_code == 401


def test_viewers_cannot_change_anything(tmp_path):
    app = make_app(tmp_path, admin_bootstrap_key="s3cret", auth_mode="enterprise")
    key = app.post("/admin/api-keys", json={"name": "Thu Hà", "role": "viewer"}, headers=ADMIN).json()["api_key"]
    viewer = {"X-API-Key": key}
    doc = upload(app, "a.txt", b"x", headers=ADMIN)
    assert app.get("/drive", headers=viewer).status_code == 200
    assert app.get("/drive/settings", headers=viewer).json()["me"]["name"] == "Thu Hà"
    for response in (
        app.post("/drive/folders", json={"name": "a", "bank_id": "default"}, headers=viewer),
        app.patch(f"/drive/files/{doc['id']}", json={"tags": []}, headers=viewer),
        app.post("/drive/trash/empty", headers=viewer),
        app.patch("/drive/spaces/default", json={"index_enabled": False}, headers=viewer),
    ):
        assert response.status_code == 403


# --- S3 and web sources -----------------------------------------------------------------------


def test_folders_and_spaces_are_mirrored_to_s3_and_restored(tmp_path):
    s3 = FakeS3()
    app = make_app(tmp_path / "old", s3.blobs())
    top = new_folder(app, "Sổ tay")
    child = new_folder(app, "Con", top["id"])
    doc = upload(app, "a.txt", b"kept", folder_id=child["id"])
    app.patch("/drive/spaces/default", json={"index_enabled": False})
    assert f"t/default/drive/folders/{top['id']}.json" in s3.objects
    assert "t/default/drive/spaces/default.json" in s3.objects
    assert not [key for key in s3.objects if "/sources/" in key]

    fresh = make_app(tmp_path / "new", s3.blobs())
    settings = Settings(_env_file=None, data_dir=tmp_path / "new")
    counts = reindex_catalog(settings, s3.store())
    assert (counts["folders"], counts["spaces"], counts["documents"], counts["sources"]) == (2, 1, 1, 0)
    file = detail(fresh, doc["id"])
    assert [p["name"] for p in file["path"]] == ["Sổ tay", "Con"]
    assert listing(fresh)["space"]["index_enabled"] is False

    fresh.delete(f"/drive/folders/{top['id']}")
    assert not [key for key in s3.objects if "/drive/folders/" in key]


def test_migrating_to_s3_copies_folders(tmp_path):
    app = make_app(tmp_path)
    folder = new_folder(app, "Cục bộ")
    upload(app, "a.txt", b"local", folder_id=folder["id"])
    s3 = FakeS3()
    assert migrate_blobs(Settings(_env_file=None, data_dir=tmp_path), s3.store())["migrated"] == 1
    assert f"t/default/drive/folders/{folder['id']}.json" in s3.objects


class Pages:
    """A fetcher that serves one page."""

    def __init__(self):
        self.text = "Trang một về Qdrant."

    def fetch(self, url, **_cache):
        return FetchResult(url=url, status=200, content=self.text.encode(), content_type="text/plain")


def test_web_pages_land_in_their_folder_and_stay_where_moved(app):
    pipeline = app.pipeline
    source = WebSource(id="s1", root_url="https://example.com/a", created_by="local-dev")
    WebSourceStore(pipeline.store).save(source)
    pages = Pages()
    crawler = WebCrawler(pipeline, pages, PipelineConfig(parser="text", chunker="fixed"))
    assert crawler.crawl("s1")["added"] == 1
    (folder,) = app.get("/drive/folders").json()
    assert folder["name"] == "Trang web" and folder["file_count"] == 1
    (file,) = listing(app, folder_id=folder["id"])["files"]

    app.patch(f"/drive/files/{file['id']}", json={"folder_id": None, "tags": ["đọc"]})
    app.delete(f"/drive/folders/{folder['id']}")
    pages.text = "Trang một đã đổi."
    assert crawler.crawl("s1")["updated"] == 1
    moved = detail(app, file["id"])
    assert (moved["folder_id"], moved["version_count"], moved["tags"]) == (None, 2, ["đọc"])
    assert app.get("/drive/folders").json() == []  # not made again for a page that already exists


def test_a_missing_docling_fails_the_run_with_a_reason(tmp_path, monkeypatch):
    from memory_lab.documents.parsers import adapters

    def missing(_name):
        raise adapters.PackageNotFoundError("docling")

    monkeypatch.setattr(adapters, "version", missing)
    monkeypatch.setattr(adapters, "_CACHED_CONVERTER", None)
    monkeypatch.setitem(__import__("sys").modules, "docling.document_converter", None)
    assert adapters.DoclingParser().version == "not-installed"
    with pytest.raises(RuntimeError, match="Docling"):
        adapters.DoclingParser().parse(tmp_path / "a.pdf")
