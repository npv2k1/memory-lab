"""The language of a file, and its translation into Vietnamese beside it (UC10)."""

import json
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest
from apple_fixtures import png
from test_insights import NOBODY, READ_ONLY, FakeLLM, add, analyze, build, listed, ok, read, reprocess, work

from memory_lab.core.models import PipelineConfig
from memory_lab.documents.web.crawler import GONE_AFTER, WebCrawler
from memory_lab.documents.web.fetcher import FetchError, FetchResult
from memory_lab.documents.web.sources import WebSource, WebSourceStore
from memory_lab.drive import translate
from memory_lab.drive.transcribe import save_transcript
from memory_lab.observability import action_log
from memory_lab.storage.filesystem.store import FileStore

ENGLISH = (
    "# Delivery notes\n\nThe order AB-12345 ships to the warehouse on 15/03/2026 and costs 1,250,000 VND.\n\n"
    "## Contact\n\n- Write to sales@example.com today\n- See https://example.com/a/b?x=1&y=2 for details\n\n"
    "| Item | Price |\n|---|---|\n| Blue pen | $1,234.56 |\n\n```\nkeep this code = 1\n```\n"
).encode()


class FakeTranslator(FakeLLM):
    """Marks each translated text with "«vi»", so that what was translated shows."""

    def __init__(self, **options):
        super().__init__(**options)
        self.language = "en"
        self.pairs = {"en": "installed", "fr": "supported"}
        self.batches: list[list[str]] = []
        self.fail_after: int | None = None  # batches that succeed before the server fails
        self.mangle = False  # loses the placeholders

    def __call__(self, request):
        path = request.url.path
        if path == "/v1/translation/languages":
            source = parse_qs(request.url.query.decode())["source"][0]
            languages = [{"code": "vi", "status": self.pairs.get(source, "unsupported")}]
            return httpx.Response(200, json={"success": True, "data": {"languages": languages}})
        if path == "/v1/translation/translate":
            body = json.loads(request.content)
            assert body["target"] == "vi" and "autoDownload" not in body
            if self.fail_after is not None and len(self.batches) >= self.fail_after:
                return httpx.Response(503, json={"success": False, "error": {"code": "unavailable"}})
            self.batches.append(body["texts"])
            texts = [t.replace("⟦", "(").replace("⟧", ")") if self.mangle else t for t in body["texts"]]
            units = [{"sourceText": t, "targetText": f"«vi» {out}"} for t, out in zip(body["texts"], texts)]
            return httpx.Response(200, json={"success": True, "data": {"translations": units}})
        return super().__call__(request)


def world(tmp_path, content=ENGLISH, name="notes.md", **params):
    app = build(tmp_path, FakeTranslator())
    app.doc = add(app, name, content, **params)
    work(app)
    return app


def status(app, doc=None, who=None):
    return ok(app.get(f"/drive/files/{(doc or app.doc)['id']}/translation", headers=who or app.owner))


def start(app, who=None, doc=None):
    return app.post(f"/drive/files/{(doc or app.doc)['id']}/translation", headers=who or app.owner)


def translated(app):
    ok(start(app), 202)
    jobs = work(app)
    assert [j["status"] for j in jobs if j["job_type"] == "translate"] == ["completed"], jobs
    return detail(app, status(app)["translation"]["file_id"])


def detail(app, identity, who=None):
    return ok(app.get(f"/drive/files/{identity}", headers=who or app.owner))


def text(app, file):
    url = f"/documents/{file['id']}/versions/{file['version']}/source"
    response = app.get(url, headers=app.owner)
    assert response.status_code == 200
    return response.text


def files(app):
    return listed(app, recursive=True)


def test_the_language_is_recorded_and_the_listing_filters_by_it(tmp_path):
    app = world(tmp_path)
    assert read(app, app.doc)["insights"]["language"] == "en"
    app.fake.language = "vi"
    add(app, "ghi-chu.md", "Ghi chú nội bộ về việc giao hàng cho kho trong tuần này.".encode())
    work(app)
    assert listed(app, language="en") == ["notes.md"] and listed(app, language="vi") == ["ghi-chu.md"]
    assert listed(app, language="fr") == [] and listed(app, app.other, language="en") == ["notes.md"]
    ok(app.put(f"/drive/files/{app.doc['id']}/access", json={"access": NOBODY}, headers=app.owner))
    assert listed(app, app.other, language="en") == []


