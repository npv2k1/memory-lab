"""Audio and video: transcription by swift-ml (UC16), key frames (UC17) and listening (UC18)."""

import io
import json

import threading
import time
from datetime import timedelta

import httpx
import pytest
from PIL import Image
from test_insights import CONFIG, NOBODY, FakeLLM, add, analyze, build, ok, read, reprocess, work

from memory_lab.core.config import Settings
from memory_lab.drive import generated, speech, translate, video
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.drive.transcribe import TranscriptionClient, timed_text
from memory_lab.observability import action_log
from memory_lab.providers import swift_ml

WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32
MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64
AUDIO = b"RIFF\x24\x00\x00\x00WAVE synthetic speech"

VOICES = [
    {"identifier": "com.apple.speech.synthesis.voice.Albert", "name": "Albert", "language": "en-US", "quality": "default"},
    {"identifier": "com.apple.voice.compact.en-US.Samantha", "name": "Samantha", "language": "en-US", "quality": "default"},
    {"identifier": "com.apple.voice.compact.vi-VN.Linh", "name": "Linh", "language": "vi-VN", "quality": "default"},
]
LOCALES = [
    {"identifier": "en-US", "status": "installed"}, {"identifier": "en-GB", "status": "installed"},
    {"identifier": "fr-FR", "status": "supported"}, {"identifier": "vi-VN", "status": "installed"},
]


def _jpeg():
    buffer = io.BytesIO()
    Image.new("RGB", (64, 36), "white").save(buffer, "JPEG")
    return buffer.getvalue()


JPEG = _jpeg()


def _ok(data):
    return httpx.Response(200, json={"success": True, "data": data})


def _refused(status, code, message="Translation pair 'en-US -> text' is supported but not installed."):
    return httpx.Response(status, json={"success": False, "message": message, "error": {"code": code}})


class FakeMedia(FakeLLM):
    def __init__(self, documents=(), **options):
        super().__init__(documents, **options)
        self.media: list[httpx.Request] = []  # transcribe, analyze, synthesize
        self.voices = VOICES
        self.locales = LOCALES
        self.segments = [
            {"text": "Hello everyone.", "startMs": 0, "durationMs": 900, "alternatives": []},
            {"text": "The budget is", "startMs": 65_000, "durationMs": 500, "alternatives": []},
            {"text": "forty two.", "startMs": 65_600, "durationMs": 500, "alternatives": []},
        ]
        self.failure: httpx.Response | None = None  # answer of the next media calls
        self.analysis = {"durationMs": 20_000, "highlights": [{"startMs": 4000, "durationMs": 3000}], "levels": [],
                         "keyFrameTimestampMs": 5000}

    def __call__(self, request):
        path = request.url.path
        if path == "/v1/speech/locales":
            return _ok({"locales": self.locales})
        if path == "/v1/speech/voices":
            return _ok({"voices": self.voices})
        if path in ("/v1/speech/transcribe", "/v1/media/video/analyze", "/v1/speech/synthesize"):
            request.read()
            self.media.append(request)
            if self.failure:
                return self.failure
            if path == "/v1/speech/synthesize":
                return httpx.Response(200, content=AUDIO, headers={"content-type": "audio/wav"})
            if path == "/v1/speech/transcribe":
                text = " ".join(s["text"] for s in self.segments)
                return _ok({"locale": request.url.params["locale"], "durationMs": 66_100, "text": text,
                            "segments": self.segments})
            return _ok(self.analysis)
        return super().__call__(request)

    def sent(self, endpoint):
        return [r for r in self.media if r.url.path.endswith(endpoint)]


@pytest.fixture
def stt(monkeypatch):
    """The TRANSCRIBE_* service; returns the recordings it was given."""
    calls: list[str] = []

    def transcribe(self, path, *, filename, mime_type):
        calls.append(filename)
        return "xin chào cả nhà"

    monkeypatch.setattr(TranscriptionClient, "transcribe", transcribe)
    return calls


STT = {"transcribe_base_url": "https://stt.example/v1", "transcribe_model": "whisper-1"}


def media_app(tmp_path, **settings):
    return build(tmp_path, FakeMedia(), **settings)


def upload(app, name, content, **params):
    return add(app, name, content, process=False, **params)


def options(app, doc, who=None):
    return ok(app.get(f"/drive/files/{doc['id']}/transcribe", headers=who or app.owner))


def transcribe(app, doc, **params):
    return app.post(f"/drive/files/{doc['id']}/transcribe", params=params, headers=app.owner)


def detail(app, identity, who=None):
    return ok(app.get(f"/drive/files/{identity}", headers=who or app.owner))


def text(app, file):
    url = f"/documents/{file['id']}/versions/{file['version']}/source"
    return app.get(url, headers=app.owner).content.decode()


def jobs_of(done, kind):
    return [job for job in done if job["job_type"] == kind]


# --- UC16 ---


