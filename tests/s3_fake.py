"""In-memory S3 server for httpx.MockTransport. Signatures are checked in test_s3_integration.py."""

from datetime import UTC, datetime
from urllib.parse import parse_qs, unquote
from xml.sax.saxutils import escape

import httpx

from memory_lab.storage.blob import DocumentBlobs, S3BlobStore


NOW = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class FakeS3:
    def __init__(self, page_size: int = 2):
        self.objects: dict[str, bytes] = {}
        self.modified: dict[str, str] = {}  # upload times other than now
        self.uploads: dict[str, dict[int, bytes]] = {}
        self.requests: list[tuple[str, str]] = []
        self.page_size = page_size
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("offline")
        key = unquote(request.url.raw_path.decode().split("?")[0]).removeprefix("/bucket").lstrip("/")
        query = {k: v[0] for k, v in parse_qs(request.url.query.decode(), keep_blank_values=True).items()}
        self.requests.append((request.method, key))
        match request.method:
            case "POST" if "uploads" in query:
                self.uploads["u1"] = {}
                return httpx.Response(200, text="<R xmlns='urn:s3'><UploadId>u1</UploadId></R>")
            case "POST":
                parts = self.uploads.pop(query["uploadId"])
                self.objects[key] = b"".join(parts[n] for n in sorted(parts))
                return httpx.Response(200, text="<R/>")
            case "PUT" if "partNumber" in query:
                self.uploads[query["uploadId"]][int(query["partNumber"])] = request.content
                return httpx.Response(200, headers={"etag": '"x"'})
            case "PUT":
                self.objects[key] = request.content
                return httpx.Response(200)
            case "DELETE":
                self.objects.pop(key, None)
                return httpx.Response(204)
            case "GET" if "list-type" in query:
                keys = sorted(k for k in self.objects if k.startswith(query["prefix"]))
                start = int(query.get("continuation-token", 0))
                page = "".join(f"<Contents><Key>{escape(k)}</Key><LastModified>{self.modified.get(k, NOW)}</LastModified></Contents>" for k in keys[start:start + self.page_size])
                more = start + self.page_size
                token = f"<NextContinuationToken>{more}</NextContinuationToken>" if more < len(keys) else ""
                return httpx.Response(200, text=f"<R xmlns='urn:s3'>{page}{token}</R>")
        if not key:
            return httpx.Response(200)
        if key not in self.objects:
            return httpx.Response(404)
        return httpx.Response(200, content=self.objects[key])

    def store(self, **kwargs) -> S3BlobStore:
        return S3BlobStore(
            endpoint_url="http://s3.test", bucket="bucket", access_key="AK", secret_key="secret-value",
            transport=httpx.MockTransport(self), **kwargs,
        )

    def blobs(self, tenant_id: str = "default", **kwargs) -> DocumentBlobs:
        return DocumentBlobs(self.store(), tenant_id, **kwargs)
