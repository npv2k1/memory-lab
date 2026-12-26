"""Drive under concurrency, partial failures and bulk work, and the rules that keep files where they belong."""

import threading

import pytest

from memory_lab.documents.pipeline import service as pipeline_service
from memory_lab.documents.web.sources import normalize_url
from memory_lab.drive import activity
from memory_lab.drive import service as drive_service
from memory_lab.storage.filesystem.folders import FolderStore
from memory_lab.storage.filesystem.store import FileStore
from tests.s3_fake import FakeS3
from tests.test_drive import make_app
from tests.test_drive_access import (
    ADMIN,
    NOBODY,
    READ_ONLY,
    app,
    new_folder,
    ok,
    process,
    searched,
    share,
    upload,
    zipped,
)
from tests.test_web_sources import Site, html, run_jobs

__all__ = ["app"]  # the fixture


def files(app, who, **params):
    return ok(app.get("/drive", params=params, headers=who))["files"]


def trashed(app, who):
    return sorted(d["id"] for d in ok(app.get("/documents", params={"status": "trashed"}, headers=who)))


class Meanwhile:
    """Runs a request on another thread and tells whether it had to wait."""

    def __init__(self, request):
        self.response = None
        self.thread = threading.Thread(target=lambda: setattr(self, "response", request()))
        self.thread.start()

    def waited(self, seconds=0.5):
        self.thread.join(seconds)
        return self.thread.is_alive()

    def result(self):
        self.thread.join(20)
        return self.response


# --- Arrivals while a folder is deleted --------------------------------------------------


def test_an_upload_into_a_folder_deleted_meanwhile_does_not_end_up_public(app, monkeypatch):
    folder = new_folder(app, app.owner, "private")
    share(app, app.owner, "folders", folder["id"], NOBODY)
    write, copying, deleted = app.pipeline.store.write, threading.Event(), threading.Event()

    def slow_copy(key, value):
        if key.endswith("raw"):
            copying.set()
            assert deleted.wait(10)
        return write(key, value)

    monkeypatch.setattr(app.pipeline.store, "write", slow_copy)
    upload_now = Meanwhile(lambda: app.post(
        "/documents", files={"file": ("salary.md", b"salaries")}, params={"folder_id": folder["id"]},
        headers=app.owner,
    ))
    assert copying.wait(10)
    ok(app.delete(f"/drive/folders/{folder['id']}", headers=app.owner))  # not held up by the copy
    deleted.set()
    assert upload_now.result().status_code == 404
    assert files(app, app.owner) == files(app, app.other) == []
    assert not list(app.pipeline.store.root.glob("documents/*")) and not list(app.pipeline.store.root.glob("staging/*"))


@pytest.mark.parametrize("arrival", ["upload", "move"])
def test_nothing_arrives_between_the_check_and_the_delete(app, monkeypatch, arrival):
    folder = new_folder(app, app.owner, "private")
    share(app, app.owner, "folders", folder["id"], NOBODY)
    elsewhere = upload(app, app.owner, "mine.md", b"mine")
    share(app, app.owner, "files", elsewhere["id"], NOBODY)
    trash, started = app.pipeline.trash_files, []

    def meanwhile():
        if arrival == "upload":
            return app.post("/documents", files={"file": ("late.md", b"late")}, params={"folder_id": folder["id"]},
                            headers=app.owner)
        return app.patch(f"/drive/files/{elsewhere['id']}", json={"folder_id": folder["id"]}, headers=app.owner)

    def trash_while_something_arrives(*args, **options):
        started.append(Meanwhile(meanwhile))
        assert started[0].waited()
        return trash(*args, **options)

    monkeypatch.setattr(app.pipeline, "trash_files", trash_while_something_arrives)
    ok(app.delete(f"/drive/folders/{folder['id']}", headers=app.owner))
    assert started[0].result().status_code == 404
    assert [f["id"] for f in files(app, app.owner)] == [elsewhere["id"]]
    assert files(app, app.other) == []


def test_no_folder_is_made_inside_a_deleted_one(app):
    records = FolderStore(app.pipeline.store)
    with pytest.raises(FileNotFoundError):
        records.ensure("inner", "0" * 32, "default", "someone")
    assert records.folders() == {}


# --- A delete that fails half way ---------------------------------------------------------


def shared_folder_with(app, count):
    folder = new_folder(app, app.owner, "project")
    share(app, app.owner, "folders", folder["id"], {"everyone": "none", "people": {app.other_id: "view"}})
    docs = [upload(app, app.owner, f"{i}.md", f"alpha {i}".encode(), folder_id=folder["id"]) for i in range(count)]
    for doc in docs:
        process(app, app.owner, doc)
    return folder, docs