def test_the_offered_languages_follow_the_configured_services(tmp_path, stt):
    both = media_app(tmp_path / "a", **STT)
    doc = upload(both, "a.wav", WAV)
    found = options(both, doc)
    assert [(o["locale"], o["service"]) for o in found["options"]] == [
        ("", "transcribe"), ("en-US", "swift_ml"), ("en-GB", "swift_ml"),
    ]
    assert found["default"] == "" and found["note"] is None

    apple = media_app(tmp_path / "b")
    found = options(apple, upload(apple, "a.wav", WAV))
    assert [o["locale"] for o in found["options"]] == ["en-US", "en-GB"] and found["default"] is None
    assert transcribe(apple, upload(apple, "b.wav", WAV + b"b")).status_code == 409  # a language must be picked

    other = build(tmp_path / "c", None, **STT)
    found = options(other, upload(other, "a.wav", WAV))
    assert [o["locale"] for o in found["options"]] == [""] and found["default"] == ""


def test_a_picked_language_goes_to_swift_ml_and_becomes_a_timed_transcript(tmp_path, stt):
    app = media_app(tmp_path, **STT)
    folder = ok(app.post("/drive/folders", json={"name": "Họp", "bank_id": "default"}, headers=app.owner), 201)
    doc = upload(app, "standup.wav", WAV, folder_id=folder["id"])
    ok(app.put(f"/drive/files/{doc['id']}/access", json={"access": NOBODY}, headers=app.owner))
    ok(transcribe(app, doc, locale="en-US"), 202)
    done = work(app)
    assert [j["status"] for j in done] == ["completed", "completed"], done
    assert stt == []
    (request,) = app.fake.sent("transcribe")
    assert dict(request.url.params) == {"locale": "en-US"} and request.content == WAV
    assert request.headers["content-type"] == "audio/wav" and request.headers["content-length"] == str(len(WAV))
    assert request.extensions["timeout"]["read"] == 600.0

    output = detail(app, done[0]["result"]["document_id"])
    assert (output["filename"], output["folder_id"], output["tags"]) == (
        "Bản chép lời - standup.md", folder["id"], ["chép lời"],
    )
    assert text(app, output) == (
        "# Bản chép lời - standup\n\n[00:00] Hello everyone.\n\n[01:05] The budget is forty two.\n"
    )
    assert output["search"]["state"] == "searchable"
    assert app.get(f"/drive/files/{output['id']}", headers=app.other).status_code == 404
    assert "budget" not in json.dumps(action_log.query(limit=10000), ensure_ascii=False, default=str)


def test_without_a_picked_language_the_transcription_service_is_used_as_before(tmp_path, stt):
    app = media_app(tmp_path, **STT)
    doc = upload(app, "họp.wav", WAV)
    job = ok(transcribe(app, doc), 202)
    assert job["payload"] == {"document_id": doc["id"], "version": doc["version"]}
    done = work(app)
    assert stt == ["họp.wav"] and app.fake.media == []
    assert ok(transcribe(app, doc, locale=""), 202)["id"] == job["id"]
    assert ok(transcribe(app, doc, locale="vi-VN"), 202)["id"] == job["id"]  # Vietnamese stays with it

    # Another language afterwards is a new version of the same transcript.
    again = ok(transcribe(app, doc, locale="en-US"), 202)
    assert again["id"] != job["id"]
    assert jobs_of(work(app), "transcribe")[0]["result"]["document_id"] == done[0]["result"]["document_id"]
    assert detail(app, done[0]["result"]["document_id"])["version_count"] == 2
    assert ok(transcribe(app, doc, locale="en-US"), 202)["id"] == again["id"] and work(app) == []


def test_the_set_language_is_preselected_but_only_sent_when_asked_for(tmp_path, stt):
    app = media_app(tmp_path, swift_ml_speech_locale="en-GB", **STT)
    doc = upload(app, "a.wav", WAV)
    assert options(app, doc)["default"] == "en-GB"
    for locale in ("fr-FR", "xx-XX"):
        assert transcribe(app, doc, locale=locale).status_code == 422
    ok(transcribe(app, doc), 202)  # nothing picked: the recording stays with TRANSCRIBE_*
    work(app)
    assert stt == ["a.wav"] and app.fake.media == []
    ok(transcribe(app, doc, locale="en-GB"), 202)
    work(app)
    assert app.fake.sent("transcribe")[0].url.params["locale"] == "en-GB"


def test_with_swift_ml_alone_the_set_language_applies_when_nothing_is_picked(tmp_path, stt):
    app = media_app(tmp_path, swift_ml_speech_locale="en-GB")
    ok(transcribe(app, upload(app, "a.wav", WAV)), 202)
    work(app)
    assert stt == [] and app.fake.sent("transcribe")[0].url.params["locale"] == "en-GB"


def test_a_language_that_is_not_installed_says_so_and_nothing_else_is_tried(tmp_path, stt):
    app = media_app(tmp_path, **STT)
    doc = upload(app, "a.wav", WAV)
    app.fake.failure = _refused(422, "language_not_installed")
    ok(transcribe(app, doc, locale="en-US"), 202)
    (job,) = work(app)
    assert job["status"] == "failed" and "chưa cài gói nhận giọng nói cho en-US" in job["error"]
    assert "Translation" not in job["error"] and stt == []
    assert detail(app, doc["id"])["search"]["state"] == "storage_only"


