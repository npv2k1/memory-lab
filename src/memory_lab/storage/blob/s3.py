"""S3 client over httpx with AWS Signature V4 and no SDK dependency.

Only calls every S3-compatible server implements are used (PUT, GET, HEAD, DELETE, ListObjectsV2,
multipart, presigned GET). The server is changed with S3_* variables, not code.
"""

from __future__ import annotations

import hashlib
import hmac
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from datetime import UTC, datetime
from io import BytesIO
from typing import BinaryIO
from urllib.parse import quote

import httpx

from memory_lab.observability import action_log

ALGORITHM = "AWS4-HMAC-SHA256"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
PART_SIZE = 16 * 1024 * 1024  # files above this use multipart; R2 needs equal-sized parts
STREAM_BYTES = 1024 * 1024


class BlobStoreError(RuntimeError):
    """The object store is unreachable or refused the request. Never contains credentials."""


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def _query_string(params: dict[str, str]) -> str:
    return "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in sorted(params.items()))


def _xml_values(body: bytes, tag: str) -> list[str]:
    """Text of every ``tag`` element, ignoring the XML namespace (servers differ)."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise BlobStoreError("s3: response is not XML") from exc
    return [el.text or "" for el in root.iter() if el.tag.rsplit("}", 1)[-1] == tag]


class S3BlobStore:
    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket: str,
        access_key: str,
        secret_key: str,
        region: str = "us-east-1",
        force_path_style: bool = True,
        public_endpoint_url: str = "",
        timeout: float = 60.0,
        part_size: int = PART_SIZE,
        transport: httpx.BaseTransport | None = None,
    ):
        self.endpoint_url = endpoint_url.rstrip("/")
        self.public_endpoint_url = public_endpoint_url.rstrip("/") or self.endpoint_url
        self.bucket = bucket
        self.region = region
        self.force_path_style = force_path_style
        self.part_size = part_size
        self._access_key = access_key
        self._secret_key = secret_key
        self._client = httpx.Client(timeout=timeout, transport=transport or httpx.HTTPTransport(retries=2))

    # --- signing ----------------------------------------------------------------------------

    def _object_url(self, endpoint: str, key: str) -> httpx.URL:
        url = httpx.URL(endpoint)
        path = f"/{quote(key, safe='/')}"
        if self.force_path_style:
            path = f"/{quote(self.bucket, safe='')}{path if key else ''}"
        else:
            url = url.copy_with(host=f"{self.bucket}.{url.host}")
        return url.copy_with(raw_path=(url.path.rstrip("/") + path).encode())

    def _signature(self, now: datetime, canonical_request: str) -> tuple[str, str]:
        day = now.strftime("%Y%m%d")
        scope = f"{day}/{self.region}/s3/aws4_request"
        to_sign = "\n".join(
            [ALGORITHM, now.strftime("%Y%m%dT%H%M%SZ"), scope, hashlib.sha256(canonical_request.encode()).hexdigest()]
        )
        key = f"AWS4{self._secret_key}".encode()
        for part in (day, self.region, "s3", "aws4_request"):
            key = _hmac(key, part)
        return scope, hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()

    def _request(
        self,
        method: str,
        key: str = "",
        *,
        params: dict[str, str] | None = None,
        data: bytes = b"",
        content_type: str | None = None,
        missing_ok: bool = False,
        timeout: float | None = None,
        stream: bool = False,
    ) -> httpx.Response:
        now = datetime.now(UTC)
        url = self._object_url(self.endpoint_url, key)
        query = _query_string(params or {})
        payload_hash = hashlib.sha256(data).hexdigest() if data else EMPTY_SHA256
        headers = {
            "host": url.netloc.decode(),
            "x-amz-content-sha256": payload_hash,  # the server rejects a body that does not match
            "x-amz-date": now.strftime("%Y%m%dT%H%M%SZ"),
        }
        if content_type:
            headers["content-type"] = content_type
        signed = ";".join(sorted(headers))
        canonical = "\n".join(
            [method, url.raw_path.decode(), query, *(f"{k}:{headers[k]}" for k in sorted(headers)), "", signed, payload_hash]
        )
        scope, signature = self._signature(now, canonical)
        headers["authorization"] = (
            f"{ALGORITHM} Credential={self._access_key}/{scope}, SignedHeaders={signed}, Signature={signature}"
        )
        if query:
            url = url.copy_with(raw_path=url.raw_path + b"?" + query.encode())
        action = f"s3 {method}"
        with action_log.span("blob", action, bucket=self.bucket, key=key, bytes=len(data)) as span:
            try:
                kwargs = {} if timeout is None else {"timeout": timeout}
                request = self._client.build_request(method, url, content=data or None, headers=headers, **kwargs)
                response = self._client.send(request, stream=stream)
                if stream and not response.is_success:
                    response.read()  # the error code is in the body; reading also releases the connection
            except httpx.HTTPError as exc:
                raise BlobStoreError(f"{action}: {type(exc).__name__}") from exc
            span["http_status"] = response.status_code
            if response.is_success or (missing_ok and response.status_code == 404):
                return response
            code = ""
            if response.content:
                try:
                    code = " " + "".join(_xml_values(response.content, "Code")[:1])
                except BlobStoreError:
                    pass
            raise BlobStoreError(f"{action}: HTTP {response.status_code}{code}")

    # --- objects ----------------------------------------------------------------------------

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self.put_stream(key, BytesIO(data), len(data), content_type)

    def put_stream(
        self, key: str, stream: BinaryIO, size: int, content_type: str = "application/octet-stream"
    ) -> None:
        """Upload ``size`` bytes, holding at most one part in memory."""
        if size <= self.part_size:
            self._request("PUT", key, data=stream.read(size), content_type=content_type)
            return
        created = self._request("POST", key, params={"uploads": ""}, content_type=content_type)
        upload_id = "".join(_xml_values(created.content, "UploadId")[:1])
        if not upload_id:
            raise BlobStoreError("s3 POST: multipart upload has no UploadId")
        try:
            parts = []
            for number, offset in enumerate(range(0, size, self.part_size), start=1):
                part = self._request(
                    "PUT", key, params={"partNumber": str(number), "uploadId": upload_id},
                    data=stream.read(min(self.part_size, size - offset)),
                )
                parts.append(
                    f"<Part><PartNumber>{number}</PartNumber><ETag>{part.headers.get('etag', '')}</ETag></Part>"
                )
            body = f"<CompleteMultipartUpload>{''.join(parts)}</CompleteMultipartUpload>".encode()
            done = self._request("POST", key, params={"uploadId": upload_id}, data=body, content_type="application/xml")
            # S3 can answer 200 and still report a failure in the body of this one call.
            if _xml_values(done.content, "Code"):
                raise BlobStoreError(f"s3 POST: {_xml_values(done.content, 'Code')[0]}")
        except BlobStoreError:
            try:
                self._request("DELETE", key, params={"uploadId": upload_id}, missing_ok=True)
            except BlobStoreError:
                pass  # report the original failure
            raise

    def get(self, key: str) -> bytes:
        response = self._request("GET", key, missing_ok=True)
        if response.status_code == 404:
            raise FileNotFoundError(f"Object not found: {key}")
        return response.content

    def stream(self, key: str) -> Iterator[bytes]:
        response = self._request("GET", key, missing_ok=True, stream=True)
        try:
            if response.status_code == 404:
                raise FileNotFoundError(f"Object not found: {key}")
            yield from response.iter_bytes(STREAM_BYTES)
        except httpx.HTTPError as exc:  # the connection dropped halfway
            raise BlobStoreError(f"s3 GET: {type(exc).__name__}") from exc
        finally:
            response.close()

    def head(self, key: str) -> int | None:
        response = self._request("HEAD", key, missing_ok=True)
        return None if response.status_code == 404 else int(response.headers.get("content-length", 0))

    def delete(self, key: str) -> None:
        self._request("DELETE", key, missing_ok=True)

    def list(self, prefix: str) -> list[str]:
        return [key for (key,) in self._list(prefix, "Key")]

    def list_modified(self, prefix: str) -> dict[str, datetime]:
        return {key: datetime.fromisoformat(at) for key, at in self._list(prefix, "Key", "LastModified")}

    def _list(self, prefix: str, *tags: str) -> Iterator[tuple[str, ...]]:
        """The given fields of every object, page by page."""
        params = {"list-type": "2", "prefix": prefix}
        while True:
            body = self._request("GET", params=params).content
            yield from zip(*(_xml_values(body, tag) for tag in tags), strict=True)
            token = "".join(_xml_values(body, "NextContinuationToken")[:1])
            if not token:
                return
            params["continuation-token"] = token

    def presign_get(
        self, key: str, ttl: int, filename: str | None = None, *, inline: bool = False, content_type: str = ""
    ) -> str:
        now = datetime.now(UTC)
        url = self._object_url(self.public_endpoint_url, key)
        params = {
            "X-Amz-Algorithm": ALGORITHM,
            "X-Amz-Credential": f"{self._access_key}/{now:%Y%m%d}/{self.region}/s3/aws4_request",
            "X-Amz-Date": now.strftime("%Y%m%dT%H%M%SZ"),
            "X-Amz-Expires": str(ttl),
            "X-Amz-SignedHeaders": "host",
        }
        if filename:
            kind = "inline" if inline else "attachment"
            params["response-content-disposition"] = f"{kind}; filename*=UTF-8''{quote(filename, safe='')}"
        if content_type:  # equal files share one object, whose stored type is that of the first upload
            params["response-content-type"] = content_type
        query = _query_string(params)
        canonical = "\n".join(
            ["GET", url.raw_path.decode(), query, f"host:{url.netloc.decode()}", "", "host", "UNSIGNED-PAYLOAD"]
        )
        _scope, signature = self._signature(now, canonical)
        return f"{url}?{query}&X-Amz-Signature={signature}"

    def check(self) -> None:
        self._request("HEAD", timeout=3.0)
