"""SwiftMLClient against httpx.MockTransport: requests as in the OpenAPI file, errors, privacy, limits."""

import base64
import io
import json
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from PIL import Image
from pydantic import ValidationError

from memory_lab.core.config import Settings
from memory_lab.observability import action_log
from memory_lab.providers.swift_ml import SwiftMLClient, SwiftMLError

BASE = "http://swift.test"
SECRET = "synthetic secret wording"


def image(fmt="PNG"):
    buffer = io.BytesIO()
    Image.new("RGB", (12, 8), "red").save(buffer, fmt)
    return buffer.getvalue()


def envelope(data, status=200):
    return httpx.Response(status, json={
        "success": True, "statusCode": status, "message": "ok", "path": "/", "timestamp": "2026-01-01T00:00:00Z",
        "data": data,
    })


def failure(status, code="bad_input"):
    return httpx.Response(status, json={
        "success": False, "statusCode": status, "message": SECRET, "path": "/", "error": {"code": code},
    })


class Server:
    def __init__(self, *responses):
        self.requests: list[httpx.Request] = []
        self.responses = list(responses)

    def __call__(self, request):
        request.read()
        self.requests.append(request)
        response = self.responses[min(len(self.requests), len(self.responses)) - 1]
        return response(request) if callable(response) else response

    @property
    def last(self):
        return self.requests[-1]


def client(*responses, **options):
    server = Server(*responses)
    return SwiftMLClient(BASE + "/", transport=httpx.MockTransport(server), **options), server


VISION = {"task": "t", "durationMs": 1, "annotations": [], "metrics": {}}


@pytest.mark.parametrize("name,path,query", [
    ("documents", "/v1/vision/documents", {"languages": "vi-VT,en-US"}),
    ("barcodes", "/v1/vision/barcodes", {}),
    ("classify", "/v1/vision/classify", {"limit": "5", "minConfidence": "0.1"}),
    ("aesthetics", "/v1/vision/aesthetics", {}),
    ("horizon", "/v1/vision/horizon", {}),
    ("lens_smudge", "/v1/vision/lens-smudge", {}),
    ("saliency", "/v1/vision/saliency", {"kind": "attention"}),
    ("faces", "/v1/vision/faces", {"quality": "true"}),
])
def test_vision_requests_send_the_raw_image(name, path, query):
    api, server = client(envelope(VISION))
    content = image()
    assert getattr(api, name)(content, "image/png") == VISION
    request = server.last
    assert (request.method, request.url.path, dict(request.url.params)) == ("POST", path, query)
    assert request.headers["content-type"] == "image/png"
    assert request.content == content


def test_query_options():
    api, server = client(envelope(VISION), languages="en-US")
    api.classify(image(), "image/png", limit=2, min_confidence=0.5)
    assert dict(server.last.url.params) == {"limit": "2", "minConfidence": "0.5"}
    api.saliency(image(), "image/png", kind="objectness")
    assert dict(server.last.url.params) == {"kind": "objectness"}
    api.documents(image(), "image/png")
    assert dict(server.last.url.params) == {"languages": "en-US"}


def test_images_are_prepared_before_they_are_sent():
    api, server = client(envelope(VISION))
    api.documents(image("WEBP"), "image/webp")
    assert server.last.headers["content-type"] == "image/png"
    assert server.last.content.startswith(b"\x89PNG")


def test_unreadable_image_sends_nothing():
    api, server = client(envelope(VISION))
    with pytest.raises(ValueError):
        api.barcodes(b"junk", "image/png")
    assert not server.requests


def test_featureprint_decodes_little_endian_floats():
    vector = base64.b64encode(struct.pack("<3f", 1.0, -2.5, 0.25)).decode()
    api, server = client(envelope(VISION | {"vector": vector}))
    assert api.featureprint(image(), "image/png") == [1.0, -2.5, 0.25]
    assert server.last.url.path == "/v1/vision/featureprint"