def test_a_recording_over_the_limit_is_refused_before_anything_is_sent(tmp_path, stt, monkeypatch):
    app = media_app(tmp_path, **STT)
    doc = upload(app, "a.wav", WAV)
    monkeypatch.setattr(swift_ml, "MAX_MEDIA_BYTES", 10)
    response = transcribe(app, doc, locale="en-US")
    assert response.status_code == 422 and "100 MB" in response.text and app.fake.media == []


def test_segments_become_paragraphs_with_their_start_times():
    segments = [(0, 500, "One"), (600, 500, "two."), (1200, 100, "Three"), (10_000, 100, "after a pause"),
                (3_600_000, 1, " late ")]
    assert timed_text(segments) == (
        "[00:00] One two.\n\n[00:01] Three\n\n[00:10] after a pause\n\n[1:00:00] late"
    )


@pytest.mark.parametrize("swift_ml_url", ["", "http://swift.test"])
def test_the_transcription_service_text_is_returned_as_before(tmp_path, swift_ml_url):
    answer = {"text": " a b ", "segments": [{"start": 2.0, "end": 3.0, "text": " a b."}]}
    settings = Settings(_env_file=None, swift_ml_base_url=swift_ml_url, **STT)
    client = TranscriptionClient.from_settings(settings)
    client._transport = httpx.MockTransport(lambda r: httpx.Response(200, json=answer))
    audio = tmp_path / "a"
    audio.write_bytes(b"x")
    assert client.transcribe(audio, filename="a.wav", mime_type="audio/wav") == "a b"


# --- UC17 ---


def _box(kind, label, words, y):
    return {"kind": kind, "label": label, "text": words, "box": {"x": 0.1, "y": y, "width": 0.5, "height": 0.1}}


FRAME_TEXT = [_box("text", "paragraph", "Quarterly roadmap for project Heron", 0.1)]
FRAME_CODE = [
    _box("box", "qr", "otpauth://totp/Demo?secret=NOTREAL", 0.4),
    _box("box", "ean13", "8931234567897", 0.6),
]


@pytest.fixture
def frames(monkeypatch):
    """Stands in for OpenCV; returns the times that were asked for."""
    asked: list[int] = []

    def extract(path, at_ms):
        asked.append(at_ms)
        return JPEG, at_ms

    monkeypatch.setattr(video, "extract_frame", extract)
    return asked


def video_app(tmp_path, **settings):
    app = media_app(tmp_path, **settings)
    app.fake.documents_queue = []
    app.fake.frame = (FRAME_TEXT, FRAME_CODE)
    real = app.fake.__call__

    def handler(request):
        if request.url.path in ("/v1/vision/documents", "/v1/vision/barcodes"):
            which = 0 if request.url.path.endswith("documents") else 1
            return _ok({"annotations": app.fake.frame[which], "image": {"width": 640, "height": 360}})
        return real(request)

    app.pipeline.swift_ml._transport = httpx.MockTransport(handler)
    return app


def view(app, doc, who=None):
    return ok(app.get(f"/drive/files/{doc['id']}/video", headers=who or app.owner))


def analyze_video(app, doc, who=None):
    return app.post(f"/drive/files/{doc['id']}/video", headers=who or app.owner)


def search(app, query, who=None):
    return ok(app.get("/search", params={"q": query, "mode": "sparse", "limit": 5}, headers=who or app.owner))


def state(app, doc):
    return detail(app, doc["id"])["search"]["state"]


def test_an_uploaded_video_becomes_searchable_by_its_key_frame(tmp_path, frames):
    app = video_app(tmp_path)
    notes = add(app, "notes.md", b"A short note about the warehouse.", process=False)
    doc = upload(app, "demo.mp4", MP4)
    assert state(app, doc) == "storage_only" and not detail(app, doc["id"])["auto_index"]
    reprocess_later = app.post(
        "/jobs/process",
        json={"document_id": notes["id"], "version": notes["version"], "config": CONFIG}, headers=app.owner,
    )
    assert reprocess_later.status_code == 202, reprocess_later.text
    done = work(app)
    assert [j["job_type"] for j in done][-1] == "video"  # behind indexing, although queued before it
    assert [j["status"] for j in done] == ["completed"] * len(done), done
    assert frames == [5000]
    assert state(app, doc) == "searchable"
    hits = search(app, "roadmap Heron")
    hit = next(h for h in hits if h["chunk"]["document_id"] == doc["id"])
    assert hit["chunk"]["heading_path"] == ["Khung hình lúc 00:05"]
    chunks = "\n".join(h["chunk"]["text"] for h in search(app, "8931234567897 roadmap"))
    assert "8931234567897" in chunks and "NOTREAL" not in chunks
    assert view(app, doc)["video"] == {
        "duration_ms": 20_000, "key_frame_ms": 5000, "highlights": [{"start_ms": 4000, "duration_ms": 3000}],
        "note": None,
    }
    assert view(app, doc)["applicable"] and view(app, doc)["indexed"]

    # Once per version, and processing it again reads the stored frame without another analysis.
    assert ok(analyze_video(app, doc), 202)["status"] == "completed" and work(app) == []
    reprocess(app, doc, chunk_size=500)
    assert state(app, doc) == "searchable" and len(app.fake.sent("analyze")) == 1


