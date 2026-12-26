"""Trash, daily upkeep, storage usage, vector reuse and chunk sizes in tokens (#34, P4)."""

import os
import threading
import time

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from apps.api.main import create_app
from memory_lab.core.config import Settings
from memory_lab.core.models import PipelineConfig
from memory_lab.documents.chunkers import sizes
from memory_lab.documents.chunkers.sizes import Ruler
from memory_lab.documents.chunkers.strategies import FixedChunker, split_range
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.enterprise import maintenance
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.qdrant.index import QdrantIndex
from tests.s3_fake import FakeS3

CONFIG = {"parser": "text", "chunker": "fixed", "enrich": True}
OLD = "2020-01-01T00:00:00.000Z"


class Embeddings:
    def __init__(self):
        self.texts: list[str] = []

    def embed(self, texts):
        self.texts += texts
        return [[1.0, float(len(t))] for t in texts]


def make_app(tmp_path, blobs=None, **settings):
    pipeline = DocumentPipeline(
        FileStore(tmp_path, blobs), Embeddings(), QdrantIndex(QdrantClient(":memory:"), "docs"), "fake"
    )
    client = TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path, **settings), pipeline))
    client.pipeline = pipeline
    return client


@pytest.fixture
def app(tmp_path):
    return make_app(tmp_path)


def add(app, text, name="a.txt", *, process=True, **params):
    doc = app.post("/documents", files={"file": (name, text.encode())}, params=params).json()
    if process:
        response = app.post(f"/documents/{doc['id']}/versions/{doc['version']}/process", json=CONFIG)
        assert response.status_code == 200, response.text
        doc["run"] = response.json()
    return doc


def found(app, query="Qdrant", **params):
    """Filenames found by each search mode, which must agree."""
    results = [
        {hit["chunk"]["filename"] for hit in app.get("/search", params={"q": query, "mode": mode, **params}).json()}
        for mode in ("dense", "sparse", "graph")
    ]
    assert results[0] == results[1] == results[2]
    return results[0]


def expire(app, doc):
    stored = app.pipeline.store.document(doc["id"], doc["version"])
    app.pipeline.store.save_document(stored.model_copy(update={"purge_after": "2020-01-01T00:00:00Z"}))


# --- Trash ------------------------------------------------------------------------------------


def test_trashed_document_is_hidden_everywhere_until_restored(app):
    doc = add(app, "Qdrant stores vectors.")
    url = f"/documents/{doc['id']}"
    body = app.delete(url).json()
    assert body["trashed"] is True and body["versions"] == [doc["version"]] and body["purge_after"] > "2026"

    assert found(app) == set() == found(app, versions="all") == found(app, pipeline_run_id=doc["run"]["pipeline_run_id"])
    assert app.get("/documents").json() == []
    assert [d["purge_after"] for d in app.get("/documents", params={"status": "trashed"}).json()] == [body["purge_after"]]
    overview = app.get("/knowledge/overview").json()
    assert (overview["documents_count"], overview["chunks_count"], overview["entities_count"]) == (0, 0, 0)
    assert app.get("/knowledge/graph", params={"entity": "Qdrant"}).json()["chunks"] == []
    assert app.get(f"{url}/versions/{doc['version']}/detail").status_code == 404
    assert app.post(f"{url}/versions/{doc['version']}/process", json=CONFIG).status_code == 422
    assert app.delete(url).json()["versions"] == []  # already there: the date does not move

    assert app.post(f"{url}/restore").json()["versions"] == [doc["version"]]
    assert found(app) == {"a.txt"}
    assert app.get("/documents").json()[0]["purge_after"] is None
    assert app.post("/documents/unknown/restore").status_code == 404
    assert app.delete("/documents/unknown").status_code == 404


def test_trashing_one_version_shows_the_previous_one(app):
    family = {"document_id": "7b1c3a52-7f0e-4a53-9d53-6d6f5d1c9b11"}
    add(app, "Qdrant one.", "old.txt", **family)
    new = add(app, "Qdrant two.", "new.txt", **family)
    assert found(app) == {"new.txt"}
    app.delete(f"/documents/{new['id']}", params={"version": new["version"]})
    assert found(app) == {"old.txt"}


def test_uploading_the_same_file_again_restores_it(app):
    doc = add(app, "Qdrant stores vectors.")
    app.delete(f"/documents/{doc['id']}")
    again = add(app, "Qdrant stores vectors.", process=False)
    assert (again["id"], again["status"], again["purge_after"]) == (doc["id"], "active", None)
    assert found(app) == {"a.txt"}


