"""Runs against a real S3 server, which verifies the signatures. CI starts Garage for it.

S3_TEST_ENDPOINT, S3_TEST_BUCKET, S3_TEST_REGION, S3_TEST_ACCESS_KEY, S3_TEST_SECRET_KEY
"""

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from memory_lab.storage.blob import BlobStoreError, S3BlobStore

pytestmark = pytest.mark.skipif(not os.getenv("S3_TEST_ENDPOINT"), reason="S3_TEST_ENDPOINT is not set")


def open_store(**overrides) -> S3BlobStore:
    options = dict(
        endpoint_url=os.environ["S3_TEST_ENDPOINT"],
        bucket=os.environ["S3_TEST_BUCKET"],
        region=os.getenv("S3_TEST_REGION", "garage"),
        access_key=os.environ["S3_TEST_ACCESS_KEY"],
        secret_key=os.environ["S3_TEST_SECRET_KEY"],
    )
    return S3BlobStore(**{**options, **overrides})


def test_object_round_trip():
    store = open_store(part_size=5 * 1024 * 1024)
    store.check()
    prefix = f"test/{uuid4().hex}"
    small, large = f"{prefix}/tài liệu + a=b.txt", f"{prefix}/large.bin"
    content = os.urandom(11 * 1024 * 1024)
    try:
        store.put(small, b"hello", "text/plain")
        store.put(large, content)  # three parts
        assert store.head(small) == 5 and store.head(large) == len(content)
        assert store.get(large) == content
        assert store.head(f"{prefix}/none") is None
        assert sorted(store.list(f"{prefix}/")) == sorted([small, large])
        ages = [datetime.now(UTC) - at for at in store.list_modified(f"{prefix}/").values()]
        assert len(ages) == 2 and max(ages) < timedelta(minutes=10)

        response = httpx.get(store.presign_get(small, 60, "báo cáo.txt"))
        assert response.content == b"hello"
        assert "attachment" in response.headers["content-disposition"]
    finally:
        for key in (small, large):
            store.delete(key)
    assert store.list(f"{prefix}/") == []


def test_wrong_key_is_rejected():
    with pytest.raises(BlobStoreError, match="HTTP 403"):
        open_store(secret_key="0" * 64).check()