def test_a_video_others_may_not_see_stays_hidden_and_is_forgotten_on_purge(tmp_path, frames):
    app = video_app(tmp_path)
    doc = upload(app, "demo.mp4", MP4)
    work(app)
    ok(app.put(f"/drive/files/{doc['id']}/access", json={"access": NOBODY}, headers=app.owner))
    assert app.get(f"/drive/files/{doc['id']}/video", headers=app.other).status_code == 404
    assert analyze_video(app, doc, app.other).status_code == 404
    assert all(h["chunk"]["document_id"] != doc["id"] for h in search(app, "roadmap Heron", app.other))
    ok(app.delete(f"/documents/{doc['id']}", headers=app.owner))
    ok(app.delete(f"/documents/{doc['id']}", params={"purge": True}, headers=app.owner))
    assert not list(app.pipeline.store.path("drive/videos").glob("*.json"))


def test_a_failed_analysis_leaves_the_file_as_it_was_and_can_be_retried(tmp_path, frames):
    app = video_app(tmp_path)
    app.fake.failure = _refused(503, "unavailable")
    doc = upload(app, "demo.mp4", MP4)
    (job,) = work(app)
    assert job["status"] == "failed" and state(app, doc) == "storage_only" and view(app, doc)["video"] is None
    assert view(app, doc)["job"]["status"] == "failed"
    app.fake.failure = None
    assert ok(analyze_video(app, doc), 202)["id"] != job["id"]
    assert work(app)[0]["status"] == "completed" and state(app, doc) == "searchable"


def test_a_failed_indexing_leaves_no_failed_run_behind(tmp_path, frames, monkeypatch):
    app = video_app(tmp_path)

    def broken(texts):
        raise RuntimeError("embedding down")

    monkeypatch.setattr(app.pipeline.embedding, "embed", broken)
    doc = upload(app, "demo.mp4", MP4)
    (job,) = work(app)
    assert job["status"] == "failed" and state(app, doc) == "storage_only"
    monkeypatch.undo()
    monkeypatch.setattr(video, "extract_frame", lambda path, at: pytest.fail("the frame was already read"))
    ok(analyze_video(app, doc), 202)
    assert work(app)[0]["status"] == "completed" and state(app, doc) == "searchable"


def test_without_a_frame_the_highlights_stay_and_nothing_is_indexed(tmp_path, monkeypatch):
    app = video_app(tmp_path)

    def none(path, at_ms):
        raise video.FrameError("Không đọc được khung hình của video")

    monkeypatch.setattr(video, "extract_frame", none)
    doc = upload(app, "demo.mp4", MP4)
    assert work(app)[0]["status"] == "completed"
    found = view(app, doc)["video"]
    assert found["highlights"] and found["note"] == "Không đọc được khung hình của video"
    assert state(app, doc) == "storage_only" and not view(app, doc)["indexed"]


@pytest.mark.parametrize("off", ["switch", "folder", "swift"])
def test_videos_are_not_analysed_by_themselves_when_turned_off(tmp_path, frames, off):
    settings = {"swift_ml_video": False} if off == "switch" else {}
    app = build(tmp_path, None) if off == "swift" else video_app(tmp_path, **settings)
    params = {}
    if off == "folder":
        made = ok(app.post("/drive/folders", json={"name": "Kín", "bank_id": "default"}, headers=app.owner), 201)
        ok(app.patch(f"/drive/folders/{made['id']}", json={"index_enabled": False}, headers=app.owner))
        params = {"folder_id": made["id"]}
    doc = upload(app, "demo.mp4", MP4, **params)
    assert work(app) == []
    assert analyze_video(app, doc).status_code == (409 if off == "swift" else 202)


def test_a_new_version_is_analysed_and_other_containers_are_not(tmp_path, frames):
    app = video_app(tmp_path)
    doc = upload(app, "demo.mp4", MP4)
    work(app)
    ok(app.post(f"/drive/files/{doc['id']}/versions", files={"file": ("demo.mp4", MP4 + b"2")}, headers=app.owner), 201)
    assert [j["job_type"] for j in work(app)] == ["video"]
    webm = upload(app, "a.webm", b"\x1a\x45\xdf\xa3\x00\x00")
    playlist = upload(app, "b.mp4", b"#EXTM3U\nhttp://127.0.0.1:9/x.ts\n")
    assert work(app) == []
    for other in (webm, playlist):
        assert not view(app, other)["applicable"] and analyze_video(app, other).status_code == 422


def test_opencv_reads_a_frame_of_a_real_video(tmp_path):
    cv2 = pytest.importorskip("cv2")
    numpy = pytest.importorskip("numpy")
    path = tmp_path / "v.mp4"
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 5, (64, 48))
    for number in range(20):
        writer.write(numpy.full((48, 64, 3), number * 10, numpy.uint8))
    writer.release()
    frame, at = video.extract_frame(path, 2000)
    assert frame.startswith(b"\xff\xd8\xff") and at == 2000
    assert video.extract_frame(path, 999_000)[1] == 0  # past the end: the first frame
    with pytest.raises(video.FrameError):
        video.extract_frame(tmp_path / "missing.mp4", 0)