def test_document_trashed_while_it_is_processed_stays_hidden(app):
    doc = add(app, "Qdrant stores vectors.", process=False)
    embed = app.pipeline.embedding.embed

    def slow(texts):
        app.pipeline.trash_document(doc["id"])
        return embed(texts)

    app.pipeline.embedding.embed = slow
    app.post(f"/documents/{doc['id']}/versions/{doc['version']}/process", json=CONFIG)
    app.pipeline.embedding.embed = embed
    assert found(app) == set()
    app.post(f"/documents/{doc['id']}/restore")
    assert found(app) == {"a.txt"}


def test_failed_index_update_leaves_the_document_active(app, monkeypatch):
    doc = add(app, "Qdrant stores vectors.")

    def fail(*_args):
        raise ConnectionError("qdrant is down")

    with monkeypatch.context() as patch:
        patch.setattr(app.pipeline.index, "set_payload", fail)
        with pytest.raises(ConnectionError):
            app.pipeline.trash_document(doc["id"])
    assert len(app.get("/documents").json()) == 1
    assert app.delete(f"/documents/{doc['id']}").json()["versions"] == [doc["version"]]


@pytest.mark.parametrize("url", ["/documents/{id}?version=..&", "/documents/{id}?version=&", "/documents/{id}?version=.&",
                                 "/documents/%2e%2e?", "/documents/%2e?", "/runs/%2e%2e?", "/runs/%2e?"])
def test_ids_cannot_name_a_parent_folder(app, url):
    doc = add(app, "Qdrant stores vectors.")
    for purge in ("purge=true", ""):
        assert app.delete(url.format(id=doc["id"]) + purge).status_code in (404, 405, 422)
    assert app.pipeline.store.path(f"documents/{doc['id']}/{doc['version']}/raw.txt").exists()
    assert found(app) == {"a.txt"}


def test_trashed_text_cannot_be_read_through_runs_or_source(app):
    doc = add(app, "Qdrant stores vectors.")
    run, version = f"/runs/{doc['run']['pipeline_run_id']}", f"/documents/{doc['id']}/versions/{doc['version']}"
    urls = [f"{run}/manifest", f"{run}/chunks", f"{run}/normalized", f"{run}/events", f"{version}/source"]
    assert {app.get(url).status_code for url in urls} == {200}
    app.delete(f"/documents/{doc['id']}")
    assert {app.get(url).status_code for url in urls} == {404} and app.get("/runs").json() == []
    job = {"document_id": doc["id"], "version": doc["version"]}
    assert app.post("/jobs/process", json=job).status_code == 422
    assert app.post(f"{version}/process", params={"async_mode": True}, json=CONFIG).status_code == 422


def test_run_that_ends_during_the_trash_call_is_hidden(app, monkeypatch):
    doc = add(app, "Qdrant stores vectors.", process=False)
    config, save, threads = PipelineConfig(**CONFIG), app.pipeline.store.save_document, []

    def slow_save(document, **options):
        if document.status == "trashed":
            thread = threading.Thread(target=app.pipeline.process, args=(doc["id"], doc["version"], config))
            thread.start()
            threads.append(thread)
            thread.join(0.5)  # indexes its chunks, then waits for this call
        return save(document, **options)

    monkeypatch.setattr(app.pipeline.store, "save_document", slow_save)
    app.delete(f"/documents/{doc['id']}")
    threads[0].join(10)
    assert not threads[0].is_alive() and found(app) == set()


def test_failed_metadata_write_leaves_the_document_searchable(tmp_path):
    s3 = FakeS3()
    app = make_app(tmp_path, s3.blobs())
    doc = add(app, "Qdrant stores vectors.")
    s3.down = True
    assert app.delete(f"/documents/{doc['id']}").status_code == 503
    s3.down = False
    assert found(app) == {"a.txt"}
    # After a crash between the two writes, restore repairs the index.
    app.pipeline._set_index_status(app.pipeline.store.document(doc["id"], doc["version"]), "trashed")
    app.post(f"/documents/{doc['id']}/restore")
    assert found(app) == {"a.txt"}