@pytest.mark.parametrize("data", [VISION, VISION | {"vector": "!!!"}, VISION | {"vector": "YWI="}])
def test_featureprint_without_a_usable_vector_fails(data):
    api, _ = client(envelope(data))
    with pytest.raises(SwiftMLError):
        api.featureprint(image(), "image/png")


@pytest.mark.parametrize("name,path,fmt,mime", [
    ("document_scan", "/v1/vision/document-scan", "jpeg", "image/jpeg"),
    ("foreground", "/v1/vision/foreground", "png", "image/png"),
])
def test_image_results(name, path, fmt, mime):
    api, server = client(httpx.Response(200, content=b"binary", headers={"content-type": mime}))
    assert getattr(api, name)(image(), "image/png") == (b"binary", mime)
    assert (server.last.url.path, dict(server.last.url.params)) == (path, {"format": fmt})


@pytest.mark.parametrize("response", [
    envelope(VISION),
    httpx.Response(200, content=b"", headers={"content-type": "image/png"}),
    failure(422),
])
def test_image_results_that_are_not_images_fail(response):
    api, _ = client(response)
    with pytest.raises(SwiftMLError):
        api.foreground(image(), "image/png")


def test_cluster_faces_sends_base64_images():
    data = {"durationMs": 1, "entities": [], "faces": []}
    api, server = client(envelope(data))
    png, webp = image(), image("WEBP")
    assert api.cluster_faces([("a", png, "image/png"), ("b", webp, "image/webp")]) == data
    assert server.last.url.path == "/v1/media/faces/cluster"
    first, second = json.loads(server.last.content)["images"]
    assert first == {"id": "a", "data": base64.b64encode(png).decode(), "fileExtension": "png"}
    assert (second["id"], second["fileExtension"]) == ("b", "png")
    assert base64.b64decode(second["data"]).startswith(b"\x89PNG")


def test_generate_is_always_on_device():
    api, server = client(envelope({"text": "xin chào", "provider": "on_device", "durationMs": 1}))
    assert api.generate("hi") == "xin chào"
    assert server.last.url.path == "/v1/llm/generate"
    assert json.loads(server.last.content) == {"prompt": "hi", "provider": "on_device"}
    api.generate("hi", instructions="short", max_tokens=50)
    assert json.loads(server.last.content) == {
        "prompt": "hi", "provider": "on_device", "instructions": "short", "maxTokens": 50,
    }
    with pytest.raises(TypeError):
        api.generate("hi", provider="private_cloud")


def test_structured_parses_the_json_string():
    schema = {"type": "object", "properties": {"total": {"type": "string"}}}
    api, server = client(envelope({"json": '{"total": "10"}', "provider": "on_device", "durationMs": 1}))
    assert api.structured("read", schema, instructions="exact") == {"total": "10"}
    assert server.last.url.path == "/v1/llm/structured"
    assert json.loads(server.last.content) == {
        "prompt": "read", "schema": schema, "provider": "on_device", "instructions": "exact",
    }


@pytest.mark.parametrize("data", [{"json": "not json"}, {"json": "[1]"}, {}])
def test_structured_with_unusable_json_fails(data):
    api, _ = client(envelope(data))
    with pytest.raises(SwiftMLError):
        api.structured("read", {})


def test_token_count_and_detect_language():
    counts = {"promptTokens": 3, "instructionsTokens": 0, "totalTokens": 3, "contextSize": 4096}
    api, server = client(envelope(counts))
    assert api.token_count("a b c") == counts
    assert server.last.url.path == "/v1/llm/token-count"
    assert json.loads(server.last.content) == {"prompt": "a b c"}
    api, server = client(envelope({"language": "vi", "hypotheses": []}), envelope({"hypotheses": []}))
    assert api.detect_language("chào") == "vi"
    assert server.last.url.path == "/v1/text/detect-language"
    assert json.loads(server.last.content) == {"text": "chào"}
    assert api.detect_language("?") is None