# --- UC18 ---


def speech_info(app, doc, who=None):
    return ok(app.get(f"/drive/files/{doc['id']}/speech", headers=who or app.owner))


def piece(app, doc, number, who=None):
    return app.get(f"/drive/files/{doc['id']}/speech/{number}", headers=who or app.owner)


LONG = ("# Report\n\n" + " ".join(f"Sentence number {n} says something about the warehouse." for n in range(120))).encode()


def test_text_is_split_at_sentence_ends():
    words = " ".join(f"Sentence number {n} is here." for n in range(50))
    pieces = speech.split_speech(words, 200)
    assert all(len(p) <= 200 and p.endswith(".") for p in pieces) and " ".join(pieces) == words
    assert speech.split_speech("một hai ba bốn năm", 8) == ["một hai", "ba bốn", "năm"]
    assert speech.split_speech("x" * 25, 10) == ["x" * 10, "x" * 10, "x" * 5]
    assert speech.split_speech("  \n ", 10) == []


def test_a_short_piece_is_not_left_before_a_long_sentence():
    long = " ".join(["word"] * 40) + "."  # fits a piece, but not after the heading
    pieces = speech.split_speech(f"Report.\n{long}", 200)
    assert len(pieces) == 2 and pieces[0].startswith("Report. word") and len(pieces[0]) > 190
    assert " ".join(pieces) == f"Report. {long}" and all(len(p) <= 200 for p in pieces)


def test_headings_and_list_items_end_like_sentences_and_wrapped_lines_do_not():
    blocks = [{"type": "text", "text": "# Plan\nThe first line is\nwrapped here.\n- apples\n- pears\n  from the north\n1. done:"}]
    assert speech.speakable(blocks) == "Plan.\nThe first line is wrapped here.\napples.\npears from the north.\n1. done:"


@pytest.mark.parametrize(("text", "spoken"), [
    ("Công ty sẽ tuyển thêm\n250. Trong đó có kỹ sư.", "Công ty sẽ tuyển thêm 250. Trong đó có kỹ sư."),
    ("Phòng họp nằm ở\n12) tầng hai", "Phòng họp nằm ở 12) tầng hai."),
    ("Các bước:\n1. Mở tệp\n2. Lưu lại\n3) Đóng.", "Các bước:\n1. Mở tệp.\n2. Lưu lại.\n3) Đóng."),
    ("Xong phần một.\n2. Phần hai", "Xong phần một.\n2. Phần hai."),
    ("Ghi chú\n\n7. Hết", "Ghi chú.\n7. Hết."),
])
def test_numbers_are_always_spoken_and_only_a_list_starts_a_new_line(text, spoken):
    assert speech.speakable([{"type": "text", "text": text}]) == spoken


def test_a_url_is_read_as_its_site():
    blocks = [{"type": "text", "text": "Open https://www.example.com/a/b?x=1&y=2, or www.example.org/z."}]
    assert speech.speakable(blocks) == "Open example.com, or example.org."


def test_marks_codes_and_placeholders_are_not_read():
    blocks = [
        {"type": "title", "text": "## The **plan**"},
        {"type": "table", "text": "| Item | Price |\n| --- | --- |\n| Pen | 5 |"},
        {"type": "text", "text": "See [the page](https://example.com/x) `now`."},
        {"type": "text", "text": "[01:05] Spoken words."},
        {"type": "barcode", "text": "Mã qr: otpauth://[đã che]"},
        {"type": "text", "text": "Ảnh không nhận diện được nội dung"},
    ]
    assert speech.speakable(blocks) == "The plan.\nItem, Price.\nPen, 5.\nSee the page now.\nSpoken words."


@pytest.mark.parametrize(("status", "dropped"), [(422, True), (404, True), (429, False), (500, False), (503, False)])
def test_only_a_refusal_of_the_request_drops_the_kept_voice(tmp_path, status, dropped):
    app = media_app(tmp_path)
    app.fake.language = "en"
    doc = add(app, "report.md", LONG)
    work(app)
    speech_info(app, doc)
    app.pipeline.swift_ml._transport = httpx.MockTransport(lambda r: httpx.Response(status, json={"success": False}))
    assert piece(app, doc, 0).status_code == 502
    assert bool(list(app.pipeline.store.path("drive/speech-voices").iterdir())) != dropped


