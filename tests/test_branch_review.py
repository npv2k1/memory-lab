"""Fixes from the review of the whole swift-ml branch."""

import socket
import threading
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from apple_fixtures import png
from test_expense import confirm, state, url, world
from test_insights import CONFIG, add, ok, read, reprocess, work
from test_media import LONG, STT, WAV, media_app, options, upload
from test_photos import FakeRedis

from memory_lab.drive import stale
from memory_lab.providers import swift_ml

# --- I1: a purge that fails keeps the note of what is in the book ---


def test_a_failed_purge_keeps_the_expense_record(tmp_path, monkeypatch):
    app = world(tmp_path)
    ok(confirm(app))
    identity = app.doc["id"]
    ok(app.delete(f"/documents/{identity}", headers=app.owner))
    store = type(app.pipeline.store)
    real = store.delete_versions

    def down(self, documents):
        raise httpx.ConnectError("s3 down")

    monkeypatch.setattr(store, "delete_versions", down)
    with pytest.raises(httpx.ConnectError):
        app.delete(f"/documents/{identity}", params={"purge": True}, headers=app.owner)
    monkeypatch.setattr(store, "delete_versions", real)
    ok(app.post(f"/documents/{identity}/restore", headers=app.owner))
    assert state(app)["record"]["state"] == "recorded"
    reprocess(app, app.doc)
    work(app)
    assert ok(confirm(app))["record"]["state"] == "recorded" and app.book.sends == 1


# --- I2: a Mac that does not answer ---