def test_a_translation_is_a_markdown_file_beside_its_source(tmp_path):
    app = build(tmp_path, FakeTranslator())
    folder = ok(app.post("/drive/folders", json={"name": "Kho", "bank_id": "default"}, headers=app.owner), 201)
    app.doc = add(app, "notes.md", ENGLISH, folder_id=folder["id"])
    work(app)
    assert status(app) == {
        "available": True, "language": "en", "translatable": True, "job": None, "translation": None, "source": None,
    }
    file = translated(app)
    assert (file["filename"], file["folder_id"], file["tags"]) == ("notes.vi.md", folder["id"], ["bản dịch"])
    found = text(app, file)
    header, body = found.split("\n\n", 1)
    assert header.startswith("> Bản dịch máy") and "“notes.md”" in header and "phiên bản 1" in header
    assert app.doc["version"][:12] in header and "tiếng Anh" in header
    assert body == (
        "# «vi» Delivery notes\n\n"
        "«vi» The order AB-12345 ships to the warehouse on 15/03/2026 and costs 1,250,000 VND.\n\n"
        "## «vi» Contact\n\n- «vi» Write to sales@example.com today\n"
        "- «vi» See https://example.com/a/b?x=1&y=2 for details\n\n"
        "| «vi» Item | «vi» Price |\n|---|---|\n| «vi» Blue pen | $1,234.56 |\n\n```\nkeep this code = 1\n```\n"
    )
    sent = json.dumps(app.fake.batches)
    for kept in ("AB-12345", "sales@example.com", "https://example.com", "1,250,000", "keep this code"):
        assert kept not in sent
    assert file["search"]["state"] == "searchable"
    # Never analysed or translated by itself.
    assert read(app, file)["job"] is None and read(app, file)["insights"] is None
    assert not status(app, file)["translatable"] and start(app, doc=file).status_code == 422
    assert status(app, file)["source"] == {"file_id": app.doc["id"], "outdated": False}
    logged = json.dumps(action_log.query(limit=10000), ensure_ascii=False, default=str)
    assert "warehouse" not in logged and "Delivery" not in logged


def test_protected_values_survive_a_translator_that_loses_the_placeholders(tmp_path):
    app = world(tmp_path)
    app.fake.mangle = True
    found = text(app, translated(app))
    for kept in ("AB-12345", "15/03/2026", "1,250,000", "sales@example.com", "https://example.com/a/b?x=1&y=2"):
        assert kept in found
    assert "⟦" not in found and "(0)" not in found


def test_asking_again_for_the_same_version_makes_no_second_file(tmp_path):
    app = world(tmp_path)
    first = translated(app)
    batches = len(app.fake.batches)
    job = ok(start(app), 202)
    assert job["status"] == "completed" and work(app) == [] and len(app.fake.batches) == batches
    assert files(app) == ["notes.md", "notes.vi.md"] and detail(app, first["id"])["version_count"] == 1
    # A translation in the trash comes back when asked for again.
    ok(app.delete(f"/documents/{first['id']}", headers=app.owner))
    assert status(app)["translation"] is None
    assert translated(app)["id"] == first["id"]


def test_a_new_version_makes_the_translation_outdated(tmp_path):
    app = world(tmp_path)
    first = translated(app)
    newer = ok(app.post(
        f"/drive/files/{app.doc['id']}/versions",
        files={"file": ("notes.md", ENGLISH + b"\nOne more line for the warehouse.\n")}, headers=app.owner,
    ), 201)
    app.doc = {**app.doc, "version": newer["version"]}
    reprocess(app, app.doc)
    work(app)
    assert status(app)["translation"] == {"file_id": first["id"], "outdated": True}
    assert status(app, first)["source"] == {"file_id": app.doc["id"], "outdated": True}
    second = translated(app)
    assert second["id"] == first["id"] and second["version_count"] == 2
    assert "phiên bản 2" in text(app, second) and "One more line" in text(app, second)
    assert status(app)["translation"] == {"file_id": first["id"], "outdated": False}