@pytest.mark.parametrize("stale", ["old", "other text"])
def test_the_kept_voice_is_asked_again_when_stale_and_still_used_while_the_mac_is_off(tmp_path, monkeypatch, stale):
    app = media_app(tmp_path)
    app.fake.language = "en"
    doc = add(app, "report.md", LONG)
    work(app)
    first = speech_info(app, doc)
    assert first["language"] == "en"

    def make_stale():
        if stale == "old":
            monkeypatch.setattr(speech, "VOICE_MAX_AGE", timedelta(0))
        else:
            monkeypatch.setattr(speech, "_blocks_of", lambda services, doc: [{"type": "text", "text": "Lịch giao hàng."}])

    asked: list[str] = []

    def off(request):
        asked.append(request.url.path)
        raise httpx.ConnectError("off")

    real = app.pipeline.swift_ml._transport
    app.pipeline.swift_ml._transport = httpx.MockTransport(off)
    make_stale()
    assert speech_info(app, doc)["voice"] == first["voice"] and asked == ["/v1/text/detect-language"]
    assert speech_info(app, doc)["voice"] == first["voice"] and len(asked) == 1  # not at once again
    app.pipeline.swift_ml._transport = real
    monkeypatch.setattr(speech, "RETRY_AFTER", timedelta(0))
    swift_ml._down_until.clear()  # the 45 s without interactive tries are over
    app.fake.language = "vi"
    assert speech_info(app, doc)["voice"]["name"] == "Linh"


def test_a_long_document_is_read_piece_by_piece_and_cached(tmp_path):
    app = media_app(tmp_path)
    app.fake.language = "en"
    doc = add(app, "report.md", LONG)
    work(app)
    info = speech_info(app, doc)
    assert info["available"] and info["pieces"] > 1 and info["language"] == "en"
    assert info["voice"]["name"] == "Samantha"  # not a novelty voice
    assert app.fake.sent("synthesize") == []  # nothing is generated until it is played

    response = piece(app, doc, 0)
    assert response.status_code == 200 and response.content == AUDIO
    assert response.headers["content-type"] == "audio/wav"
    assert response.headers["cache-control"] == "private, no-store"
    body = json.loads(app.fake.sent("synthesize")[0].content)
    assert len(body["text"]) <= speech.PIECE_CHARS and body["voice"] == VOICES[1]["identifier"]
    assert piece(app, doc, 0).status_code == 200 and len(app.fake.sent("synthesize")) == 1
    assert piece(app, doc, info["pieces"]).status_code == 404

    ok(app.put(f"/drive/files/{doc['id']}/access", json={"access": NOBODY}, headers=app.owner))
    assert piece(app, doc, 0, app.other).status_code == 404
    assert app.get(f"/drive/files/{doc['id']}/speech", headers=app.other).status_code == 404
    ok(app.delete(f"/documents/{doc['id']}", headers=app.owner))
    assert piece(app, doc, 0).status_code == 404
    cache = app.pipeline.store.path("drive/speech")
    assert list(cache.iterdir())
    ok(app.delete(f"/documents/{doc['id']}", params={"purge": True}, headers=app.owner))
    assert list(cache.iterdir()) == []


def test_the_audio_cache_stays_within_its_size(tmp_path):
    app = media_app(tmp_path, speech_cache_max_bytes=len(AUDIO) + 1)
    app.fake.language = "en"
    doc = add(app, "report.md", LONG)
    work(app)
    for number in (0, 1):
        assert piece(app, doc, number).status_code == 200
    assert len(list(app.pipeline.store.path("drive/speech").glob("*.wav"))) == 1


def test_there_is_nothing_to_listen_to_without_a_voice_an_index_or_swift_ml(tmp_path):
    app = media_app(tmp_path / "a")
    doc = add(app, "note.md", "Ghi chú về việc giao hàng cho kho trong tuần này.".encode())
    work(app)
    assert speech_info(app, doc)["voice"]["name"] == "Linh"
    app.fake.voices = VOICES[:2]  # asked again only for content not heard of before
    other = add(app, "other.md", "Lịch giao hàng của kho đã đổi sang thứ Sáu.".encode())
    work(app)
    assert not speech_info(app, other)["available"] and piece(app, other, 0).status_code == 409
    app.fake.voices = VOICES
    later = add(app, "later.md", b"Not processed yet.", process=False)
    assert not speech_info(app, later)["available"]
    plain = build(tmp_path / "b", None)
    doc = add(plain, "note.md", b"Some text that was indexed without swift-ml.")
    assert not speech_info(plain, doc)["available"] and piece(plain, doc, 0).status_code == 409


def test_a_listening_language_is_picked_from_real_voices():
    assert speech.pick_voice(VOICES, "en")["name"] == "Samantha"
    assert speech.pick_voice(VOICES, "vi")["name"] == "Linh"
    assert speech.pick_voice(VOICES, "de") is None and speech.pick_voice(VOICES, None) is None
    better = {"identifier": "com.apple.voice.premium.en-GB.Kate", "name": "Kate", "language": "en-GB", "quality": "premium"}
    assert speech.pick_voice([*VOICES, better], "en")["name"] == "Kate"



def test_the_key_frame_time_is_not_cut_to_the_reported_duration(tmp_path, frames):
    app = video_app(tmp_path)
    app.fake.analysis = {**app.fake.analysis, "durationMs": 900}  # measured: the server reports it far too short
    upload(app, "demo.mp4", MP4)
    work(app)
    assert frames == [5000]