def test_run_queued_before_the_trash_call_ends_as_failed(app):
    doc = add(app, "Qdrant stores vectors.", process=False)
    config = PipelineConfig(**CONFIG)
    app.pipeline.prepare_run(doc["id"], doc["version"], config)
    app.pipeline.trash_document(doc["id"])
    with pytest.raises(ValueError, match="trash"):
        app.pipeline.process(doc["id"], doc["version"], config)
    app.pipeline.store.write("runs/bad/manifest.json", b"")  # a damaged run does not block others
    app.post(f"/documents/{doc['id']}/restore")
    assert app.get("/documents").json()[0]["latest_run"]["status"] == "failed"


# --- Daily upkeep -------------------------------------------------------------------------------


def test_expired_trash_is_purged_once_a_day(tmp_path):
    app = make_app(tmp_path, document_trash_days=7)
    kept, gone = add(app, "Qdrant kept.", "kept.txt"), add(app, "Qdrant gone.", "gone.txt")
    for doc in (kept, gone):
        app.delete(f"/documents/{doc['id']}")
    expire(app, gone)
    registry, store = app.app.state.registry, app.pipeline.store
    assert maintenance.run_due in app.app.state.job_queue.periodic
    assert maintenance.run_due(registry) == 1
    assert [d["filename"] for d in app.get("/documents", params={"status": "trashed"}).json()] == ["kept.txt"]
    assert store.get(maintenance.REPORT_KEY)["purged"] == 1
    assert not store.path(f"documents/{gone['id']}").exists()

    expire(app, kept)
    assert maintenance.run_due(registry) == 0  # done today
    store.put(maintenance.REPORT_KEY, {"started_at": "2020-01-01T00:00:00Z"})
    assert maintenance.run_due(registry) == 1
    assert app.get("/documents", params={"status": "trashed"}).json() == []


def test_document_restored_during_the_purge_is_kept(app, monkeypatch):
    docs = [add(app, f"Qdrant {i}", f"{i}.txt") for i in range(3)]
    for doc in docs:
        app.delete(f"/documents/{doc['id']}")
        expire(app, doc)
    delete, kept = app.pipeline.delete_document, []

    def restore_another_first(identity, version, **options):
        if not kept:
            kept.append(next(d for d in docs if d["id"] != identity))
            app.post(f"/documents/{kept[0]['id']}/restore")
            gone = next(d for d in docs if d["id"] not in (identity, kept[0]["id"]))
            delete(gone["id"])  # and a user purges the third one
        return delete(identity, version, **options)

    monkeypatch.setattr(app.pipeline, "delete_document", restore_another_first)
    assert app.pipeline.purge_expired() == 1
    assert found(app) == {kept[0]["filename"]}


def test_damaged_report_does_not_stop_maintenance(app):
    add(app, "x", process=False)
    app.pipeline.store.write(maintenance.REPORT_KEY, b"")
    assert maintenance.run_due(app.app.state.registry) == 1


def test_purge_keeps_an_original_only_the_bucket_knows_about(tmp_path):
    s3 = FakeS3()
    work = add(make_app(tmp_path / "old", s3.blobs()), "shared", bank_id="work", process=False)
    app = make_app(tmp_path / "new", s3.blobs())  # DATA_DIR lost, catalog not rebuilt yet
    doc = add(app, "shared", process=False)
    assert app.delete(f"/documents/{doc['id']}", params={"purge": True}).status_code == 200
    assert work["storage_key"] in s3.objects


def test_orphaned_blobs_are_removed_after_a_day(tmp_path):
    s3 = FakeS3()
    app = make_app(tmp_path / "data", s3.blobs())
    doc, trashed = add(app, "kept", process=False), add(app, "in the trash", "b.txt", process=False)
    app.delete(f"/documents/{trashed['id']}")
    blobs = app.pipeline.store.blobs
    old, fresh = blobs.blob_key("a" * 64), blobs.blob_key("b" * 64)
    s3.objects |= {old: b"x", fresh: b"y"}
    s3.modified = {key: OLD for key in s3.objects if key != fresh}
    keys = set(s3.objects)

    assert app.pipeline.store.collect_garbage() == {"orphans_removed": 1, "missing": []}
    assert keys - set(s3.objects) == {old}
    # A server started with an empty DATA_DIR must not treat the whole bucket as garbage.
    assert FileStore(tmp_path / "empty", s3.blobs()).collect_garbage()["orphans_removed"] == 0
    assert doc["storage_key"] in s3.objects


def test_local_upload_without_metadata_is_removed_after_a_day(app):
    add(app, "kept", process=False)
    root = app.pipeline.store.path("documents")
    for name, age in (("old", 2 * 86400), ("new", 0)):
        (root / name / "v").mkdir(parents=True)
        os.utime(root / name / "v", (time.time() - age,) * 2)
    assert app.pipeline.store.collect_garbage()["orphans_removed"] == 1
    assert not (root / "old" / "v").exists() and (root / "new" / "v").exists()