def test_a_source_that_goes_back_to_older_content_is_translated_again(tmp_path):
    app = world(tmp_path)
    original = app.doc["version"]
    translated(app)
    for content in (ENGLISH + b"\nOne more line for the warehouse.\n", ENGLISH):
        newer = ok(app.post(
            f"/drive/files/{app.doc['id']}/versions", files={"file": ("notes.md", content)}, headers=app.owner
        ), 201)
        app.doc = {**app.doc, "version": newer["version"]}
        reprocess(app, app.doc)
        work(app)
        assert status(app)["translation"]["outdated"]
        file = translated(app)
        assert not status(app)["translation"]["outdated"]
    assert app.doc["version"] == original and "One more line" not in text(app, file)
    assert files(app) == ["notes.md", "notes.vi.md"]


def test_a_partial_failure_creates_no_file_and_can_be_retried(tmp_path):
    paragraphs = "\n\n".join(f"This is paragraph number {i} of the long report." for i in range(150))
    app = world(tmp_path, paragraphs.encode(), "long.md")
    app.fake.fail_after = 1
    ok(start(app), 202)
    assert [j["status"] for j in work(app)] == ["failed"]
    assert status(app)["job"]["status"] == "failed" and status(app)["translation"] is None
    assert files(app) == ["long.md"]
    app.fake.fail_after = None
    found = text(app, translated(app))
    assert found.index("number 0 ") < found.index("number 99 ") < found.index("number 149 ")


def test_a_pair_that_is_not_installed_fails_with_its_name(tmp_path):
    app = world(tmp_path)
    app.fake.language = "fr"
    ok(analyze(app, app.doc), 202)
    work(app)
    assert status(app)["translatable"]
    ok(start(app), 202)
    job = work(app)[0]
    assert job["status"] == "failed" and "chưa cài" in job["error"] and "tiếng Pháp" in job["error"]
    assert app.fake.batches == [] and files(app) == ["notes.md"]


@pytest.mark.parametrize("language", ["vi", "nb", None])
def test_only_another_supported_language_is_offered(tmp_path, language):
    app = build(tmp_path, FakeTranslator())
    app.fake.language = language
    app.doc = add(app, "notes.md", ENGLISH)
    work(app)
    assert not status(app)["translatable"]
    assert start(app).status_code == 422 and work(app) == []


def test_a_scan_is_translated_from_what_was_read(tmp_path):
    from apple_fixtures import note

    fake = FakeTranslator()
    fake.answers["documents"] = [
        note("t", "title", "Safety rules", at=(0.1, 0.05, 0.5, 0.05)),
        note("p", "paragraph", "Wear a helmet inside the warehouse at all times.", at=(0.1, 0.3, 0.8, 0.05)),
    ]
    app = build(tmp_path, fake)
    app.doc = add(app, "rules.png", png())
    work(app)
    found = text(app, translated(app))
    assert found.index("# «vi» Safety rules") < found.index("«vi» Wear a helmet")


def test_the_translation_follows_the_sharing_and_the_folder_of_its_source(tmp_path):
    app = world(tmp_path)
    file = translated(app)
    access = f"/drive/files/{app.doc['id']}/access"
    seen = lambda: app.get(f"/drive/files/{file['id']}", headers=app.other).status_code  # noqa: E731
    ok(app.put(access, json={"access": NOBODY}, headers=app.owner))
    assert seen() == 404 and app.get(f"/drive/files/{app.doc['id']}/translation", headers=app.other).status_code == 404
    ok(app.put(access, json={"access": None}, headers=app.owner))
    assert seen() == 200
    body = {"name": "Kín", "bank_id": "default"}
    folder = ok(app.post("/drive/folders", json=body, headers=app.owner), 201)
    ok(app.put(f"/drive/folders/{folder['id']}/access", json={"access": NOBODY}, headers=app.owner))
    ok(app.patch(f"/drive/files/{app.doc['id']}", json={"folder_id": folder["id"]}, headers=app.owner))
    assert detail(app, file["id"])["folder_id"] == folder["id"] and seen() == 404


