"""The language of a file, and its translation into Vietnamese beside it (UC10)."""

import json
from urllib.parse import parse_qs

import httpx
import pytest
from apple_fixtures import png
from test_insights import NOBODY, READ_ONLY, FakeLLM, add, analyze, build, listed, ok, read, reprocess, work

from memory_lab.drive import translate
from memory_lab.observability import action_log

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


def test_trash_and_purge_treat_a_translation_as_a_transcript(tmp_path):
    app = world(tmp_path)
    file = translated(app)
    ok(app.delete(f"/documents/{app.doc['id']}", headers=app.owner))
    ok(app.delete(f"/documents/{app.doc['id']}", params={"purge": True}, headers=app.owner))
    assert detail(app, file["id"])["filename"] == "notes.vi.md"
    assert not app.pipeline.store.path(f"drive/translations/{app.doc['id']}.json").exists()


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