@pytest.mark.parametrize("in_s3", [True, False])
def test_missing_original_is_reported_by_ready(tmp_path, in_s3):
    s3 = FakeS3()
    app = make_app(tmp_path, s3.blobs() if in_s3 else None)
    doc = add(app, "content", process=False)
    if in_s3:
        del s3.objects[doc["storage_key"]]
    else:
        app.pipeline.store.path(f"documents/{doc['id']}/{doc['version']}/raw.txt").unlink()
    assert app.get("/ready").json()["missing_originals"] == 0
    maintenance.run_due(app.app.state.registry)
    ready = app.get("/ready")
    assert ready.status_code == 200
    assert (ready.json()["status"], ready.json()["missing_originals"]) == ("degraded", 1)
    assert app.pipeline.store.get(maintenance.REPORT_KEY)["missing"][0]["filename"] == "a.txt"
    add(app, "content", process=False)  # uploading the file again repairs it
    assert app.pipeline.store.collect_garbage()["missing"] == []


# --- Usage --------------------------------------------------------------------------------------


def test_storage_usage(tmp_path):
    app = make_app(tmp_path, FakeS3().blobs())
    add(app, "12345678")
    add(app, "12345678", bank_id="work", process=False)  # same object
    add(app, "# 12", "b.md", bank_id="work")
    trashed = add(app, "123", "c.txt")
    app.delete(f"/documents/{trashed['id']}")
    usage = app.get("/storage/usage").json()
    assert (usage["bytes"], usage["documents"], usage["chunks"]) == (15, 4, 2)
    assert usage["trash"] == {"bytes": 3, "documents": 1}
    assert usage["limits"]["max_storage_bytes"] > 0
    assert usage["banks"] == [
        {"bank_id": "work", "bytes": 12, "documents": 2, "chunks": 1},
        {"bank_id": "default", "bytes": 11, "documents": 2, "chunks": 1},
    ]
    assert {t["mime_type"]: t["bytes"] for t in usage["types"]} == {"text/plain": 11, "text/markdown": 4}
    assert [s["source"] for s in usage["sources"]] == ["upload"]


# --- Vector reuse -------------------------------------------------------------------------------


def test_new_version_embeds_only_changed_chunks(app):
    family = {"document_id": "7b1c3a52-7f0e-4a53-9d53-6d6f5d1c9b11"}
    config = {**CONFIG, "chunker": "heading", "size_unit": "chars", "chunk_size": 100, "overlap": 0}
    sections = [f"# Part {i}\n\nText of part {i} " + "word " * 12 for i in range(3)]
    texts = app.pipeline.embedding.texts

    def process(parts, **options):
        doc = add(app, "\n\n".join(parts), "a.md", process=False, **family)
        texts.clear()
        url = f"/documents/{doc['id']}/versions/{doc['version']}/process"
        return app.post(url, json={**config, **options}).json()

    assert process(sections)["reused_vectors"] == 0 and len(texts) == 3
    changed = [sections[0], sections[1] + "changed", sections[2]]
    manifest = process(changed)
    assert (manifest["chunk_count"], manifest["reused_vectors"], len(texts)) == (3, 2, 1)
    hits = app.pipeline.index.search([1.0, 1.0], 10, app.pipeline.namespace, {"version": manifest["version"]})
    assert len(hits) == 3
    # Without the title in front the embedded text differs, except for the section that is the title.
    assert process([*changed[:2], "# Part 9\n\n" + "other " * 12], contextual_header=False)["reused_vectors"] == 1


# --- Chunk sizes --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ({}, ("tokens", 512, 64)),
        ({"chunk_size": 1200, "overlap": 150}, ("chars", 1200, 150)),  # clients and queued jobs from before
        ({"chunk_size": 300}, ("chars", 300, 150)),
        ({"size_unit": "tokens", "chunk_size": 300}, ("tokens", 300, 64)),
        ({"size_unit": "chars"}, ("chars", 1200, 150)),
    ],
)
def test_sizes_without_a_unit_are_characters(tmp_path, given, expected):
    config = PipelineConfig(**given)
    assert (config.size_unit, config.chunk_size, config.overlap) == expected
    assert config.model_dump(exclude_unset=True) == given
    env = {f"default_{'chunk_overlap' if k == 'overlap' else k}": v for k, v in given.items()}
    saved = make_app(tmp_path, **env).get("/settings/features").json()["settings"]
    assert (saved["size_unit"], saved["chunk_size"], saved["overlap"]) == expected