def test_only_someone_who_may_write_the_file_can_ask(tmp_path):
    app = world(tmp_path)
    assert start(app, app.viewer).status_code == 403
    ok(app.put(f"/drive/files/{app.doc['id']}/access", json={"access": READ_ONLY}, headers=app.owner))
    assert start(app, app.other).status_code == 403
    assert work(app) == []


# --- One place, one access: recording -> transcript -> translation ---


def recording(tmp_path):
    """(app, [recording, transcript, translation of the transcript]), all in the root of the space."""
    app = build(tmp_path, FakeTranslator())
    source = add(app, "call.wav", b"RIFF\x00\x00\x00\x00WAVE", process=False)
    client = SimpleNamespace(transcribe=lambda *_a, **_k: "The warehouse opens at nine on Monday morning.")
    services = app.app.state.registry.default_services
    transcript = save_transcript(services, client, source["id"], source["version"]).model_dump()
    reprocess(app, transcript)
    ok(analyze(app, transcript), 202)
    work(app)
    app.doc = transcript
    translation = translated(app)
    return app, [source, transcript, translation]


def seen(app, files, who=None):
    return [app.get(f"/drive/files/{f['id']}", headers=who or app.other).status_code for f in files]


def folders_of(app, files):
    return {detail(app, f["id"])["folder_id"] for f in files}


def folder(app, name, access=None):
    made = ok(app.post("/drive/folders", json={"name": name, "bank_id": "default"}, headers=app.owner), 201)
    if access:
        ok(app.put(f"/drive/folders/{made['id']}/access", json={"access": access}, headers=app.owner))
    return made["id"]


def share(app, doc, policy, who=None):
    return app.put(f"/drive/files/{doc['id']}/access", json={"access": policy}, headers=who or app.owner)


def move(app, doc, folder_id, who=None):
    return app.patch(f"/drive/files/{doc['id']}", json={"folder_id": folder_id}, headers=who or app.owner)


@pytest.mark.parametrize("level", [0, 1])  # the recording, then the transcript
def test_sharing_reaches_the_whole_chain(tmp_path, level):
    app, files = recording(tmp_path)
    assert seen(app, files) == [200, 200, 200]
    ok(share(app, files[level], NOBODY))
    assert seen(app, files[level:]) == [404] * (3 - level)
    ok(share(app, files[level], None))
    assert seen(app, files) == [200, 200, 200]


def test_moving_a_recording_moves_what_was_made_of_it(tmp_path):
    app, files = recording(tmp_path)
    closed = folder(app, "Kín", NOBODY)
    ok(move(app, files[0], closed))
    assert folders_of(app, files) == {closed} and seen(app, files) == [404, 404, 404]
    ok(move(app, files[0], None))
    assert folders_of(app, files) == {None} and seen(app, files) == [200, 200, 200]


def test_a_folder_policy_covers_the_whole_chain(tmp_path):
    app, files = recording(tmp_path)
    place = folder(app, "Họp")
    ok(move(app, files[0], place))
    ok(app.put(f"/drive/folders/{place}/access", json={"access": NOBODY}, headers=app.owner))
    assert seen(app, files) == [404, 404, 404]
    # Deleting the folder moves them out with the sharing they inherited.
    ok(app.delete(f"/drive/folders/{place}", headers=app.owner))
    for file in files[1:]:
        assert app.get(f"/drive/files/{file['id']}", headers=app.other).status_code == 404


def test_a_translation_is_not_moved_or_shared_on_its_own(tmp_path):
    app = world(tmp_path)
    file = translated(app)
    place = folder(app, "Khác")
    for response in (move(app, file, place), share(app, file, NOBODY), share(app, file, None)):
        assert response.status_code == 409 and "tệp gốc" in response.json()["detail"], response.text
    assert detail(app, file["id"])["folder_id"] is None and seen(app, [file]) == [200]
    ok(move(app, file, None))  # where it is
    ok(app.patch(f"/drive/files/{file['id']}", json={"filename": "ban-dich.md"}, headers=app.owner))


