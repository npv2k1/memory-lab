"""HTTP client for swift-ml, a server wrapping Apple's Vision, Foundation Models, Translation and Speech.

Every request stays on that server: LLM calls always ask for the ``on_device`` provider. action_log
spans record only the path, sizes, status and duration, and errors never quote a response body,
because both directions carry document content.
"""

from __future__ import annotations

import base64
import json
import re
import struct
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx

from memory_lab.core.config import Settings
from memory_lab.documents.images import prepare_image
from memory_lab.observability import action_log

MAX_MEDIA_BYTES = 100 * 1024 * 1024
TRANSLATE_BATCH = 100
MEDIA_TOO_LARGE = "Tệp quá lớn: swift-ml chỉ nhận âm thanh và video tối đa 100 MB"
CONNECT_TIMEOUT_S = 5.0  # a Mac that is asleep does not take the connection
# "Interactive" calls are made while a page loads, without anyone having asked for them.
INTERACTIVE_TIMEOUT_S = 5.0
SLOT_WAIT_S = 1.0
FAIL_FAST_S = 45.0  # after no answer, interactive calls do not try again for this long

_MEDIA_TYPES = {
    "audio/flac", "audio/mp4", "audio/mpeg", "audio/wav", "audio/x-caf", "audio/x-m4a", "video/mp4",
    "video/quicktime",
}
_FILE_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/heic": "heic", "image/tiff": "tiff"}
_ERROR_CODE = re.compile(r"[A-Za-z0-9_.-]{1,64}")

_slots: dict[str, threading.BoundedSemaphore] = {}
_media_slots: dict[str, threading.BoundedSemaphore] = {}  # long calls, so they never take every slot
_slots_lock = threading.Lock()
_down_until: dict[str, float] = {}  # by base URL, on the monotonic clock
longest_media_timeout = 0.0  # of any client, so that no job is taken for dead while its call may still run


class SwiftMLError(RuntimeError):
    """Raised when swift-ml is not configured, unreachable, or returns an unusable response."""

    safe_to_log = True  # status and error code only, never the server's text
    status: int | None = None  # of the refusal, when the server answered
    code: str = ""
    unreachable: bool = False  # no answer at all: not connected, or timed out


class Withdrawn(Exception):
    """The caller took a request back after it got its slot, before anything was sent."""


class SwiftMLClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 60.0,
        languages: str = "vi-VT,en-US",
        max_parallel: int = 4,
        media_timeout: float = 600.0,
        transport: httpx.BaseTransport | None = None,
    ):
        if max_parallel < 1:  # a semaphore of 0 would block every request for good
            raise ValueError("max_parallel phải từ 1 trở lên")
        self.base_url = base_url.strip().rstrip("/")
        self.timeout = timeout
        self.media_timeout = media_timeout  # transcription and video analysis take far longer
        global longest_media_timeout
        longest_media_timeout = max(longest_media_timeout, media_timeout)
        self.languages = languages
        self.max_parallel = max_parallel
        self._transport = transport
        # Shared by every client of this server, so that several clients do not multiply the limit.
        with _slots_lock:
            self._slot = _slots.setdefault(self.base_url, threading.BoundedSemaphore(max_parallel))
            self._media_slot = _media_slots.setdefault(
                self.base_url, threading.BoundedSemaphore(max(1, max_parallel - 1))
            )

    @classmethod
    def from_settings(cls, settings: Settings) -> SwiftMLClient:
        return cls(
            settings.swift_ml_base_url,
            timeout=settings.swift_ml_timeout_s,
            languages=settings.swift_ml_languages,
            max_parallel=settings.swift_ml_max_parallel,
            media_timeout=settings.swift_ml_media_timeout_s,
        )

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    # --- images ---

    def documents(self, image: bytes, mime_type: str) -> dict:
        params = {"languages": self.languages} if self.languages else {}
        return self._vision("documents", image, mime_type, params)

    def barcodes(self, image: bytes, mime_type: str) -> dict:
        return self._vision("barcodes", image, mime_type)

    def classify(self, image: bytes, mime_type: str, *, limit: int = 5, min_confidence: float = 0.1) -> dict:
        return self._vision("classify", image, mime_type, {"limit": limit, "minConfidence": min_confidence})

    def aesthetics(self, image: bytes, mime_type: str) -> dict:
        return self._vision("aesthetics", image, mime_type)

    def horizon(self, image: bytes, mime_type: str) -> dict:
        return self._vision("horizon", image, mime_type)

    def lens_smudge(self, image: bytes, mime_type: str) -> dict:
        return self._vision("lens-smudge", image, mime_type)

    def saliency(self, image: bytes, mime_type: str, *, kind: str = "attention") -> dict:
        return self._vision("saliency", image, mime_type, {"kind": kind})

    def faces(self, image: bytes, mime_type: str) -> dict:
        return self._vision("faces", image, mime_type, {"quality": "true"})

    def featureprint(self, image: bytes, mime_type: str) -> list[float]:
        result = self._vision("featureprint", image, mime_type)
        try:
            raw = base64.b64decode(result["vector"], validate=True)
            if not raw:
                raise ValueError
            return list(struct.unpack(f"<{len(raw) // 4}f", raw))
        except (KeyError, TypeError, ValueError, struct.error) as exc:
            raise SwiftMLError("swift-ml không trả về vector đặc trưng hợp lệ") from exc

    def document_scan(self, image: bytes, mime_type: str) -> tuple[bytes, str]:
        return self._image_result("document-scan", image, mime_type, "jpeg")

    def foreground(self, image: bytes, mime_type: str) -> tuple[bytes, str]:
        return self._image_result("foreground", image, mime_type, "png")

    def cluster_faces(
        self, images: list[tuple[str, bytes, str]], *, ready: Callable[[], bool] | None = None
    ) -> dict:
        """``ready`` is asked once a slot is free; on False ``Withdrawn`` is raised and nothing is sent."""
        items = []
        for identity, content, mime_type in images:
            content, mime_type = prepare_image(content, mime_type)
            items.append({
                "id": identity,
                "data": base64.b64encode(content).decode("ascii"),
                "fileExtension": _FILE_EXTENSIONS[mime_type],
            })
        payload = json.dumps({"images": items}).encode()
        with self._media_slot:  # a long call like audio and video: it never takes every slot
            response = self._send(
                "cluster_faces", "POST", "/v1/media/faces/cluster", content=payload, size=len(payload),
                content_type="application/json", ready=ready,
                timeout=self.media_timeout,  # many images take far longer
            )
        return _data(response)

    # --- text ---

    def generate(self, prompt: str, *, instructions: str = "", max_tokens: int | None = None) -> str:
        body: dict[str, Any] = {"prompt": prompt, "provider": "on_device"}
        if instructions:
            body["instructions"] = instructions
        if max_tokens is not None:
            body["maxTokens"] = max_tokens
        data = self._json("generate", "/v1/llm/generate", body=body)
        return self._field(data, "text", str)

    def structured(
        self, prompt: str, schema: dict, *, instructions: str = "", max_tokens: int | None = None
    ) -> dict:
        body: dict[str, Any] = {"prompt": prompt, "schema": schema, "provider": "on_device"}
        if instructions:
            body["instructions"] = instructions
        if max_tokens is not None:
            body["maxTokens"] = max_tokens
        data = self._json("structured", "/v1/llm/structured", body=body)
        try:
            value = json.loads(self._field(data, "json", str))
        except ValueError:
            value = None
        if not isinstance(value, dict):
            raise SwiftMLError("swift-ml trả về JSON có cấu trúc không hợp lệ")
        return value

    def token_count(self, prompt: str, instructions: str = "") -> dict:
        body = {"prompt": prompt}
        if instructions:
            body["instructions"] = instructions
        return self._json("token_count", "/v1/llm/token-count", body=body)

    def detect_language(self, text: str, *, interactive: bool = False) -> str | None:
        return self._json(
            "detect_language", "/v1/text/detect-language", body={"text": text}, interactive=interactive
        ).get("language")

    def translation_status(self, source: str, target: str) -> str | None:
        """"installed", "supported" (the pair needs a download on the Mac) or "unsupported"."""
        data = self._json(
            "translation_languages", "/v1/translation/languages", method="GET", params={"source": source}
        )
        found = self._field(data, "languages", list)
        return next((item.get("status") for item in found if item.get("code") == target), None)

    def translate(self, texts: list[str], target: str, source: str | None = None) -> list[str]:
        translated: list[str] = []
        for start in range(0, len(texts), TRANSLATE_BATCH):
            batch = texts[start:start + TRANSLATE_BATCH]
            body: dict[str, Any] = {"texts": batch, "target": target}
            if source:
                body["source"] = source
            data = self._json("translate", "/v1/translation/translate", body=body)
            try:
                results = [unit["targetText"] for unit in data["translations"]]
            except (KeyError, TypeError) as exc:
                raise SwiftMLError("swift-ml trả về bản dịch không đúng định dạng") from exc
            if not all(isinstance(result, str) for result in results):
                raise SwiftMLError("swift-ml trả về bản dịch không đúng định dạng")
            if len(results) != len(batch):
                raise SwiftMLError("swift-ml trả về thiếu bản dịch")
            translated.extend(results)
        return translated

    # --- media ---

    def speech_locales(self, *, interactive: bool = False) -> list[dict]:
        data = self._json("speech_locales", "/v1/speech/locales", method="GET", interactive=interactive)
        return self._field(data, "locales", list)

    def voices(self, language: str | None = None, *, interactive: bool = False) -> list[dict]:
        params = {"language": language} if language else {}
        data = self._json("voices", "/v1/speech/voices", method="GET", params=params, interactive=interactive)
        return self._field(data, "voices", list)

    def transcribe(self, path: Path, mime_type: str, locale: str) -> dict:
        return self._media("transcribe", "/v1/speech/transcribe", path, mime_type, {"locale": locale})

    def analyze_video(self, path: Path, mime_type: str) -> dict:
        return self._media("analyze_video", "/v1/media/video/analyze", path, mime_type, {})

    def synthesize(self, text: str, *, language: str | None = None, voice: str | None = None) -> bytes:
        body = {"text": text, "format": "wav"}
        if language:
            body["language"] = language
        if voice:
            body["voice"] = voice
        payload = json.dumps(body).encode()
        response = self._send(
            "synthesize", "POST", "/v1/speech/synthesize", content=payload, size=len(payload),
            content_type="application/json",
        )
        return self._binary(response, "audio/")[0]

    # --- transport ---

    def _send(
        self,
        action: str,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        content: Any = None,
        size: int = 0,
        content_type: str = "",
        timeout: float | None = None,
        interactive: bool = False,
        ready: Callable[[], bool] | None = None,
    ) -> httpx.Response:
        if not self.configured:
            raise SwiftMLError("Chưa cấu hình xử lý Apple: đặt SWIFT_ML_BASE_URL")
        headers = {"Content-Type": content_type} if content_type else {}
        total = INTERACTIVE_TIMEOUT_S if interactive else timeout or self.timeout
        limits = httpx.Timeout(total, connect=min(CONNECT_TIMEOUT_S, total))
        with self._turn(interactive), _confirmed(ready), action_log.span(
            "provider", f"swift_ml_{action}", path=path, bytes=size
        ) as span:
            try:
                with httpx.Client(timeout=limits, transport=self._transport) as client:
                    response = client.request(
                        method, f"{self.base_url}{path}", params=params, content=content, headers=headers,
                    )
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                error = SwiftMLError(f"Không gọi được swift-ml: {type(exc).__name__}")
                error.unreachable = isinstance(exc, httpx.TransportError)
                if error.unreachable:
                    _down_until[self.base_url] = time.monotonic() + FAIL_FAST_S
                raise error from exc
            _down_until.pop(self.base_url, None)
            span["http_status"] = response.status_code
            span["response_bytes"] = len(response.content)
            if response.is_error:
                raise _refusal(response)
            return response

    @contextmanager
    def _turn(self, interactive: bool):
        """One of the ``max_parallel`` slots. An interactive call gives up instead of holding up a request
        thread: at once while the server is known not to answer, soon when every slot is taken."""
        if not interactive:
            with self._slot:
                yield
            return
        self._give_up_if_down()
        if not self._slot.acquire(timeout=SLOT_WAIT_S):
            raise SwiftMLError("swift-ml đang bận, hãy thử lại sau")
        try:
            self._give_up_if_down()  # it may have gone silent while this one waited
            yield
        finally:
            self._slot.release()

    def _give_up_if_down(self) -> None:
        if time.monotonic() < _down_until.get(self.base_url, 0):
            error = SwiftMLError("Không gọi được swift-ml: máy chủ vừa không trả lời")
            error.unreachable = True
            raise error

    def _json(
        self,
        action: str,
        path: str,
        *,
        method: str = "POST",
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        interactive: bool = False,
    ) -> dict:
        payload = None if body is None else json.dumps(body).encode()
        response = self._send(
            action, method, path, params=params, content=payload, size=len(payload or b""),
            content_type="application/json" if payload else "", interactive=interactive,
        )
        return _data(response)

    def _vision(self, name: str, image: bytes, mime_type: str, params: dict[str, Any] | None = None) -> dict:
        content, content_type = prepare_image(image, mime_type)
        response = self._send(
            name.replace("-", "_"), "POST", f"/v1/vision/{name}", params=params, content=content,
            size=len(content), content_type=content_type,
        )
        return _data(response)

    def _image_result(self, name: str, image: bytes, mime_type: str, output: str) -> tuple[bytes, str]:
        content, content_type = prepare_image(image, mime_type)
        response = self._send(
            name.replace("-", "_"), "POST", f"/v1/vision/{name}", params={"format": output}, content=content,
            size=len(content), content_type=content_type,
        )
        return self._binary(response, "image/")

    def _media(self, action: str, endpoint: str, path: Path, mime_type: str, params: dict[str, Any]) -> dict:
        size = path.stat().st_size
        if size > MAX_MEDIA_BYTES:
            raise SwiftMLError(MEDIA_TOO_LARGE)
        mime = "audio/wav" if mime_type == "audio/x-wav" else mime_type
        with self._media_slot, path.open("rb") as handle:
            response = self._send(
                action, "POST", endpoint, params=params, content=handle, size=size,
                content_type=mime if mime in _MEDIA_TYPES else "application/octet-stream",
                timeout=self.media_timeout,
            )
        return _data(response)

    @staticmethod
    def _binary(response: httpx.Response, family: str) -> tuple[bytes, str]:
        mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if not mime.startswith(family) or not response.content:
            raise SwiftMLError("swift-ml không trả về tệp kết quả hợp lệ")
        return response.content, mime

    @staticmethod
    def _field(data: dict, name: str, kind: type) -> Any:
        value = data.get(name)
        if not isinstance(value, kind):
            raise SwiftMLError(f"swift-ml trả về data thiếu trường {name}")
        return value


@contextmanager
def _confirmed(ready: Callable[[], bool] | None):
    if ready and not ready():
        raise Withdrawn
    yield


def _data(response: httpx.Response) -> dict:
    """The ``data`` of a successful envelope."""
    try:
        envelope = response.json()
    except ValueError as exc:
        raise SwiftMLError("swift-ml trả về dữ liệu không phải JSON") from exc
    if not isinstance(envelope, dict):
        raise SwiftMLError("swift-ml trả về JSON không đúng định dạng")
    if envelope.get("success") is False:
        raise _refusal(response)
    data = envelope.get("data")
    if not isinstance(data, dict):
        raise SwiftMLError("swift-ml trả về phản hồi thiếu data")
    return data


def _refusal(response: httpx.Response) -> SwiftMLError:
    """Status and ``error.code`` only: the message and body may quote the document."""
    try:
        code = response.json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        code = None
    text = f"swift-ml trả về HTTP {response.status_code}"
    if isinstance(code, str) and _ERROR_CODE.fullmatch(code):
        text += f" ({code})"
    if response.status_code == 413:
        text += ": tệp quá lớn đối với dịch vụ"
    error = SwiftMLError(text)
    error.status = response.status_code
    error.code = code if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else ""
    return error
