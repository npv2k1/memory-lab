import os
from unittest import mock

from memory_lab.core.models import MemoryRecord
from memory_lab.memory.strategies import MemoryRecordStore
from memory_lab.storage.filesystem.store import FileStore


def _record(memory_id: str, ts: str = "2026-12-01T00:00:00Z", **kw) -> MemoryRecord:
    return MemoryRecord(
        id=memory_id,
        strategy="zero_token",
        namespace="ns",
        content=kw.pop("content", f"content {memory_id}"),
        summary="s",
        session_id=kw.pop("session_id", "s1"),
        timestamp=ts,
        **kw,
    )


def test_repeated_list_does_not_reparse_unchanged_files(tmp_path):
    store = FileStore(tmp_path)
    records = MemoryRecordStore(store)
    for i in range(5):
        records.save(_record(f"r{i}", ts=f"2026-12-0{i + 1}T00:00:00Z"))

    fresh = MemoryRecordStore(store)
    with mock.patch.object(MemoryRecord, "model_validate", wraps=MemoryRecord.model_validate) as parse:
        assert [r.id for r in fresh.list()] == ["r4", "r3", "r2", "r1", "r0"]
        first = parse.call_count
        fresh.list()
        fresh.list(session_id="s1")
        fresh.get("r2")
        assert parse.call_count == first == 5


def test_cache_sees_writes_from_another_store_instance(tmp_path):
    store = FileStore(tmp_path)
    reader = MemoryRecordStore(store)
    writer = MemoryRecordStore(FileStore(tmp_path))  # simulates another process
    writer.save(_record("a"))
    assert [r.id for r in reader.list()] == ["a"]

    writer.save(_record("b", ts="2026-12-05T00:00:00Z"))
    assert [r.id for r in reader.list()] == ["b", "a"]

    writer.mark_deleted("a")
    assert [r.id for r in reader.list()] == ["b"]
    assert [r.id for r in reader.list(include_deleted=True)] == ["b", "a"]

    store.path("memory/records/b.json").unlink()
    assert reader.list() == []


def test_get_and_delete_through_cache(tmp_path):
    records = MemoryRecordStore(FileStore(tmp_path))
    records.save(_record("x"))
    assert records.get("x").id == "x"
    assert records.mark_deleted("x") is True
    assert records.mark_deleted("x") is False
    try:
        records.get("x")
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("deleted record must not be returned")
    assert records.get("x", include_deleted=True).deleted is True


def test_cache_refreshes_even_when_directory_timestamp_is_unchanged(tmp_path):
    store = FileStore(tmp_path)
    reader = MemoryRecordStore(store)
    writer = MemoryRecordStore(FileStore(tmp_path))
    writer.save(_record("a", content="old"))
    assert reader.get("a").content == "old"
    # Some filesystems report unchanged directory metadata after an atomic replace.
    directory = store.path("memory/records")
    st = directory.stat()

    def keep_timestamp():
        os.utime(directory, ns=(st.st_atime_ns, st.st_mtime_ns))

    writer.save(_record("a", content="new"))
    keep_timestamp()
    assert reader.get("a").content == "new"
    writer.save(_record("b"))
    keep_timestamp()
    assert {r.id for r in reader.list()} == {"a", "b"}
    writer.mark_deleted("a")
    keep_timestamp()
    assert [r.id for r in reader.list()] == ["b"]
    store.path("memory/records/b.json").unlink()
    keep_timestamp()
    assert reader.list() == []