def test_the_language_is_asked_once_and_cached_audio_plays_while_the_mac_is_off(tmp_path):
    app = media_app(tmp_path)
    app.fake.language = "en"
    doc = add(app, "report.md", LONG)
    work(app)
    detected: list[str] = []
    real = app.pipeline.swift_ml._transport.handler

    def counting(request):
        if request.url.path in ("/v1/text/detect-language", "/v1/speech/voices"):
            detected.append(request.url.path)
        return real(request)

    app.pipeline.swift_ml._transport = httpx.MockTransport(counting)
    first = speech_info(app, doc)
    assert piece(app, doc, 0).status_code == 200 and speech_info(app, doc) == first
    assert detected == ["/v1/text/detect-language", "/v1/speech/voices"]

    def off(request):
        raise httpx.ConnectError("off")

    app.pipeline.swift_ml._transport = httpx.MockTransport(off)
    assert speech_info(app, doc) == first and piece(app, doc, 0).content == AUDIO
    assert piece(app, doc, 1).status_code == 502
    ok(app.put(f"/drive/files/{doc['id']}/access", json={"access": NOBODY}, headers=app.owner))
    assert piece(app, doc, 0, app.other).status_code == 404
    ok(app.delete(f"/documents/{doc['id']}", headers=app.owner))
    ok(app.delete(f"/documents/{doc['id']}", params={"purge": True}, headers=app.owner))
    assert not list(app.pipeline.store.path("drive/speech-voices").iterdir())


def test_speech_has_a_short_timeout_and_long_calls_keep_the_long_one(tmp_path):
    seen: dict[str, float] = {}

    def handler(request):
        seen[request.url.path] = request.extensions["timeout"]["read"]
        if request.url.path == "/v1/speech/synthesize":
            return httpx.Response(200, content=AUDIO, headers={"content-type": "audio/wav"})
        return _ok({})

    client = swift_ml.SwiftMLClient(
        "http://timeouts.test", timeout=60, media_timeout=600, transport=httpx.MockTransport(handler)
    )
    path = tmp_path / "a.wav"
    path.write_bytes(WAV)
    client.transcribe(path, "audio/wav", "en-US")
    client.analyze_video(path, "video/mp4")
    client.synthesize("hello")
    assert seen == {"/v1/speech/transcribe": 600, "/v1/media/video/analyze": 600, "/v1/speech/synthesize": 60}


def test_long_media_calls_leave_a_slot_for_the_other_calls(tmp_path):
    release = threading.Event()

    def handler(request):
        if request.url.path == "/v1/speech/transcribe":
            release.wait(20)
        return _ok({"locales": []})

    client = swift_ml.SwiftMLClient("http://slots.test", max_parallel=2, transport=httpx.MockTransport(handler))
    path = tmp_path / "a.wav"
    path.write_bytes(WAV)
    long = [threading.Thread(target=client.transcribe, args=(path, "audio/wav", "en-US")) for _ in range(2)]
    other = threading.Thread(target=client.speech_locales)
    for thread in long:
        thread.start()
    time.sleep(0.3)
    other.start()
    other.join(5)
    answered = not other.is_alive()
    release.set()
    for thread in (*long, other):
        thread.join(20)
    assert answered


FAKE_CV2 = """
import os, time
CAP_FFMPEG, CAP_PROP_POS_MSEC, CAP_PROP_FRAME_WIDTH, CAP_PROP_FRAME_HEIGHT, IMWRITE_JPEG_QUALITY = 1, 0, 3, 4, 1
MODE = open(os.path.join(os.path.dirname(__file__), "mode")).read()


class VideoCapture:
    def __init__(self, path, backend):
        assert os.path.isfile(path)

    def get(self, prop):
        return 100000.0 if MODE == "huge" else 64.0

    def set(self, prop, value):
        return True

    def read(self):
        if MODE == "hang":
            time.sleep(60)
        if MODE == "crash":
            os.abort()
        if MODE == "huge":
            raise AssertionError("decoded")
        if MODE == "noisy":
            for _ in range(2000):
                os.write(2, b"moov atom not found " * 250)
            os.write(2, b"\\n/srv/data/secret folder/x: v.mp4: Invalid data END")
            return False, None
        return True, None

    def release(self):
        pass


class _Buffer:
    def tobytes(self):
        if MODE == "env":
            return ",".join(sorted(os.environ)).encode()
        return b"\\xff\\xd8\\xff frame"


def imencode(extension, frame, options):
    return True, _Buffer()
"""


@pytest.fixture
def fake_cv2(tmp_path, monkeypatch):
    """A stand-in for OpenCV that the real decoding process imports."""
    folder = tmp_path / "fake"
    folder.mkdir()
    (folder / "cv2.py").write_text(FAKE_CV2)
    monkeypatch.setenv("PYTHONPATH", str(folder))
    path = tmp_path / "v.mp4"
    path.write_bytes(MP4)

    def read(mode):
        (folder / "mode").write_text(mode)
        return video.extract_frame(path, 2000)

    return read


def test_a_frame_is_decoded_in_its_own_process(fake_cv2):
    assert fake_cv2("good") == (b"\xff\xd8\xff frame", 2000)