def test_translating_again_puts_folder_and_access_right_first(tmp_path):
    app = world(tmp_path)
    file = translated(app)
    closed = folder(app, "Kín", NOBODY)
    ok(move(app, app.doc, closed))
    store = app.pipeline.store
    for doc in store.versions(file["id"]):  # as if it had got away
        store.save_document(doc.model_copy(update={"folder_id": None, "access": None}), keep_order=True)
    newer_version(app, ENGLISH + b"\nSecret price for the warehouse.\n")
    written = []
    ingest = app.app.state.registry.default_services.ingestion.ingest

    def watching(*args, **kwargs):
        written.extend(d.folder_id for d in store.versions(file["id"]))
        return ingest(*args, **kwargs)

    app.app.state.registry.default_services.ingestion.ingest = watching
    second = translated(app)
    assert written == [closed] and second["folder_id"] == closed and seen(app, [second]) == [404]


def newer_version(app, content):
    newer = ok(app.post(
        f"/drive/files/{app.doc['id']}/versions", files={"file": ("notes.md", content)}, headers=app.owner
    ), 201)
    app.doc = {**app.doc, "version": newer["version"]}
    reprocess(app, app.doc)
    work(app)
    return newer


# --- Trash follows the source ---


def trash(app, doc, **params):
    return app.delete(f"/documents/{doc['id']}", params=params, headers=app.owner)


def restore(app, doc):
    return app.post(f"/documents/{doc['id']}/restore", headers=app.owner)


def statuses(app, doc):
    return [d.status for d in app.pipeline.store.versions(doc["id"])]


def indexed(app, doc):
    """The status of its chunks in the sparse index, empty when it has none."""
    rows = app.pipeline.sparse_index._load(app.pipeline.namespace).values()
    return {row.get("doc_status", "active") for row in rows if row.get("document_id") == doc["id"]}


def test_a_translation_goes_to_the_trash_and_back_with_its_source(tmp_path):
    app = world(tmp_path)
    file = translated(app)
    assert detail(app, app.doc["id"])["has_translation"] and not detail(app, file["id"])["has_translation"]
    ok(trash(app, app.doc))
    assert statuses(app, file) == ["trashed"] and indexed(app, file) == {"trashed"} and files(app) == []
    rows = ok(app.get("/documents", params={"status": "trashed"}, headers=app.owner))
    assert {r["filename"]: r["has_translation"] for r in rows} == {"notes.md": True, "notes.vi.md": False}
    assert {r["purge_after"] for r in rows} == {rows[0]["purge_after"]}
    # Not on its own while the source is there.
    response = restore(app, file)
    assert response.status_code == 409 and "tệp gốc" in response.json()["detail"]
    ok(restore(app, app.doc))
    assert statuses(app, file) == ["active"] and indexed(app, file) == {"active"}
    assert files(app) == ["notes.md", "notes.vi.md"]


def test_a_translation_trashed_on_its_own_stays_there(tmp_path):
    app = world(tmp_path)
    file = translated(app)
    ok(trash(app, file))
    assert statuses(app, app.doc) == ["active"]
    ok(trash(app, app.doc))
    ok(restore(app, app.doc))
    assert statuses(app, file) == ["trashed"] and files(app) == ["notes.md"]


def test_one_version_in_the_trash_leaves_the_translation(tmp_path):
    app = world(tmp_path)
    file = translated(app)
    original = app.doc["version"]
    newer_version(app, ENGLISH + b"\nOne more line.\n")
    ok(trash(app, app.doc, version=original))
    assert statuses(app, file) == ["active"]
    ok(trash(app, app.doc, version=app.doc["version"]))
    assert statuses(app, file) == ["trashed"]


def test_deleting_the_folder_trashes_both_and_restoring_the_source_brings_both(tmp_path):
    app = build(tmp_path, FakeTranslator())
    place = folder(app, "Kho", READ_ONLY)
    app.doc = add(app, "notes.md", ENGLISH, folder_id=place)
    work(app)
    file = translated(app)
    assert ok(app.delete(f"/drive/folders/{place}", headers=app.owner))["trashed_files"] == 2
    assert statuses(app, app.doc) == statuses(app, file) == ["trashed"]
    ok(restore(app, app.doc))
    assert statuses(app, file) == ["active"] and detail(app, file["id"])["folder_id"] is None
    assert detail(app, file["id"], app.other)["my_access"] == "view"