@pytest.fixture
def silent_mac():
    """The address of a server that takes connections and never answers."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(512)
    yield f"http://127.0.0.1:{server.getsockname()[1]}"
    server.close()


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(swift_ml, "INTERACTIVE_TIMEOUT_S", 1.0)


def took(call) -> float:
    start = time.monotonic()
    with pytest.raises(swift_ml.SwiftMLError):
        call()
    return time.monotonic() - start


def test_connecting_has_a_short_timeout_of_its_own(tmp_path):
    seen: list[tuple[float, float]] = []

    def handler(request):
        seen.append((request.extensions["timeout"]["connect"], request.extensions["timeout"]["read"]))
        return httpx.Response(200, json={"success": True, "data": {"locales": []}})

    client = swift_ml.SwiftMLClient("http://connect.test", transport=httpx.MockTransport(handler))
    path = tmp_path / "a.wav"
    path.write_bytes(WAV)
    client.transcribe(path, "audio/wav", "en-US")
    client.speech_locales()
    client.speech_locales(interactive=True)
    assert seen == [(5, 600), (5, 60), (5, swift_ml.INTERACTIVE_TIMEOUT_S)]


def test_after_no_answer_interactive_calls_fail_at_once_and_others_still_try(silent_mac, quick):
    client = swift_ml.SwiftMLClient(silent_mac, timeout=1.0)
    assert 0.8 < took(lambda: client.speech_locales(interactive=True)) < 3
    assert took(lambda: client.speech_locales(interactive=True)) < 0.2
    assert took(lambda: client.voices("en", interactive=True)) < 0.2
    assert took(lambda: client.detect_language("hello", interactive=True)) < 0.2
    assert took(lambda: client.speech_locales()) > 0.8  # asked for: it really tries


def test_the_wait_ends_and_a_success_clears_it(monkeypatch):
    answering = [False]

    def handler(request):
        if not answering[0]:
            raise httpx.ConnectTimeout("asleep", request=request)
        return httpx.Response(200, json={"success": True, "data": {"locales": []}})

    client = swift_ml.SwiftMLClient("http://recover.test", transport=httpx.MockTransport(handler))
    took(lambda: client.speech_locales(interactive=True))
    answering[0] = True
    took(lambda: client.speech_locales(interactive=True))  # still remembered
    client.speech_locales()  # a real try that succeeds
    assert client.speech_locales(interactive=True) == []
    answering[0] = False
    took(lambda: client.speech_locales(interactive=True))
    answering[0] = True
    monkeypatch.setattr(swift_ml, "FAIL_FAST_S", 0)
    took(lambda: client.speech_locales(interactive=True))  # the time already set stands
    swift_ml._down_until["http://recover.test"] = 0
    assert client.speech_locales(interactive=True) == []


def test_an_interactive_call_does_not_wait_long_for_a_slot(monkeypatch):
    monkeypatch.setattr(swift_ml, "SLOT_WAIT_S", 0.3)
    client = swift_ml.SwiftMLClient(
        "http://busy.test", max_parallel=1, transport=httpx.MockTransport(lambda r: httpx.Response(200))
    )
    assert client._slot.acquire()
    try:
        assert 0.2 < took(lambda: client.speech_locales(interactive=True)) < 1
    finally:
        client._slot.release()


def test_many_previews_of_a_silent_mac_leave_the_rest_of_the_api_usable(tmp_path, silent_mac, quick):
    app = media_app(tmp_path)
    app.fake.language = "en"
    docs = [add(app, f"r{i}.md", LONG + str(i).encode()) for i in range(45)]
    work(app)
    app.pipeline.swift_ml = swift_ml.SwiftMLClient(silent_mac)
    answers: list[int] = []

    def preview(doc):
        answers.append(app.get(f"/drive/files/{doc['id']}/speech", headers=app.owner).status_code)

    with app:
        threads = [threading.Thread(target=preview, args=(doc,)) for doc in docs]
        for thread in threads:
            thread.start()
        time.sleep(0.3)
        start = time.monotonic()
        ok(app.get("/drive/spaces", headers=app.owner))
        assert time.monotonic() - start < 2.5
        for thread in threads:
            thread.join(30)
    assert answers == [502] * 45


def test_the_transcription_service_is_offered_at_once_when_the_mac_is_silent(tmp_path, silent_mac, quick):
    app = media_app(tmp_path, **STT)
    doc = upload(app, "a.wav", WAV)
    app.pipeline.swift_ml = swift_ml.SwiftMLClient(silent_mac)
    start = time.monotonic()
    found = options(app, doc)
    assert time.monotonic() - start < 3
    assert found["options"] == [{"locale": "", "service": "transcribe"}] and found["default"] == ""
    assert found["note"] == "Không liên lạc được với máy Mac chạy swift-ml"


# --- I3: analyses nobody waits for ---


@pytest.mark.parametrize("redis", [None, FakeRedis], ids=["database", "redis"])
def test_automatic_analyses_wait_and_a_pressed_one_moves_forward(tmp_path, redis):
    app = media_app(tmp_path)
    queue = app.app.state.job_queue
    queue._redis = redis() if redis else None
    a = add(app, "a.md", LONG + b"a")
    b = add(app, "b.md", LONG + b"b")  # both now have an analysis queued by itself
    c = add(app, "c.md", LONG + b"c", process=False)
    ok(app.post(f"/drive/files/{b['id']}/insights", headers=app.owner), 202)
    ok(app.post("/jobs/process", json={"document_id": c["id"], "version": c["version"], "config": CONFIG},
                headers=app.owner), 202)
    ran = [(job["job_type"], job["payload"]["document_id"]) for job in work(app)]
    assert ran == [
        ("analyze", b["id"]), ("document_process", c["id"]), ("analyze", a["id"]), ("analyze", c["id"])
    ]


# --- Minor ---


def test_a_failed_new_analysis_keeps_the_last_good_one_as_outdated(tmp_path):
    app = world(tmp_path)
    before = read(app, app.doc)["insights"]
    app.pipeline.swift_ml._transport.handler.down = True
    reprocess(app, app.doc, chunk_size=300)
    assert [job["status"] for job in work(app)] == ["failed"]
    after = read(app, app.doc)
    assert after["outdated"] and after["insights"]["summary"] == before["summary"]
    assert after["insights"]["run_id"] == before["run_id"]
    assert app.get(url(app.doc, "/draft"), headers=app.owner).status_code == 409
    assert confirm(app).status_code == 409 and app.book.sends == 0
    app.pipeline.swift_ml._transport.handler.down = False
    ok(app.post(f"/drive/files/{app.doc['id']}/insights", headers=app.owner), 202)
    work(app)
    again = read(app, app.doc)
    assert not again["outdated"] and again["insights"]["run_id"] != before["run_id"]


def test_the_same_content_in_another_file_is_warned_about_whatever_was_read(tmp_path):
    app = world(tmp_path)
    ok(confirm(app))
    first = app.doc
    other = add(app, "ban-sao.png", png(201, 100))  # the same bytes uploaded would be the same file
    newer = ok(app.post(
        f"/drive/files/{other['id']}/versions", files={"file": ("ban-sao.png", png())}, headers=app.owner,
    ), 201)
    app.doc = {**other, "version": newer["version"]}
    reprocess(app, app.doc)
    work(app)
    assert app.doc["id"] != first["id"] and app.doc["version"] == first["version"]
    answer = ok(confirm(app, amount=99000, confirmed_amount=99000, date="2026-03-20", seller="Quán Cơm"))
    assert [item["file_id"] for item in answer["similar"]] == [first["id"]] and app.book.sends == 1


def test_a_job_is_taken_for_dead_only_after_the_longest_media_call():
    job = {"status": "running", "updated_at": (datetime.now(UTC) - timedelta(minutes=90)).isoformat()}
    assert stale.died(job) and not stale.died({**job, "status": "queued"})
    swift_ml.SwiftMLClient("http://long.test", media_timeout=7200)
    assert not stale.died(job)


def test_a_promoted_job_runs_once_though_redis_names_it_twice(tmp_path, monkeypatch):
    app = media_app(tmp_path)
    queue = app.app.state.job_queue
    queue._redis = FakeRedis()
    job = queue.enqueue("default", "analyze", {"document_id": "d", "version": "v", "auto": True})
    queue.promote(job)
    ran: list[str] = []
    # A second worker takes the other entry before the first one has written anything.
    monkeypatch.setattr(queue, "execute_job", lambda job, registry, **kw: ran.append(job["id"]) or job)
    for _ in range(3):
        queue.pop_and_execute(app.app.state.registry)
    assert ran == [job["id"]] and not any(queue._redis.lists.values())


@pytest.mark.parametrize("redis", [None, FakeRedis], ids=["database", "redis"])
def test_automatic_analyses_go_before_photos_and_videos(tmp_path, monkeypatch, redis):
    app = media_app(tmp_path)
    queue = app.app.state.job_queue
    queue._redis = redis() if redis else None
    monkeypatch.setattr(queue, "execute_job", lambda job, registry, **kw: job)
    kinds = [("video", {}), ("analyze", {"auto": True}), ("photo", {}), ("document_process", {})]
    queued = [queue.enqueue("default", kind, payload)["id"] for kind, payload in kinds]
    ran = [queue.pop_and_execute(app.app.state.registry)["id"] for _ in queued]
    assert ran == [queued[i] for i in (3, 1, 0, 2)]


def test_the_words_of_a_payload_do_not_make_a_job_automatic(tmp_path):
    app = media_app(tmp_path)
    store = app.app.state.job_queue.store
    first = store.create_job("default", "analyze", {"document_id": 'x "auto": true', "version": "v"})
    store.create_job("default", "document_process", {"document_id": "d"})
    assert store.claim_next_queued_job("w")["id"] == first["id"]