def translated(request):
    body = json.loads(request.content)
    return envelope({"translations": [{"sourceText": t, "targetText": t.upper()} for t in body["texts"]]})


def test_translate_batches_by_100_and_keeps_order():
    api, server = client(translated)
    texts = [f"t{i}" for i in range(205)]
    assert api.translate(texts, "en", "vi") == [t.upper() for t in texts]
    bodies = [json.loads(r.content) for r in server.requests]
    assert [len(b["texts"]) for b in bodies] == [100, 100, 5]
    assert all((b["target"], b["source"]) == ("en", "vi") for b in bodies)
    assert server.last.url.path == "/v1/translation/translate"
    api.translate(["a"], "en")
    assert "source" not in json.loads(server.last.content)
    assert api.translate([], "en") == []


def test_translate_with_missing_results_fails():
    api, _ = client(envelope({"translations": []}))
    with pytest.raises(SwiftMLError):
        api.translate(["a"], "en")


def test_speech_locales_and_voices():
    api, server = client(envelope({"locales": [{"identifier": "vi-VN", "status": "installed"}]}))
    assert api.speech_locales() == [{"identifier": "vi-VN", "status": "installed"}]
    assert (server.last.method, server.last.url.path) == ("GET", "/v1/speech/locales")
    api, server = client(envelope({"voices": [{"identifier": "v"}]}))
    assert api.voices("vi") == [{"identifier": "v"}]
    assert (server.last.url.path, dict(server.last.url.params)) == ("/v1/speech/voices", {"language": "vi"})
    api.voices()
    assert dict(server.last.url.params) == {}


def test_transcribe_streams_the_file(tmp_path):
    path = tmp_path / "clip.wav"
    path.write_bytes(b"RIFF" + b"\n\x00" * 100_000)
    data = {"locale": "vi-VN", "durationMs": 1, "text": "chào", "segments": []}
    api, server = client(envelope(data))
    assert api.transcribe(path, "audio/x-wav", "vi-VN") == data
    request = server.last
    assert (request.url.path, dict(request.url.params)) == ("/v1/speech/transcribe", {"locale": "vi-VN"})
    assert request.headers["content-type"] == "audio/wav"
    assert request.headers["content-length"] == str(path.stat().st_size)
    assert request.content == path.read_bytes()


def test_analyze_video(tmp_path):
    path = tmp_path / "clip.mkv"
    path.write_bytes(b"video")
    data = {"durationMs": 1, "highlights": [], "levels": []}
    api, server = client(envelope(data))
    assert api.analyze_video(path, "video/x-matroska") == data
    assert server.last.url.path == "/v1/media/video/analyze"
    assert server.last.headers["content-type"] == "application/octet-stream"
    assert server.last.content == b"video"


def test_media_above_100_mb_is_not_sent(tmp_path):
    path = tmp_path / "long.mp4"
    with path.open("wb") as handle:
        handle.truncate(100 * 1024 * 1024 + 1)
    api, server = client(envelope({}))
    with pytest.raises(SwiftMLError, match="quá lớn"):
        api.analyze_video(path, "video/mp4")
    with pytest.raises(SwiftMLError, match="quá lớn"):
        api.transcribe(path, "video/mp4", "vi-VN")
    assert not server.requests


def test_synthesize_returns_wav_bytes():
    api, server = client(httpx.Response(200, content=b"RIFF", headers={"content-type": "audio/wav"}))
    assert api.synthesize("xin chào") == b"RIFF"
    assert server.last.url.path == "/v1/speech/synthesize"
    assert json.loads(server.last.content) == {"text": "xin chào", "format": "wav"}
    api.synthesize("hi", language="en-US", voice="v1")
    assert json.loads(server.last.content) == {"text": "hi", "format": "wav", "language": "en-US", "voice": "v1"}