@pytest.mark.parametrize("how", ["purge", "trash then purge", "empty the trash", "expiry"])
def test_purging_the_source_purges_its_translation(tmp_path, how):
    app = world(tmp_path)
    file = translated(app)
    run = detail(app, file["id"])["search"]["run_id"]
    if how == "purge":
        ok(trash(app, app.doc, purge=True))
    else:
        if how == "expiry":
            app.pipeline.trash_days = 0
        ok(trash(app, app.doc))
        if how == "trash then purge":
            ok(trash(app, app.doc, purge=True))
        elif how == "empty the trash":
            ok(app.post("/drive/trash/empty", headers=app.owner))
        else:
            app.app.state.registry.default_services.pipeline.purge_expired()
    store = app.pipeline.store
    assert store.versions(app.doc["id"]) == [] and store.versions(file["id"]) == []
    assert indexed(app, file) == set() and not store.path(f"runs/{run}").exists()
    assert not store.path(f"drive/translations/{app.doc['id']}.json").exists()


@pytest.mark.parametrize("params", [{}, {"purge": True}])
def test_a_running_translation_writes_nothing_for_a_source_that_is_gone(tmp_path, params):
    app = world(tmp_path)
    real = FakeTranslator.__call__

    def meanwhile(request):
        if request.url.path == "/v1/translation/translate" and app.pipeline.store.versions(app.doc["id"]):
            ok(trash(app, app.doc, **params))
        return real(app.fake, request)

    app.pipeline.swift_ml._transport = httpx.MockTransport(meanwhile)
    ok(start(app), 202)
    assert [j["status"] for j in work(app) if j["job_type"] == "translate"] == ["failed"]
    assert len(list(app.pipeline.store.path("documents").iterdir())) == (0 if params else 1)


def test_a_translation_of_a_transcript_follows_the_transcript(tmp_path):
    app, (source, transcript, translation) = recording(tmp_path)
    ok(trash(app, source))
    assert statuses(app, transcript) == statuses(app, translation) == ["active"]
    ok(trash(app, transcript))
    assert statuses(app, translation) == ["trashed"]


# --- What is translated, and into what ---


def test_indented_code_is_not_sent(tmp_path):
    content = (
        b"Run the following to install the package.\n\n    pip install warehouse\n\n    make all\n\n"
        b"- first step of the list\n\n    this paragraph belongs to the list item\n"
    )
    app = world(tmp_path, content)
    found = text(app, translated(app))
    assert "\n\n    pip install warehouse\n\n    make all\n\n" in found
    sent = json.dumps(app.fake.batches)
    assert "pip install" not in sent and "make all" not in sent and "belongs to the list" in sent


def test_a_pipe_in_a_translated_cell_stays_in_its_cell(tmp_path):
    app = world(tmp_path, b"| Name | Note |\n|---|---|\n| Blue pen | red\\|green ink |\n")
    real = app.fake.__call__

    def piped(request):
        response = real(request)
        if request.url.path == "/v1/translation/translate":
            data = response.json()
            for unit in data["data"]["translations"]:
                unit["targetText"] = unit["targetText"].replace("Blue pen", "Bút | xanh")
            response = httpx.Response(200, json=data)
        return response

    app.pipeline.swift_ml._transport = httpx.MockTransport(piped)
    found = text(app, translated(app))
    assert "| «vi» Bút \\| xanh | «vi» red\\|green ink |" in found


def test_whether_a_file_is_a_translation_does_not_rest_on_its_tags(tmp_path):
    app = world(tmp_path)
    file = translated(app)
    ok(app.patch(f"/drive/files/{file['id']}", json={"tags": []}, headers=app.owner))
    assert not status(app, file)["translatable"] and status(app, file)["source"]["file_id"] == app.doc["id"]
    assert start(app, doc=file).status_code == 422 and move(app, file, folder(app, "Khác")).status_code == 409
    mine = add(app, "mine.md", b"My own notes on the delivery to the warehouse next week.", tags="bản dịch")
    assert [j["job_type"] for j in work(app)] == ["analyze"]
    assert status(app, mine)["translatable"] and status(app, mine)["source"] is None