def test_a_failed_delete_copies_no_sharing_and_can_be_repeated(app, monkeypatch):
    folder, (doc,) = shared_folder_with(app, 1)
    with monkeypatch.context() as patch:
        patch.setattr(app.pipeline.index, "set_payload", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
        with pytest.raises(RuntimeError):
            app.delete(f"/drive/folders/{folder['id']}", headers=app.owner)
    assert ok(app.get(f"/drive/files/{doc['id']}/access", headers=app.owner))["access"] is None
    share(app, app.owner, "folders", folder["id"], NOBODY)  # still what decides for the file
    assert app.get(f"/drive/files/{doc['id']}", headers=app.other).status_code == 404
    assert ok(app.delete(f"/drive/folders/{folder['id']}", headers=app.owner))["trashed_files"] == 1


def test_files_trashed_before_a_failure_keep_their_sharing_and_the_rest_stay_untouched(app, monkeypatch):
    folder, docs = shared_folder_with(app, 3)
    monkeypatch.setattr(pipeline_service, "BULK_BATCH", 1)
    set_payload, calls = app.pipeline.index.set_payload, []

    def fail_second(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise RuntimeError("down")
        return set_payload(*args, **kwargs)

    monkeypatch.setattr(app.pipeline.index, "set_payload", fail_second)
    with pytest.raises(RuntimeError):
        app.delete(f"/drive/folders/{folder['id']}", headers=app.owner)
    first, *rest = sorted(doc["id"] for doc in docs)
    assert trashed(app, app.owner) == [first]
    store = app.pipeline.store
    assert store.versions(first)[0].access is not None
    assert [store.versions(i)[0].access for i in rest] == [None, None]
    assert ok(app.delete(f"/drive/folders/{folder['id']}", headers=app.owner))["trashed_files"] == 2
    assert trashed(app, app.owner) == sorted([first, *rest])
    assert all(store.versions(i)[0].access.people[app.other_id] == "view" for i in [first, *rest])


def test_metadata_that_cannot_be_saved_leaves_the_file_searchable(app, monkeypatch):
    folder, (doc,) = shared_folder_with(app, 1)
    with monkeypatch.context() as patch:
        patch.setattr(app.pipeline.store, "save_document", lambda *a, **k: (_ for _ in ()).throw(OSError("full")))
        with pytest.raises(OSError):
            app.delete(f"/drive/folders/{folder['id']}", headers=app.owner)
    assert [h["chunk"]["document_id"] for h in searched(app, app.owner, "alpha")] == [doc["id"]]
    assert [h["chunk"]["document_id"] for h in searched(app, app.owner, "alpha", "dense")] == [doc["id"]]


# --- Bulk work does its scans once --------------------------------------------------------


def counted(monkeypatch, owner, name):
    original, calls = getattr(owner, name), []

    def count(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, count)
    return calls


def test_bulk_delete_and_empty_trash_touch_each_index_once(app, monkeypatch):
    folder, _docs = shared_folder_with(app, 5)
    scans = counted(monkeypatch, app.pipeline, "_runs_by_document")
    payloads = counted(monkeypatch, app.pipeline.sparse_index, "set_payload")
    deletes = counted(monkeypatch, app.pipeline.sparse_index, "delete_by_filter")
    ok(app.delete(f"/drive/folders/{folder['id']}", headers=app.owner))
    assert (len(scans), len(payloads)) == (1, 1)
    assert ok(app.post("/drive/trash/empty", headers=app.owner)) == {"purged": 5}
    assert (len(scans), len(deletes)) == (2, 1)
    assert searched(app, app.owner, "alpha") == []
    assert not list(app.pipeline.store.root.glob("documents/*")) and not list(app.pipeline.store.root.glob("runs/*"))


def test_extraction_reads_the_quota_usage_once_and_stays_inside_it(app, monkeypatch):
    archive = upload(app, app.owner, "a.zip", zipped(**{f"e{i}__md": f"entry {i}".encode() for i in range(6)}))
    store = app.pipeline.store
    store.limits = lambda: {"max_documents": 4, "max_storage_bytes": 10**9}
    scans = counted(monkeypatch, store, "usage")
    result = ok(app.post(f"/drive/files/{archive['id']}/extract", headers=app.owner), 201)
    assert result["files"] == 3 and len(result["skipped"]) == 3
    assert len(scans) <= 2  # the entries, and the listing of the new folder
    assert len(store.files()) == 4
    over = app.post("/documents", files={"file": ("n.md", b"new")}, headers=app.owner)
    assert over.status_code >= 400  # the next request looks again


def test_emptying_the_trash_keeps_an_original_that_another_file_uses(tmp_path):
    s3 = FakeS3()
    app = make_app(tmp_path, s3.blobs())
    params = [{}, {"bank_id": "work"}]
    docs = [app.post("/documents", files={"file": ("a.md", b"same")}, params=p).json() for p in params]
    app.delete(f"/documents/{docs[0]['id']}")
    assert app.post("/drive/trash/empty").json() == {"purged": 1}
    assert docs[1]["storage_key"] in s3.objects
    app.delete(f"/documents/{docs[1]['id']}")
    assert app.post("/drive/trash/empty").json() == {"purged": 1}
    assert docs[1]["storage_key"] not in s3.objects


# --- The web folder ----------------------------------------------------------------------


@pytest.mark.parametrize("policy", [NOBODY, READ_ONLY])
def test_web_pages_never_go_into_a_folder_their_adder_may_not_write_to(app, policy):
    pytest.importorskip("trafilatura")
    theirs = new_folder(app, app.other, "Trang web")
    share(app, app.other, "folders", theirs["id"], policy)
    url = "https://example.com/docs"
    site = Site({url: html("Docs", links=["/more"]), "https://example.com/more": html("More", body="Other words. " * 40)})
    app.app.state.job_queue.fetcher_factory = lambda _settings: site.fetcher()
    app.queue, app.registry = app.app.state.job_queue, app.app.state.registry
    created = ok(app.post("/sources/web", json={"url": url, "max_depth": 1}, headers=app.owner), 202)
    (job,) = run_jobs(app)
    assert job["status"] == "completed" and job["result"]["added"] == 2, job
    pages = ok(app.get(f"/sources/{created['source']['id']}", headers=app.owner))["pages"]
    assert normalize_url(url) in str(pages)
    mine = [f for f in ok(app.get("/drive/folders", headers=app.owner)) if f["id"] != theirs["id"]]
    assert len(mine) == 1 and mine[0]["my_access"] == "edit" and mine[0]["file_count"] == 2
    # Numbered only when the adder can see the other one: a number would tell of a hidden folder.
    assert mine[0]["name"] == ("Trang web" if policy == NOBODY else "Trang web (2)")
    assert files(app, app.other, folder_id=theirs["id"]) == []


def test_an_admin_may_add_web_pages_to_a_space_others_only_read(app):
    pytest.importorskip("trafilatura")
    private = new_folder(app, app.other, "Trang web")
    share(app, app.other, "folders", private["id"], NOBODY)
    share(app, ADMIN, "spaces", "default", READ_ONLY)
    url = "https://example.com/docs"
    site = Site({url: html("Docs", links=["/more"]), "https://example.com/more": html("More", body="Other words. " * 40)})
    app.app.state.job_queue.fetcher_factory = lambda _settings: site.fetcher()
    app.queue, app.registry = app.app.state.job_queue, app.app.state.registry
    assert app.post("/sources/web", json={"url": url}, headers=app.owner).status_code == 403
    ok(app.post("/sources/web", json={"url": url, "max_depth": 1}, headers=ADMIN), 202)
    (job,) = run_jobs(app)
    assert job["status"] == "completed" and job["result"]["added"] == 2, job
    pages = files(app, app.owner, recursive=True)  # readable by all, so not in the private folder
    assert len(pages) == 2 and len({page["folder_id"] for page in pages}) == 1


# --- The same content again --------------------------------------------------------------


def test_content_of_an_old_version_becomes_a_file_of_its_own(app):
    first = upload(app, app.owner, "template.md", b"blank")
    url = f"/drive/files/{first['id']}/versions"
    ok(app.post(url, files={"file": ("x.md", b"filled in")}, headers=app.owner), 201)
    copy = upload(app, app.owner, "template-q2.md", b"blank")
    assert copy["id"] != first["id"] and copy["filename"] == "template-q2.md"
    assert upload(app, app.owner, "again.md", b"blank")["id"] == copy["id"]  # that is now its current content
    assert sorted(f["filename"] for f in files(app, app.owner)) == ["template-q2.md", "template.md"]
    back = ok(app.post(url, files={"file": ("x.md", b"blank")}, headers=app.owner), 201)  # on purpose: allowed
    assert (back["id"], back["version"], back["version_count"]) == (first["id"], first["version"], 2)
    ok(app.delete(f"/documents/{copy['id']}", headers=app.owner))
    ok(app.delete(f"/documents/{first['id']}", headers=app.owner))
    revived = upload(app, app.owner, "template.md", b"blank")
    assert revived["id"] == first["id"] and revived["status"] == "active"


def test_the_first_content_of_a_file_whose_first_version_was_purged_is_a_new_file(app):
    first = upload(app, app.owner, "a.md", b"one")
    url = f"/drive/files/{first['id']}/versions"
    ok(app.post(url, files={"file": ("a.md", b"two")}, headers=app.owner), 201)
    ok(app.delete(f"/documents/{first['id']}", params={"version": first["version"], "purge": True}, headers=ADMIN))
    again = upload(app, app.owner, "a.md", b"one")
    assert again["id"] != first["id"]
    assert ok(app.get(f"/drive/files/{first['id']}", headers=app.owner))["version_count"] == 1


# --- Citations ---------------------------------------------------------------------------


def hit(document="d" * 64, chunk="c1"):
    return {"document_id": document, "chunk_id": chunk, "chunk_index": 0, "heading": "h"}


def test_citations_are_appended_and_cut_back_now_and_then(tmp_path, monkeypatch):
    store = FileStore(tmp_path)
    monkeypatch.setattr(activity, "MAX_CITATIONS", 5)
    monkeypatch.setattr(activity, "COMPACT_BYTES", 1200)
    path = store.path(activity.CITATIONS_KEY)
    activity.record_citations(store, "a", "q0", [hit()])
    one = path.stat().st_size
    activity.record_citations(store, "a", "q1", [hit()])
    assert path.read_bytes()[:one].count(b"\n") == 1 and path.stat().st_size > one  # appended
    for number in range(2, 40):
        activity.record_citations(store, "a", f"q{number}", [hit()])
        assert path.stat().st_size <= 1200
    mine = activity.citations(store, "a", "d" * 64)
    assert mine[0]["query"] == "q39" and 1 < len(mine) <= 5
    assert activity.citations(store, "b", "d" * 64) == []


def test_a_cut_off_citation_line_costs_only_itself(tmp_path):
    store = FileStore(tmp_path)
    activity.record_citations(store, "a", "before", [hit()])
    with store.path(activity.CITATIONS_KEY).open("ab") as log:
        log.write(b'{"actor": "a", "hits": [{"document_id": "' + b"d" * 64)
    activity.record_citations(store, "a", "after", [hit()])
    assert [c["query"] for c in activity.citations(store, "a", "d" * 64)] == ["after", "before"]


# --- The trash says what the caller may do ------------------------------------------------


def test_trashed_records_say_whether_the_caller_may_restore_or_delete_them(app):
    doc = upload(app, app.owner, "a.md", b"one")
    share(app, app.owner, "files", doc["id"], READ_ONLY)
    ok(app.delete(f"/documents/{doc['id']}", headers=app.owner))

    def mine(who):
        return [d["my_access"] for d in ok(app.get("/documents", params={"status": "trashed"}, headers=who))]

    assert (mine(app.owner), mine(app.other), mine(ADMIN)) == (["edit"], ["view"], ["edit"])
    assert app.post(f"/documents/{doc['id']}/restore", headers=app.other).status_code == 403


# --- Lock order ---------------------------------------------------------------------------


def test_a_folder_delete_does_not_deadlock_with_a_writer_holding_one_of_its_files(app, monkeypatch):
    """A transcript is saved under the lock of its recording and then needs the space, as ingest does."""
    folder, docs = shared_folder_with(app, 2)
    monkeypatch.setattr(pipeline_service, "BULK_BATCH", 1)
    monkeypatch.setattr(drive_service, "FILE_PATIENCE_S", 0.1)
    store = app.pipeline.store
    held, release = threading.Event(), threading.Event()

    def save_while_holding_a_file():
        with store.lock(max(doc["id"] for doc in docs)):  # the second batch: the first is trashed by then
            held.set()
            assert release.wait(10)
            store.ingest("t.md", b"text")

    writer = threading.Thread(target=save_while_holding_a_file, daemon=True)
    writer.start()
    assert held.wait(10)
    delete = Meanwhile(lambda: app.delete(f"/drive/folders/{folder['id']}", headers=app.owner))
    assert delete.waited()
    release.set()
    writer.join(10)
    assert not writer.is_alive()
    assert ok(delete.result())["trashed_files"] == 2