def test_unconfigured_client_sends_nothing():
    api = SwiftMLClient("  ")
    assert not api.configured
    with pytest.raises(SwiftMLError, match="SWIFT_ML_BASE_URL"):
        api.generate("hi")


def test_network_error():
    def refuse(request):
        raise httpx.ConnectError(SECRET)

    api, _ = client(refuse)
    with pytest.raises(SwiftMLError, match="ConnectError") as caught:
        api.generate("hi")
    assert SECRET not in str(caught.value)


@pytest.mark.parametrize("response,expected", [
    (failure(422, "no_document"), "HTTP 422.*no_document"),
    (failure(413, "payload_too_large"), "quá lớn"),
    (httpx.Response(502, text=SECRET), "HTTP 502"),
    (failure(500, SECRET), "HTTP 500"),
    (failure(200, "model_unavailable"), "model_unavailable"),
    (httpx.Response(200, text=SECRET), "JSON"),
    (httpx.Response(200, json=[1]), "JSON"),
    (httpx.Response(200, json={"success": True}), "data"),
])
def test_error_responses_never_quote_the_body(response, expected):
    api, _ = client(response)
    with pytest.raises(SwiftMLError, match=expected) as caught:
        api.generate("hi")
    assert SECRET not in str(caught.value)


def test_action_log_has_only_path_sizes_status_and_duration():
    action_log.clear()
    api, _ = client(envelope({"text": SECRET}), failure(500))
    api.generate(SECRET, instructions=SECRET)
    with pytest.raises(SwiftMLError):
        api.generate(SECRET)
    entries = action_log.query(q="swift_ml")
    assert len(entries) == 2
    assert SECRET not in json.dumps(entries)
    assert [sorted(e["attrs"]) for e in entries] == [["bytes", "http_status", "path", "response_bytes"]] * 2
    assert {e["attrs"]["path"] for e in entries} == {"/v1/llm/generate"}
    assert {e["attrs"]["http_status"] for e in entries} == {200, 500}


def test_clients_of_one_server_share_the_parallel_limit():
    lock = threading.Lock()
    running = peak = 0

    def slow(request):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.03)
        with lock:
            running -= 1
        return envelope({"text": ""})

    transport = httpx.MockTransport(slow)
    clients = [SwiftMLClient("http://limit.test", max_parallel=2, transport=transport) for _ in range(8)]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda api: api.generate("hi"), clients))
    assert peak == 2


def test_settings():
    defaults = Settings(_env_file=None)
    assert (defaults.swift_ml_base_url, defaults.swift_ml_timeout_s, defaults.swift_ml_languages,
            defaults.swift_ml_max_parallel) == ("", 60.0, "vi-VT,en-US", 4)
    assert not SwiftMLClient.from_settings(defaults).configured
    api = SwiftMLClient.from_settings(Settings(
        _env_file=None, swift_ml_base_url=BASE, swift_ml_timeout_s=5, swift_ml_languages="en-US",
        swift_ml_max_parallel=7,
    ))
    assert (api.configured, api.base_url, api.timeout, api.languages, api.max_parallel) == (True, BASE, 5, "en-US", 7)
    for value in (0, 17):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, swift_ml_max_parallel=value)


@pytest.mark.parametrize("value", [0, -1])
def test_a_parallel_limit_below_one_is_rejected(value):
    with pytest.raises(ValueError):
        SwiftMLClient("http://zero.test", max_parallel=value)
    assert SwiftMLClient("http://zero.test", max_parallel=1).max_parallel == 1


@pytest.mark.parametrize("unit", [{"sourceText": "a", "targetText": None}, {"sourceText": "a"}, "a"])
def test_translate_without_target_text_fails(unit):
    api, _ = client(envelope({"translations": [unit]}))
    with pytest.raises(SwiftMLError):
        api.translate(["a"], "en")