def test_sources_of_different_types_get_names_that_tell_them_apart(tmp_path):
    app = build(tmp_path, FakeTranslator())
    names = []
    for name in ("report.md", "report.txt"):
        app.doc = add(app, name, f"The report from the warehouse, kept as {name}.".encode())
        work(app)
        names.append(translated(app)["filename"])
    assert names == ["report.vi.md", "report.txt.vi.md"]


def test_a_move_does_not_deadlock_with_a_running_translation(tmp_path):
    """The job holds the transcript and needs the space; the move held the space and wanted the transcript."""
    app, (source, transcript, translation) = recording(tmp_path)
    ok(trash(app, translation, purge=True))  # so that the job writes a new file
    place = folder(app, "Họp")
    services = app.app.state.registry.default_services
    ingest = services.ingestion.ingest
    holding, moving = threading.Event(), threading.Event()

    def meanwhile(*args, **kwargs):
        holding.set()
        assert moving.wait(10)
        time.sleep(0.5)  # for the move to get as far as it can
        return ingest(*args, **kwargs)

    services.ingestion.ingest = meanwhile
    failures = []

    def run(work_):
        try:
            work_()
        except BaseException as exc:  # shown below
            failures.append(exc)

    def move_recording():
        moving.set()
        services.drive.update_file(source["id"], {"folder_id": place})

    threads = [
        threading.Thread(target=run, args=(work_,), daemon=True)
        for work_ in (
            lambda: translate.save_translation(services, transcript["id"], transcript["version"], "en"),
            move_recording,
        )
    ]
    threads[0].start()
    assert holding.wait(10)
    threads[1].start()
    for thread in threads:
        thread.join(15)
    assert not any(thread.is_alive() for thread in threads), "deadlock"
    assert not failures, failures
    made = app.pipeline.store.versions(translate.output_id(transcript["id"]))
    assert [doc.folder_id for doc in made] == [place]


def test_a_transcript_put_elsewhere_stays_there_when_the_recording_moves(tmp_path):
    app, (source, transcript, translation) = recording(tmp_path)
    mine, other = folder(app, "Của tôi"), folder(app, "Họp")
    ok(move(app, transcript, mine))
    assert folders_of(app, [transcript, translation]) == {mine}
    ok(move(app, source, other))
    assert folders_of(app, [source]) == {other} and folders_of(app, [transcript, translation]) == {mine}
    # Back beside the recording, it goes along again.
    ok(move(app, transcript, other))
    ok(move(app, source, None))
    assert folders_of(app, [source, transcript, translation]) == {None}


def test_a_purge_stopped_half_way_can_be_repeated(tmp_path, monkeypatch):
    app = world(tmp_path)
    file = translated(app)
    ok(trash(app, app.doc))
    store = app.pipeline.store
    delete = store.delete_versions

    def stopping(documents):
        delete(documents[:1])
        raise RuntimeError("the process dies here")

    monkeypatch.setattr(store, "delete_versions", stopping)
    with pytest.raises(RuntimeError):
        trash(app, app.doc, purge=True)
    assert store.versions(file["id"]) == [] and store.versions(app.doc["id"])
    monkeypatch.setattr(store, "delete_versions", delete)
    ok(trash(app, app.doc, purge=True))
    assert store.versions(app.doc["id"]) == []


class Page:
    """A fetcher of one page, which can be gone."""

    def __init__(self):
        self.text = "The warehouse opens at nine on Monday morning."
        self.gone = False

    def fetch(self, url, **_cache):
        if self.gone:
            raise FetchError("HTTP 404", 404)
        return FetchResult(url=url, status=200, content=self.text.encode(), content_type="text/plain")