def test_request_sizes_win_over_saved_ones_of_another_unit(app):
    app.put("/settings/features", json={"size_unit": "tokens", "chunk_size": 300})

    def saved(changes):
        settings = app.put("/settings/features", json=changes).json()["settings"]
        return [settings[name] for name in ("size_unit", "chunk_size", "overlap")]

    assert saved({"chunk_size": 1000}) == ["chars", 1000, 150]  # no unit: an older client
    assert saved({"size_unit": "tokens"}) == ["tokens", 512, 64]
    assert saved({"size_unit": "tokens", "chunk_size": 300, "overlap": 20}) == ["tokens", 300, 20]
    assert saved({"size_unit": "tokens", "overlap": 20}) == ["tokens", 300, 20]

    def used(config):
        doc = add(app, "text", process=False)
        run = app.post(f"/documents/{doc['id']}/versions/{doc['version']}/process", json={**CONFIG, **config}).json()
        return [run["config"][name] for name in ("size_unit", "chunk_size", "overlap")]

    assert used({}) == ["tokens", 300, 20]
    assert used({"size_unit": "tokens", "chunk_size": 200}) == ["tokens", 200, 20]
    assert used({"chunk_size": 200}) == ["chars", 200, 150]


class WordEncoding:
    """One token per word, with the space before it."""

    def encode(self, text, disallowed_special=()):
        self.starts = [0] + [i for i, c in enumerate(text) if c == " "] if text else []
        return self.starts

    def decode_with_offsets(self, tokens):
        return "", list(tokens)


@pytest.mark.parametrize("name", ["fixed", "heading", "code"])
def test_chunks_respect_the_token_limit(app, monkeypatch, name):
    monkeypatch.setattr(sizes, "_encoding", WordEncoding)
    filename, line = {"fixed": ("a.txt", "một hai ba bốn "), "heading": ("a.md", "một hai ba bốn "),
                      "code": ("a.py", "x = 1 + 2 + 3\n")}[name]
    doc = add(app, (line * 200).strip(), filename, process=False)
    config = {**CONFIG, "chunker": name, "size_unit": "tokens", "chunk_size": 100, "overlap": 10}
    run = app.post(f"/documents/{doc['id']}/versions/{doc['version']}/process", json=config).json()
    chunks = app.get(f"/runs/{run['pipeline_run_id']}/chunks").json()
    counts = [chunk["token_count"] for chunk in chunks]
    assert run["config"]["tokenizer"] == sizes.ENCODING
    assert len(chunks) > 5 and max(counts) <= 101 and min(counts[:-1]) > 60


class UnevenEncoding(WordEncoding):
    """A run of ``=`` is one token per 80 characters, everything else one per character."""

    def encode(self, text, disallowed_special=()):
        self.starts = [i for i, c in enumerate(text) if c != "=" or i % 80 == 0]
        return self.starts


def test_uneven_tokens_do_not_explode_into_chunks(monkeypatch):
    encoding = UnevenEncoding()
    monkeypatch.setattr(sizes, "_encoding", lambda: encoding)
    text = "=" * 4000 + "\n" + "检索系统将文档切分" * 160
    pieces = list(split_range(text, 0, len(text), 512, 64, Ruler(text, "tokens")))
    assert len(pieces) < 10
    assert all(start <= previous_end for (start, _), (_, previous_end) in zip(pieces[1:], pieces, strict=False))
    assert (pieces[0][0], pieces[-1][1]) == (0, len(text))


def test_damaged_previous_run_is_ignored(app):
    family = {"document_id": "7b1c3a52-7f0e-4a53-9d53-6d6f5d1c9b11"}
    first = add(app, "one", **family)
    app.pipeline.store.write(f"runs/{first['run']['pipeline_run_id']}/vectors.json", b"[[1.0,")
    assert add(app, "two", **family)["run"]["reused_vectors"] == 0


def test_without_tiktoken_a_token_is_four_characters(monkeypatch):
    monkeypatch.setattr(sizes, "_encoding", lambda: None)
    ruler = Ruler("x" * 1000, "tokens")
    assert (ruler.length(0, 41), ruler.forward(0, 100), ruler.back(900, 100), sizes.count_tokens("x" * 9)) == (11, 400, 500, 3)
    assert FixedChunker(100, 10, "tokens").unit == "tokens"