@pytest.mark.parametrize("mode", ["huge", "hang", "crash"])
def test_a_hostile_video_only_loses_its_frame(fake_cv2, monkeypatch, mode):
    monkeypatch.setattr(video, "FRAME_TIMEOUT_S", 3)
    with pytest.raises(video.FrameError, match="Không đọc được khung hình"):
        fake_cv2(mode)


def test_the_decoding_process_gets_no_secrets(fake_cv2, monkeypatch):
    for name in ("TRANSCRIBE_API_KEY", "OPENAI_API_KEY", "DATABASE_URL", "MEMORY_LAB_TOKEN"):
        monkeypatch.setenv(name, "secret")
    names = set(fake_cv2("env")[0].decode().split(","))
    assert {"PATH", "PYTHONPATH"} <= names
    assert names <= set(video.CHILD_ENV) | {"LC_CTYPE"}  # Python adds it itself


def test_only_a_short_tail_of_the_decoder_output_is_logged_without_paths(fake_cv2, caplog):
    with pytest.raises(video.FrameError):
        fake_cv2("noisy")
    [message] = [r.getMessage() for r in caplog.records if r.name == video.__name__]
    assert message.endswith("Invalid data END") and len(message) < 700
    assert "v.mp4" not in message and "secret" not in message and "/" not in message


# --- the language of files the app wrote ---

ENGLISH = "[00:00] The delivery moves to Thursday.\n\n[00:02] Please count the notebooks."


def detections(app) -> list[str]:
    """The texts sent for language detection from now on."""
    sent: list[str] = []
    real = app.pipeline.swift_ml._transport.handler

    def watching(request):
        if request.url.path == "/v1/text/detect-language":
            sent.append(json.loads(request.content)["text"])
        return real(request)

    app.pipeline.swift_ml._transport = httpx.MockTransport(watching)
    return sent


def transcribed(app, **params) -> dict:
    recording = upload(app, "standup.wav", WAV)
    ok(transcribe(app, recording, **params), 202)
    [job] = jobs_of(work(app), "transcribe")
    assert job["status"] == "completed", job
    return detail(app, job["result"]["document_id"])


def test_the_title_and_times_of_a_transcript_do_not_decide_its_language(tmp_path, monkeypatch):
    monkeypatch.setattr(TranscriptionClient, "transcribe", lambda self, path, **kw: ENGLISH)
    app = media_app(tmp_path, **STT)
    app.fake.language = "en"
    doc = transcribed(app)
    sent = detections(app)
    assert speech_info(app, doc)["language"] == "en"
    ok(analyze(app, doc), 202)
    work(app)
    assert len(sent) == 2
    for words in sent:
        assert "Thursday" in words and "chép lời" not in words and "00:0" not in words


def test_the_locale_a_transcript_was_made_in_is_used_instead_of_detection(tmp_path):
    app = media_app(tmp_path)
    app.fake.language = "vi"
    doc = transcribed(app, locale="en-GB")
    sent = detections(app)
    assert speech_info(app, doc)["language"] == "en" and speech_info(app, doc)["voice"]["language"].startswith("en")
    ok(analyze(app, doc), 202)
    work(app)
    assert read(app, doc)["insights"]["language"] == "en" and sent == []


def test_a_locale_that_did_not_make_the_transcript_is_not_used(tmp_path, monkeypatch):
    monkeypatch.setattr(TranscriptionClient, "transcribe", lambda self, path, **kw: ENGLISH)
    app = media_app(tmp_path, **STT)
    app.fake.language = "vi"
    doc = transcribed(app)
    app.fake.failure = _refused(422, "language_not_installed")
    recording = next(f for f in ok(app.get("/drive", headers=app.owner))["files"] if f["filename"] == "standup.wav")
    ok(transcribe(app, recording, locale="en-GB"), 202)
    [job] = jobs_of(work(app), "transcribe")
    assert job["status"] == "failed"
    app.fake.failure = None
    sent = detections(app)
    assert speech_info(app, doc)["language"] == "vi" and len(sent) == 1


def test_a_file_a_user_named_like_a_transcript_is_read_whole(tmp_path):
    app = media_app(tmp_path)
    app.fake.language = "en"
    doc = add(app, "Bản chép lời - họp.md", b"# B\xe1\xba\xa3n ch\xc3\xa9p l\xe1\xbb\x9di - x\n\n[00:00] Hello team.")
    work(app)
    sent = detections(app)
    speech_info(app, doc)
    assert sent and "chép lời" in sent[0]


def test_the_header_of_a_translation_is_left_out_of_the_sample(tmp_path):
    store = FileStore(tmp_path)
    blocks = [
        {"type": "quote", "text": "> Bản dịch máy (Apple Translation) của tệp “a.md”, phiên bản 1 (abc), từ tiếng Anh."},
        {"type": "text", "text": "Nội dung đã dịch."},
    ]
    assert generated.language_sample(store, translate.output_id("src"), blocks) == blocks  # no record yet
    store.put(translate.record_key("src"), {"jobs": {}, "versions": {}})
    assert generated.language_sample(store, translate.output_id("src"), blocks) == blocks[1:]
    assert generated.language_sample(store, "another", blocks) == blocks