@pytest.mark.parametrize("returns", ["the same", "changed"])
def test_a_web_page_that_returns_brings_its_translation_back(tmp_path, returns):
    app = build(tmp_path, FakeTranslator())
    services = app.app.state.registry.default_services
    WebSourceStore(app.pipeline.store).save(
        WebSource(id="s1", root_url="https://example.com/a", created_by="local-dev")
    )
    page = Page()
    crawler = WebCrawler(app.pipeline, page, PipelineConfig(parser="text", chunker="fixed"))
    crawler.crawl("s1")
    (source,) = WebSourceStore(app.pipeline.store).find("s1").pages.values()
    made = translate.save_translation(services, source.document_id, source.version, "en")
    page.gone = True
    for _ in range(GONE_AFTER):
        crawler.crawl("s1")
    assert statuses(app, {"id": made.id}) == ["trashed"]
    page.gone = False
    if returns == "changed":
        page.text = "The warehouse now opens at ten."
    crawler.crawl("s1")
    assert statuses(app, {"id": made.id}) == ["active"]
    current = services.drive.versions(source.document_id)[-1]
    assert translate.outdated(app.pipeline.store, source.document_id, current.version) is (returns == "changed")


def test_a_new_version_uploaded_onto_a_trashed_file_brings_its_translation_back(tmp_path):
    app = build(tmp_path, FakeTranslator())
    identity = "0b7f1c3e-9a52-4c36-8d0a-2f4b6c1d9e11"
    app.doc = add(app, "notes.md", ENGLISH, document_id=identity)
    work(app)
    file = translated(app)
    ok(trash(app, app.doc))
    add(app, "notes.md", ENGLISH + b"\nOne more line.\n", document_id=identity, process=False)
    assert statuses(app, file) == ["active"]


def test_without_swift_ml_there_is_no_translation(tmp_path):
    app = build(tmp_path)
    app.doc = add(app, "notes.md", ENGLISH)
    assert status(app)["available"] is False and not status(app)["translatable"]
    assert start(app).status_code == 409


@pytest.mark.parametrize("value", [
    "https://example.com/a?b=1&c=2", "http://example.com/x_1.pdf", "sales+vn@example.com.vn", "AB-12345",
    "INV/2026/0007", "MAX_UPLOAD_BYTES", "1,250,000", "1.234,56", "+84 903 123 456", "15/03/2026", "0001234",
    "`pip install demo`", "X9-77/B",
])
def test_what_is_kept_is_never_sent_to_the_translator(value):
    assert translate.protect(f"Please check {value} before shipping.") == ("Please check ⟦0⟧ before shipping.", [value])


@pytest.mark.parametrize("sentence", ["We ship 3 boxes on the 2nd floor.", "A state-of-the-art, well-known tool."])
def test_ordinary_words_are_translated(sentence):
    assert translate.protect(sentence) == (sentence, [])


def test_a_move_locks_only_the_transcripts_that_can_exist(tmp_path, monkeypatch):
    """One lock is an open file: two for every version of a much edited file would run out of them."""
    app, (source, transcript, translation) = recording(tmp_path)
    for number in range(20):
        content = b"RIFF\x00\x00\x00\x00WAVE%d" % number
        ok(app.post(f"/drive/files/{source['id']}/versions", files={"file": ("call.wav", content)}, headers=app.owner), 201)
    taken: list[list[str]] = []
    real = FileStore.lock_all

    def lock_all(self, keys, **options):
        taken.append(list(keys))
        return real(self, keys, **options)

    monkeypatch.setattr(FileStore, "lock_all", lock_all)
    other = folder(app, "Khác")
    ok(move(app, source, other))
    moved = taken[0]
    assert transcript["id"] in moved and translation["id"] in moved and len(moved) <= 6, moved
    assert folders_of(app, [source, transcript, translation]) == {other}


def test_a_trashed_transcript_made_again_brings_its_translation_back(tmp_path):
    app, (source, transcript, translation) = recording(tmp_path)
    ok(trash(app, transcript))
    assert statuses(app, translation) == ["trashed"]
    client = SimpleNamespace(transcribe=lambda *_a, **_k: "The warehouse now opens at ten on Tuesday.")
    services = app.app.state.registry.default_services
    again = save_transcript(services, client, source["id"], source["version"])
    assert again.id == transcript["id"] and again.status == "active"
    assert statuses(app, translation) == ["active"] and detail(app, translation["id"])
