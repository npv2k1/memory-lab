"""Drive sharing (docs/drive.md, "Quyền"): a hidden file leaks through no endpoint, read only means 403.

Three API keys of one tenant: ``owner`` uploads, ``other`` is a second editor, ``viewer`` only reads.
The secret file holds words nothing else does. ``QUERY`` is one a test may search for (responses echo
it); ``CONTENT`` and ``NAME`` are never sent in a request, so seeing them in any response is a leak.
"""

import io
import json
import re
import zipfile
from types import SimpleNamespace

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from apps.api.main import create_app
from memory_lab.core.config import Settings
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.documents.web.sources import WebPage, WebSource, WebSourceStore
from memory_lab.observability import action_log
from memory_lab.storage.filesystem.folders import FolderStore
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.qdrant.index import QdrantIndex

QUERY = "quokkavault"
CONTENT = "axolotlcipher"
NAME = "pangolin"
FOLDER = "narwhalroom"
SECRETS = (CONTENT, NAME, FOLDER)

SECRET_TEXT = (
    f"# {CONTENT} Plan\n\n{QUERY} {CONTENT} Qdrant PostgreSQL Kubernetes. "
    f"{CONTENT.title()} Corporation uses Qdrant for {QUERY}. {CONTENT.title()} Corporation deploys Redis.\n"
).encode()
PUBLIC_TEXT = b"# Public handbook\n\nThe team uses Docker and Python. Docker runs the Python service.\n"
CONFIG = {"parser": "text", "chunker": "fixed", "enrich": True}
ADMIN = {"X-Admin-Secret": "s3cret"}
NOBODY = {"everyone": "none", "people": {}}
READ_ONLY = {"everyone": "view", "people": {}}


class Embeddings:
    def embed(self, texts):
        return [[1.0, float(len(t) % 7), 0.5] for t in texts]


@pytest.fixture
def app(tmp_path):
    pipeline = DocumentPipeline(
        FileStore(tmp_path), Embeddings(), QdrantIndex(QdrantClient(":memory:"), "docs"), "fake"
    )
    settings = Settings(
        _env_file=None, data_dir=tmp_path, auth_mode="enterprise", admin_bootstrap_key="s3cret",
        jwt_secret="test-jwt-secret-of-thirty-two-bytes!", rate_limit_rpm=0, embedded_worker="off",
    )
    client = TestClient(create_app(settings, pipeline))
    client.pipeline = pipeline
    for name, role in (("owner", "editor"), ("other", "editor"), ("viewer", "viewer")):
        key = client.post("/admin/api-keys", json={"name": name, "role": role}, headers=ADMIN).json()
        setattr(client, name, {"X-API-Key": key["api_key"]})
        setattr(client, f"{name}_id", f"key:{key['id']}:{name}")
    action_log.clear()
    return client


def ok(response, status=200):
    assert response.status_code == status, f"{response.status_code} {response.text}"
    return response.json()


def upload(app, who, name, content, **params):
    response = app.post("/documents", files={"file": (name, content)}, params=params, headers=who)
    return ok(response, 201)


def process(app, who, doc):
    url = f"/documents/{doc['id']}/versions/{doc['version']}/process"
    return ok(app.post(url, json=CONFIG, headers=who))


def new_folder(app, who, name, parent_id=None, bank_id="default"):
    body = {"name": name, "parent_id": parent_id, "bank_id": bank_id}
    return ok(app.post("/drive/folders", json=body, headers=who), 201)


def share(app, who, kind, item_id, access):
    return ok(app.put(f"/drive/{kind}/{item_id}/access", json={"access": access}, headers=who))


def searched(app, who, query=QUERY, mode="sparse", **params):
    return ok(app.get("/search", params={"q": query, "mode": mode, **params}, headers=who))


def mcp(app, who, tool, **arguments):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    return ok(app.post("/mcp", json=body, headers=who))["result"]


def zipped(**entries):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name.replace("__", "."), content)
    return out.getvalue()


@pytest.fixture
def world(app):
    """A public file, and a secret one with two versions in a secret folder, shared with nobody."""
    public = upload(app, app.owner, "handbook.md", PUBLIC_TEXT)
    process(app, app.owner, public)
    folder = new_folder(app, app.owner, FOLDER)
    first = upload(app, app.owner, f"{NAME}-plan.md", SECRET_TEXT, folder_id=folder["id"], tags=[CONTENT])
    process(app, app.owner, first)
    versions = f"/drive/files/{first['id']}/versions"
    newer = SECRET_TEXT + f"Second edition: {QUERY} {CONTENT}.\n".encode()
    ok(app.post(versions, files={"file": ("x.md", newer)}, headers=app.owner), 201)
    secret = ok(app.get(f"/drive/files/{first['id']}", headers=app.owner))
    run = process(app, app.owner, secret)
    share(app, app.owner, "folders", folder["id"], NOBODY)
    chunk = next(h["chunk"] for h in searched(app, app.owner) if h["chunk"]["document_id"] == first["id"])
    return SimpleNamespace(
        public=public, folder=folder, secret=secret, run_id=run["pipeline_run_id"], first_version=first["version"],
        chunk_id=chunk["id"],
    )


def leaks(text, world, sent=""):
    """Secret words and ids present in ``text`` that the request did not itself carry."""
    ids = (world.secret["id"], world.secret["version"], world.first_version, world.run_id, world.chunk_id,
           world.folder["id"])
    lowered = text.lower()
    return [word for word in (*SECRETS, *ids) if word.lower() in lowered and word.lower() not in sent.lower()]


# --- Every route that names an item -----------------------------------------------------

ITEM_PARAMETERS = ("identity", "folder_id", "run_id", "bank_id")
NOT_DRIVE = {"/memory/banks/{bank_id}", "/memory/banks/{bank_id}/stats"}  # agent memory, not files


def request_for(method, path):
    """Arguments that get a request past validation, so only access decides the answer."""
    if path.endswith("/access") and method == "PUT":
        return {"json": {"access": None}}
    if path.endswith("/versions") and method == "POST":
        return {"files": {"file": ("x.md", b"new content")}}
    if path.endswith("/diff"):
        return {"params": {"from": "a", "to": "b"}}
    bodies = {
        ("PATCH", "/drive/files/{identity}"): {"json": {"tags": ["x"]}},
        ("PATCH", "/drive/folders/{folder_id}"): {"json": {"name": "renamed"}},
        ("PATCH", "/drive/spaces/{bank_id}"): {"json": {"index_enabled": False}},
        ("PUT", "/drive/spaces/{bank_id}/faces"): {"json": {"enabled": False}},
        ("POST", "/runs/{run_id}/invalidate"): {"json": {"stages": ["index"]}},
        ("POST", "/drive/files/{identity}/expense"): {"json": {
            "version": "v", "amount": 1, "date": "2026-03-15", "account_id": "1", "category_id": "2",
        }},
        ("POST", "/drive/files/{identity}/expense/resolve"): {"json": {
            "version": "v", "attempt": 1, "action": "resend",
        }},
    }
    return bodies.get((method, path), {})


def item_routes(app):
    for route in app.app.routes:
        if isinstance(route, APIRoute) and route.path not in NOT_DRIVE:
            names = [name for name in ITEM_PARAMETERS if f"{{{name}}}" in route.path]
            if names:
                for method in sorted(route.methods):
                    yield method, route.path


def fill(path, ids):
    return re.sub(r"\{(\w+)(?::\w+)?\}", lambda match: ids[match.group(1)], path)


def call(app, who, method, path, ids):
    arguments = request_for(method, path)
    if path == "/drive/spaces/{bank_id}/faces/remove":  # names its file in the body, so that no log keeps it
        arguments = {"json": {"group_id": "g", "file_id": ids["identity"]}}
    response = app.request(method, fill(path, ids), headers=who, **arguments)
    return response.status_code, response.text


def test_every_item_route_answers_hidden_like_unknown(app, world):
    bank = "secretbank"
    upload(app, app.owner, "in-bank.md", b"bank content", bank_id=bank)
    share(app, ADMIN, "spaces", bank, NOBODY)
    ok(app.put(f"/drive/files/{upload_id(app, bank)}/access", json={"access": NOBODY}, headers=app.owner))
    hidden = {
        "identity": world.secret["id"], "version": world.secret["version"], "folder_id": world.folder["id"],
        "run_id": world.run_id, "artifact": "chunks", "bank_id": bank, "operation": "cutout", "number": "0",
    }
    unknown = {**hidden, "identity": "0" * 64, "version": "1" * 64, "folder_id": "2" * 32, "run_id": "3" * 64,
               "bank_id": "neverused"}
    routes = list(item_routes(app))
    paths = {path for _method, path in routes}
    for expected in ("preview", "diff", "extract", "transcribe", "access", "activity", "citations", "source",
                     "detail", "process", "restore", "events", "invalidate", "versions"):
        assert any(expected in path for path in paths), expected
    for viewer_of in (app.other, app.viewer):
        for method, path in routes:
            if viewer_of is app.viewer and (method != "GET" or path.endswith("/expense/draft")):
                continue  # a viewer gets 403 from the role alone, the same for every id
            got = call(app, viewer_of, method, path, hidden)
            assert got[0] == 404, (method, path, got)
            assert got == call(app, viewer_of, method, path, unknown), (method, path)
            assert not leaks(got[1], world), (method, path, got)
    # Nothing above changed anything.
    after = ok(app.get(f"/drive/files/{world.secret['id']}", headers=app.owner))
    assert (after["version_count"], after["tags"], after["search"]["state"]) == (2, [CONTENT], "searchable")
    assert ok(app.get("/drive/folders", headers=app.owner))[0]["name"] == FOLDER


def upload_id(app, bank):
    return ok(app.get("/drive", params={"bank_id": bank}, headers=app.owner))["files"][0]["id"]


def every_read(app, world):
    """(method, url, request arguments) of each way to read something without naming the secret file."""
    plain = [
        route.path for route in app.app.routes
        if isinstance(route, APIRoute) and "GET" in route.methods and "{" not in route.path
    ]
    with_query = {
        "/search": [{"q": QUERY, "mode": mode} for mode in ("dense", "sparse", "hybrid", "graph")]
        + [{"q": QUERY, "mode": "sparse", "versions": "all"}, {"q": QUERY, "document_id": world.secret["id"]},
           {"q": QUERY, "mode": "graph", "pipeline_run_id": world.run_id}],
        "/knowledge/search": [{"q": QUERY}, {"q": "Qdrant"}, {"q": "Corporation"},
                              {"q": QUERY, "document_id": world.secret["id"]}],
        "/memory/search": [{"q": QUERY}],
        "/knowledge/table": [{"view": v} for v in ("entities", "relations", "chunks", "timeline")],
        "/knowledge/graph": [{}, {"entity": "Qdrant"}, {"entity": QUERY}],
        "/knowledge/atlas": [{}, {"source": "documents"}],
        "/topics": [{}, {"source": "documents"}],
        "/documents": [{}, {"status": "trashed"}],
        "/drive": [{}, {"recursive": True}, {"q": "plan", "recursive": True}],
        "/experiments/compare": [],
    }
    for path in plain:
        for params in with_query.get(path, [{}]):
            yield "GET", path, {"params": params}
    public = f"/documents/{world.public['id']}/versions/{world.public['version']}"
    for path in ("/entities/Qdrant/neighbors", "/entities/Corporation/neighbors", f"{public}/detail",
                 f"/drive/files/{world.public['id']}/preview", f"/drive/files/{world.public['id']}",
                 f"/drive/files/{world.public['id']}/activity", f"/drive/files/{world.public['id']}/citations",
                 "/drive/spaces/default/access"):
        yield "GET", path, {}
    for tool, arguments in (
        ("document_search", {"query": QUERY, "mode": "sparse"}),
        ("document_search", {"query": QUERY, "mode": "hybrid"}),
        ("document_search", {"query": QUERY, "mode": "graph"}),
        ("document_search", {"query": QUERY, "versions": "all", "document_id": world.secret["id"]}),
        ("document_list", {}),
        ("memory_search", {"query": QUERY}),
    ):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        yield "POST", "/mcp", {"json": body}


def responses(app, world, who):
    for method, url, arguments in every_read(app, world):
        response = app.request(method, url, headers=who, **arguments)
        yield url, json.dumps(arguments), response


def trash_and_queue(app, world):
    """A trashed secret file and queued jobs about the secret one, for the lists that show those."""
    trashed = upload(app, app.owner, f"{NAME}-old.md", f"{CONTENT} old".encode(), folder_id=world.folder["id"])
    ok(app.delete(f"/documents/{trashed['id']}", headers=app.owner))
    job = {"document_id": world.secret["id"], "version": world.secret["version"]}
    return ok(app.post("/jobs/process", json=job, headers=app.owner), 202)


def test_no_read_leaks_the_hidden_file(app, world):
    job = trash_and_queue(app, world)
    for who in (app.other, app.viewer):
        for url, sent, response in responses(app, world, who):
            assert response.status_code < 500, (url, sent, response.text)
            assert not leaks(response.text, world, url + sent), (url, sent, response.text[:2000])
    assert ok(app.get("/jobs", headers=app.other)) == []
    missing = app.get("/jobs/0123456789abcdef", headers=app.other)
    hidden = app.get(f"/jobs/{job['id']}", headers=app.other)
    assert (hidden.status_code, hidden.json()) == (missing.status_code, missing.json()) == (
        404, {"detail": "Job not found"})


def test_the_owner_sees_what_the_sweep_looks_for(app, world):
    """The control of the sweep above: the same reads do carry the secret words for who may see them."""
    trash_and_queue(app, world)
    seen: dict[str, str] = {}
    for url, sent, response in responses(app, world, app.owner):
        seen[url] = seen.get(url, "") + response.text.lower()
    for url in ("/search", "/knowledge/search", "/knowledge/table", "/knowledge/graph", "/knowledge/atlas",
                "/topics", "/documents", "/drive", "/mcp", "/logs/actions", "/knowledge/overview"):
        assert any(word in seen[url] for word in (CONTENT, NAME)), url
    for url in ("/jobs", "/runs"):  # these name files by id only
        assert world.secret["id"] in seen[url], url


def test_queueing_work_on_a_hidden_file_looks_unknown(app, world):
    hidden = {"document_id": world.secret["id"], "version": world.secret["version"]}
    unknown = {"document_id": "0" * 64, "version": "1" * 64}
    answers = [app.post("/jobs/process", json=body, headers=app.other) for body in (hidden, unknown)]
    assert [(a.status_code, a.json()) for a in answers] == [(404, {"detail": "Artifact not found"})] * 2


def test_another_tenant_has_the_same_rules(app):
    ok(app.post("/admin/tenants", json={"id": "acme", "name": "Acme"}, headers=ADMIN), 201)
    keys = []
    for name in ("first", "second"):
        body = {"name": name, "role": "editor", "tenant_id": "acme"}
        keys.append({"X-API-Key": ok(app.post("/admin/api-keys", json=body, headers=ADMIN), 201)["api_key"]})
    first, second = keys
    doc = upload(app, first, f"{NAME}.md", f"{QUERY} {CONTENT}".encode())
    process(app, first, doc)
    share(app, first, "files", doc["id"], NOBODY)
    assert searched(app, first)
    assert searched(app, second) == []
    assert ok(app.get("/documents", headers=second)) == []
    assert app.get(f"/drive/files/{doc['id']}", headers=second).status_code == 404
    graph = app.get("/knowledge/search", params={"q": QUERY}, headers=second)
    assert CONTENT not in graph.text.lower()


def test_search_is_not_cut_short_by_hidden_hits(app):
    shown = []
    for number in range(3):
        doc = upload(app, app.owner, f"shown{number}.md", f"Qdrant appears once in note {number}".encode())
        process(app, app.owner, doc)
        shown.append(doc["id"])
    for number in range(60):
        doc = upload(app, app.owner, f"hidden{number}.md", f"Qdrant Qdrant Qdrant Qdrant {number}".encode())
        process(app, app.owner, doc)
        share(app, app.owner, "files", doc["id"], NOBODY)
    for mode in ("sparse", "dense", "hybrid", "graph"):
        hits = searched(app, app.other, "Qdrant", mode, limit=3)
        assert sorted(h["chunk"]["document_id"] for h in hits) == sorted(shown), mode
    found = mcp(app, app.other, "document_search", query="Qdrant", limit=3, mode="sparse")
    assert len(found["structuredContent"]["results"]) == 3


def test_hidden_document_tools_look_unknown(app, world):
    for tool, hidden, unknown in (
        ("document_get", {"document_id": world.secret["id"]}, {"document_id": "0" * 64}),
        ("document_get", {"document_id": world.secret["id"], "version": world.secret["version"]},
         {"document_id": "0" * 64, "version": "1" * 64}),
        ("document_chunk", {"chunk_id": world.chunk_id}, {"chunk_id": "no-such-chunk"}),
    ):
        answers = []
        for arguments in (hidden, unknown):
            result = mcp(app, app.other, tool, **arguments)
            assert result["isError"]
            answers.append(result["content"][0]["text"].replace(next(iter(arguments.values())), "X"))
        assert answers[0] == answers[1], tool
    assert not mcp(app, app.owner, "document_chunk", chunk_id=world.chunk_id)["isError"]


def test_hidden_folder_and_space_look_unknown(app, world):
    bank = "secretbank"
    upload(app, app.owner, f"{NAME}.md", f"{CONTENT} bank".encode(), bank_id=bank)
    ok(app.post("/memory/banks", json={"id": "nothing", "name": "n"}, headers=app.owner), 201)
    share(app, ADMIN, "spaces", bank, NOBODY)
    share(app, app.owner, "files", upload_id(app, bank), NOBODY)
    assert bank not in [s["bank_id"] for s in ok(app.get("/drive/spaces", headers=app.other))]
    listing = ok(app.get("/drive", params={"bank_id": bank}, headers=app.other))
    unknown = ok(app.get("/drive", params={"bank_id": "neverused"}, headers=app.other))
    assert json.dumps(listing).replace(bank, "X") == json.dumps(unknown).replace("neverused", "X")
    for params in ({"folder_id": world.folder["id"]}, {"folder_id": world.folder["id"], "recursive": True}):
        response = app.get("/drive", params=params, headers=app.other)
        assert response.status_code == 404 and not leaks(response.text, world, world.folder["id"])
    # A hidden folder does not take its name: a clash would tell that it exists.
    new_folder(app, app.other, FOLDER)
    into = app.post("/documents", files={"file": ("a.md", b"a")}, params={"bank_id": bank}, headers=app.other)
    assert into.status_code == 404


def test_something_shared_inside_a_hidden_folder_shows_without_the_folder(app, world):
    share(app, app.owner, "files", world.secret["id"], {"everyone": "view", "people": {}})
    listing = ok(app.get("/drive", headers=app.other))
    shown = next(f for f in listing["files"] if f["id"] == world.secret["id"])
    assert (shown["folder_id"], shown["path"], shown["my_access"]) == (None, [], "view")
    assert FOLDER not in json.dumps(listing) and listing["folders"] == []
    sharing = ok(app.get(f"/drive/files/{world.secret['id']}/access", headers=app.other))
    assert (sharing["inherited_from"], sharing["can_edit"]) == (None, False)
    assert FOLDER not in app.get(f"/drive/files/{world.secret['id']}/activity", headers=app.other).text


# --- Read only ---------------------------------------------------------------------------


def test_read_only_reads_everything_and_changes_nothing(app, world):
    share(app, app.owner, "folders", world.folder["id"], READ_ONLY)
    ids = {"identity": world.secret["id"], "version": world.secret["version"], "folder_id": world.folder["id"],
           "run_id": world.run_id, "artifact": "chunks", "bank_id": "default", "operation": "cutout",
           "number": "0"}
    share(app, ADMIN, "spaces", "default", READ_ONLY)
    changed = 0
    for method, path in item_routes(app):
        status, body = call(app, app.other, method, path, ids)
        if method == "GET":
            expected = (404,) if path.endswith("/diff") else (200,)  # the versions "a" and "b" do not exist
            if path.endswith("/expense/draft"):  # reads the expense book, which takes edit access
                expected = (403,)
            if path.endswith(("/derived/{operation}", "/speech/{number}")):
                expected = (409,)  # past the access check: swift-ml is off here
            assert status in expected, (method, path, body)
        else:
            assert status == 403 and "quyền" in body, (method, path, status, body)
            changed += 1
    assert changed >= 15
    detail = ok(app.get(f"/drive/files/{world.secret['id']}", headers=app.other))
    assert (detail["my_access"], detail["version_count"], detail["tags"]) == ("view", 2, [CONTENT])
    job = {"document_id": world.secret["id"], "version": world.secret["version"]}
    assert app.post("/jobs/process", json=job, headers=app.other).status_code == 403


def test_read_only_places_take_nothing_in_and_let_nothing_out(app, world):
    locked = new_folder(app, app.owner, "locked")
    inside = upload(app, app.owner, "inside.md", b"inside", folder_id=locked["id"])
    share(app, app.owner, "folders", locked["id"], READ_ONLY)
    share(app, app.owner, "files", inside["id"], {"everyone": "edit", "people": {}})
    mine = upload(app, app.other, "mine.md", b"mine")

    into = app.post("/documents", files={"file": ("n.md", b"n")}, params={"folder_id": locked["id"]},
                    headers=app.other)
    assert into.status_code == 403
    body = {"name": "sub", "parent_id": locked["id"], "bank_id": "default"}
    assert app.post("/drive/folders", json=body, headers=app.other).status_code == 403
    moved_in = app.patch(f"/drive/files/{mine['id']}", json={"folder_id": locked["id"]}, headers=app.other)
    assert moved_in.status_code == 403
    moved_out = app.patch(f"/drive/files/{inside['id']}", json={"folder_id": None}, headers=app.other)
    assert moved_out.status_code == 403
    ok(app.patch(f"/drive/files/{inside['id']}", json={"tags": ["t"]}, headers=app.other))  # the file itself is
    other_folder = new_folder(app, app.other, "theirs")
    moving = app.patch(f"/drive/folders/{other_folder['id']}", json={"parent_id": locked["id"]}, headers=app.other)
    assert moving.status_code == 403
    share(app, ADMIN, "spaces", "default", READ_ONLY)  # no web folder of their own can be made either
    result = mcp(app, app.other, "document_ingest_url", url="http://93.184.215.14/page")
    assert result["isError"] and "quyền" in result["content"][0]["text"]


def test_delete_folder_and_empty_trash_touch_only_what_the_caller_may_edit(app):
    folder = new_folder(app, app.owner, "team")
    theirs = upload(app, app.other, "theirs.md", b"theirs", folder_id=folder["id"])
    secret = upload(app, app.owner, f"{NAME}.md", CONTENT.encode(), folder_id=folder["id"])
    share(app, app.owner, "files", secret["id"], NOBODY)
    refused = app.delete(f"/drive/folders/{folder['id']}", headers=app.other)
    assert refused.status_code == 403 and NAME not in refused.text
    assert sorted(f["id"] for f in ok(app.get("/drive", params={"folder_id": folder["id"]}, headers=app.owner))["files"]
                  ) == sorted([theirs["id"], secret["id"]])
    ok(app.delete(f"/documents/{theirs['id']}", headers=app.other))
    ok(app.delete(f"/documents/{secret['id']}", headers=app.owner))
    assert ok(app.post("/drive/trash/empty", headers=app.other)) == {"purged": 1}
    assert [d["id"] for d in ok(app.get("/documents", params={"status": "trashed"}, headers=app.owner))] == [
        secret["id"]]


def test_what_a_deleted_folder_hid_stays_hidden(app, world):
    child = new_folder(app, app.owner, "child", parent_id=world.folder["id"])
    nested = upload(app, app.owner, f"{NAME}-nested.md", f"{CONTENT} nested".encode(), folder_id=child["id"])
    ok(app.delete(f"/drive/folders/{child['id']}", headers=app.owner))  # inherits from the folder above
    ok(app.delete(f"/drive/folders/{world.folder['id']}", headers=app.owner))
    for identity in (world.secret["id"], nested["id"]):
        assert app.post(f"/documents/{identity}/restore", headers=app.other).status_code == 404
    assert ok(app.get("/documents", params={"status": "trashed"}, headers=app.other)) == []
    ok(app.post(f"/documents/{world.secret['id']}/restore", headers=app.owner))
    assert app.get(f"/drive/files/{world.secret['id']}", headers=app.other).status_code == 404
    assert not [h for h in searched(app, app.other, versions="all") if h["chunk"]["document_id"] == world.secret["id"]]
    assert ok(app.get(f"/drive/files/{world.secret['id']}", headers=app.owner))["folder_id"] is None


# --- Uploading what is already there ------------------------------------------------------


def test_the_same_content_as_a_hidden_file_makes_a_new_file(app, world):
    again = upload(app, app.other, "copy.md", SECRET_TEXT)
    assert again["id"] != world.first_version and again["version"] == world.first_version
    assert (again["filename"], again["folder_id"], again["tags"]) == ("copy.md", None, [])
    assert again["created_by"] == app.other_id
    assert upload(app, app.other, "copy.md", SECRET_TEXT)["id"] == again["id"]  # still one file for them
    assert len(ok(app.get(f"/drive/files/{world.secret['id']}", headers=app.owner))["versions"]) == 2


def test_a_hidden_trashed_file_is_not_restored_by_an_upload(app, world):
    ok(app.delete(f"/documents/{world.secret['id']}", headers=app.owner))
    again = upload(app, app.other, "copy.md", SECRET_TEXT)
    assert again["id"] != world.first_version and again["status"] == "active"
    assert world.secret["id"] in [
        d["id"] for d in ok(app.get("/documents", params={"status": "trashed"}, headers=app.owner))]


def test_a_read_only_trashed_file_is_not_restored_by_an_upload(app):
    doc = upload(app, app.owner, "a.md", b"shared text")
    share(app, app.owner, "files", doc["id"], READ_ONLY)
    assert upload(app, app.other, "a.md", b"shared text")["id"] == doc["id"]  # visible: still one file
    ok(app.delete(f"/documents/{doc['id']}", headers=app.owner))
    again = upload(app, app.other, "a.md", b"shared text")
    assert again["id"] != doc["id"]
    assert ok(app.get("/documents", params={"status": "trashed"}, headers=app.owner))[0]["id"] == doc["id"]


def test_extracting_the_same_content_as_a_hidden_file_reveals_nothing(app, world):
    archive = upload(app, app.other, "bundle.zip", zipped(copy__md=SECRET_TEXT))
    result = ok(app.post(f"/drive/files/{archive['id']}/extract", headers=app.other), 201)
    assert result["files"] == 1 and result["skipped"] == []
    assert result["file_ids"] != [world.secret["id"]]
    assert not leaks(json.dumps(result), world, world.first_version)
    ok(app.delete(f"/documents/{world.secret['id']}", headers=app.owner))
    archive = upload(app, app.other, "bundle2.zip", zipped(second__md=SECRET_TEXT + b"x", again__md=SECRET_TEXT))
    ok(app.post(f"/drive/files/{archive['id']}/extract", headers=app.other), 201)
    assert world.secret["id"] in [
        d["id"] for d in ok(app.get("/documents", params={"status": "trashed"}, headers=app.owner))]


def test_extract_does_not_move_content_out_of_a_hidden_folder(app, world):
    """The owner of an archive in a folder that now keeps them out would otherwise unpack it next to it."""
    folder = new_folder(app, app.owner, "drop")
    archive = upload(app, app.other, "bundle.zip", zipped(a__md=b"restricted words"), folder_id=folder["id"])
    share(app, app.owner, "folders", folder["id"], NOBODY)
    assert app.get(f"/drive/files/{archive['id']}", headers=app.other).status_code == 200  # theirs
    assert app.post(f"/drive/files/{archive['id']}/extract", headers=app.other).status_code == 403


def test_a_document_id_of_a_hidden_file_cannot_be_written_to(app):
    identity = "11111111-2222-3333-4444-555555555555"
    upload(app, app.owner, "a.md", b"a", document_id=identity)
    share(app, app.owner, "files", identity, NOBODY)
    for params in ({"document_id": identity}, {"document_id": identity, "bank_id": "elsewhere"}):
        response = app.post("/documents", files={"file": ("a.md", b"b")}, params=params, headers=app.other)
        assert response.status_code == 404
    share(app, app.owner, "files", identity, READ_ONLY)
    response = app.post(
        "/documents", files={"file": ("a.md", b"b")}, params={"document_id": identity}, headers=app.other)
    assert response.status_code == 403


# --- Indexing turned off -----------------------------------------------------------------


def test_indexing_turned_off_hides_from_search_and_knowledge_for_everybody(app, world):
    ok(app.patch(f"/drive/folders/{world.folder['id']}", json={"index_enabled": False}, headers=app.owner))
    for who in (app.owner, ADMIN):
        for url, sent, response in responses(app, world, who):
            if url in ("/search", "/knowledge/search", "/knowledge/table", "/knowledge/graph", "/knowledge/atlas",
                       "/topics", "/mcp", "/entities/Qdrant/neighbors", "/knowledge/overview"):
                assert CONTENT not in response.text.lower(), (url, sent)
        detail = ok(app.get(f"/drive/files/{world.secret['id']}", headers=who))
        assert detail["search"]["state"] == "excluded"
        assert world.secret["id"] in [d["id"] for d in ok(app.get("/documents", headers=who))]
    assert app.pipeline.search(QUERY, 5, mode="sparse") == []  # no caller: workers and the CLI too
    ok(app.patch(f"/drive/folders/{world.folder['id']}", json={"index_enabled": True}, headers=app.owner))
    assert searched(app, app.owner)


def test_nothing_is_processed_automatically_where_indexing_is_off(app):
    folder = new_folder(app, app.owner, "cold")
    ok(app.patch(f"/drive/folders/{folder['id']}", json={"index_enabled": False}, headers=app.owner))
    doc = upload(app, app.owner, "a.md", b"cold text", folder_id=folder["id"])
    assert ok(app.get(f"/drive/files/{doc['id']}", headers=app.owner))["auto_index"] is False
    process(app, app.owner, doc)  # asked for by hand it still runs
    ok(app.patch("/drive/spaces/quiet", json={"index_enabled": False}, headers=app.owner), 404)
    upload(app, app.owner, "b.md", b"first", bank_id="quiet")
    ok(app.patch("/drive/spaces/quiet", json={"index_enabled": False}, headers=app.owner))
    quiet = upload(app, app.owner, "c.md", b"second", bank_id="quiet")
    assert ok(app.get(f"/drive/files/{quiet['id']}", headers=app.owner))["auto_index"] is False
    warm = upload(app, app.owner, "d.md", b"warm text")
    assert ok(app.get(f"/drive/files/{warm['id']}", headers=app.owner))["auto_index"] is True


# --- Sharing -----------------------------------------------------------------------------


def test_sharing_views(app):
    folder = new_folder(app, app.owner, "team")
    doc = upload(app, app.owner, "a.md", b"a", folder_id=folder["id"])
    plain = ok(app.get(f"/drive/files/{doc['id']}/access", headers=app.viewer))
    assert plain["access"] is None and plain["inherited_from"] is None
    assert plain["effective"] == {"everyone": "edit", "people": {}}
    assert (plain["owner"]["name"], plain["member_count"], plain["can_edit"]) == ("owner", 3, False)
    policy = {"everyone": "view", "people": {app.other_id: "edit"}}
    shared = share(app, app.owner, "folders", folder["id"], policy)
    assert shared["access"] == policy and shared["can_edit"] is True
    assert shared["target"] == {"type": "folders", "id": folder["id"], "name": "team", "file_count": 1}
    assert [(p["name"], p["role"], p["access"]) for p in shared["people"]] == [("other", "editor", "edit")]
    inherited = ok(app.get(f"/drive/files/{doc['id']}/access", headers=app.other))
    assert inherited["inherited_from"] == {"type": "folders", "id": folder["id"], "name": "team"}
    assert inherited["can_edit"] is True
    view = ok(app.get("/drive", headers=app.owner))["folders"][0]
    assert (view["shared"], view["shared_with"], view["my_access"]) == (True, 1, "edit")
    assert share(app, app.owner, "folders", folder["id"], None)["access"] is None
    refused = app.put("/drive/spaces/default/access", json={"access": policy}, headers=app.owner)
    assert refused.status_code == 422  # a space has no owner to fall back on
    space = share(app, ADMIN, "spaces", "default", policy)
    assert space["owner"] is None and space["target"]["type"] == "spaces"
    assert ok(app.get("/drive/spaces", headers=app.viewer))[0]["shared"] is True
    members = ok(app.get("/drive/members", headers=app.viewer))
    assert {m["name"] for m in members} == {"owner", "other", "viewer"}
    assert ok(app.get("/drive/members", headers=ADMIN))[0]["principal"]


def test_viewer_role_is_at_most_view(app):
    doc = upload(app, app.owner, "a.md", b"a")
    share(app, app.owner, "files", doc["id"], {"everyone": "none", "people": {app.viewer_id: "edit"}})
    assert ok(app.get(f"/drive/files/{doc['id']}", headers=app.viewer))["my_access"] == "view"
    assert app.patch(f"/drive/files/{doc['id']}", json={"tags": []}, headers=app.viewer).status_code == 403


def test_invalid_sharing_is_refused(app):
    doc = upload(app, app.owner, "a.md", b"a")
    url = f"/drive/files/{doc['id']}/access"
    for body in (
        {},
        {"access": {"everyone": "own", "people": {}}},
        {"access": {"people": {}}},
        {"access": {"everyone": "none", "poeple": {}}},
        {"access": {"everyone": "none", "people": {" ": "edit"}}},
        {"access": {"everyone": "none", "people": {app.other_id: "none"}}},
        {"access": {"everyone": "none", "people": {f"p{i}": "view" for i in range(201)}}},
    ):
        assert app.put(url, json=body, headers=app.owner).status_code == 422, body
    for who in (app.other,):  # not the owner: may not take their own edit away
        response = app.put(url, json={"access": READ_ONLY}, headers=who)
        assert response.status_code == 422, response.text
        assert app.put(url, json={"access": NOBODY}, headers=who).status_code == 422
    assert ok(app.get(url, headers=app.owner))["access"] is None
    share(app, app.other, "files", doc["id"], {"everyone": "none", "people": {app.other_id: "edit"}})
    share(app, app.owner, "files", doc["id"], NOBODY)  # the owner may


# --- Activity and citations ---------------------------------------------------------------


def test_activity(app):
    folder = new_folder(app, app.owner, "reports")
    doc = upload(app, app.owner, "a.md", b"Qdrant one")
    url = f"/drive/files/{doc['id']}"
    ok(app.post(f"{url}/versions", files={"file": ("a.md", b"Qdrant two")}, headers=app.other), 201)
    ok(app.patch(url, json={"filename": "b.md", "tags": ["x"], "folder_id": folder["id"]}, headers=app.owner))
    share(app, app.owner, "files", doc["id"], READ_ONLY)
    current = ok(app.get(url, headers=app.owner))
    process(app, app.owner, current)
    ok(app.delete(f"/documents/{doc['id']}", headers=app.owner))
    ok(app.post(f"/documents/{doc['id']}/restore", headers=app.owner))
    rows = ok(app.get(f"{url}/activity", headers=app.viewer))
    assert {row["action"] for row in rows} == {
        "uploaded", "versioned", "renamed", "tagged", "moved", "shared", "indexed", "trashed", "restored"}
    assert [row["at"] for row in rows] == sorted((row["at"] for row in rows), reverse=True)
    by = {row["action"]: row for row in rows}
    assert by["uploaded"]["actor"]["name"] == "owner" and by["versioned"]["actor"]["name"] == "other"
    assert by["renamed"]["detail"] == "a.md → b.md" and by["moved"]["detail"] == "reports"


def test_citations_are_the_callers_own(app):
    doc = upload(app, app.owner, "a.md", b"# Title\n\nQdrant stores vectors")
    process(app, app.owner, doc)
    searched(app, app.owner, "Qdrant")
    searched(app, app.owner, "Qdrant")
    ok(app.get("/knowledge/search", params={"q": "vectors"}, headers=app.owner))
    mcp(app, app.owner, "document_search", query="stores", mode="sparse")  # not the user endpoint
    url = f"/drive/files/{doc['id']}/citations"
    mine = ok(app.get(url, headers=app.owner))
    assert [c["query"] for c in mine] == ["vectors", "Qdrant"]
    assert set(mine[0]) == {"query", "chunk_id", "chunk_index", "heading", "at"}
    assert mine[0]["chunk_index"] == 0
    assert ok(app.get(url, headers=app.other)) == []


def test_a_broken_citation_store_never_breaks_search(app, tmp_path):
    doc = upload(app, app.owner, "a.md", b"Qdrant stores vectors")
    process(app, app.owner, doc)
    path = app.pipeline.store.path("drive/citations.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{damaged")
    assert searched(app, app.owner, "Qdrant")
    assert ok(app.get(f"/drive/files/{doc['id']}/citations", headers=app.owner))
    path.unlink()
    path.mkdir()
    assert searched(app, app.owner, "Qdrant")


# --- Records that name files --------------------------------------------------------------


def test_web_sources_show_only_visible_pages(app, world):
    store = app.pipeline.store
    secret_page = WebPage(document_id=world.secret["id"], version=world.secret["version"], title=CONTENT)
    public_page = WebPage(document_id=world.public["id"], version=world.public["version"], title="Handbook")
    both = WebSource(
        id="11111111-1111-1111-1111-111111111111", root_url="http://site.test/", error=f"failed {NAME}",
        pages={"http://site.test/": public_page, f"http://site.test/{NAME}": secret_page},
    )
    only = WebSource(
        id="22222222-2222-2222-2222-222222222222", root_url=f"http://site.test/{NAME}",
        pages={f"http://site.test/{NAME}": secret_page},
    )
    for source in (both, only):
        WebSourceStore(store).save(source)
    listed = app.get("/sources", headers=app.other)
    assert [s["id"] for s in ok(listed)] == [both.id] and not leaks(listed.text, world)
    detail = app.get(f"/sources/{both.id}", headers=app.other)
    assert ok(detail)["page_count"] == 1 and not leaks(detail.text, world)
    assert app.get(f"/sources/{only.id}", headers=app.other).status_code == 404
    for method, path, body in (("DELETE", "", {}), ("POST", "/refresh", {}), ("PATCH", "", {"json": {}})):
        assert app.request(method, f"/sources/{only.id}{path}", headers=app.other, **body).status_code == 404
        response = app.request(method, f"/sources/{both.id}{path}", headers=app.other, **body)
        assert response.status_code == 403 and not leaks(response.text, world), response.text
    assert ok(app.get(f"/sources/{only.id}", headers=app.owner))["page_count"] == 1


def test_experiment_reports_and_datasets_drop_hidden_ids(app, world):
    case = {"query": QUERY, "relevant_document_ids": [world.secret["id"]], "relevant_chunk_ids": [world.chunk_id]}
    dataset = ok(app.post("/experiments/datasets", json={"name": "d", "cases": [case]}, headers=app.owner), 201)
    run = {"name": "r", "dataset_id": dataset["id"], "search_mode": "sparse", "document_id": world.secret["id"]}
    report = ok(app.post("/experiments/run", json=run, headers=app.owner), 201)
    assert report["case_results"][0]["retrieved_ids"]
    for url in ("/experiments/reports", f"/experiments/reports/{report['id']}", "/experiments/datasets",
                f"/experiments/datasets/{dataset['id']}", f"/experiments/compare?ids={report['id']}"):
        response = app.get(url, headers=app.other)
        assert response.status_code == 200 and not leaks(response.text, world), (url, response.text)


def test_action_log_and_counts(app, world):
    ok(app.get(f"/drive/files/{world.secret['id']}", headers=app.owner))
    others = ok(app.get("/logs/actions", params={"limit": 2000}, headers=app.other))
    assert {entry["actor"] for entry in others} <= {app.other_id}
    assert world.secret["id"] in app.get("/logs/actions", params={"limit": 2000}, headers=ADMIN).text
    assert ok(app.get("/auth/me", headers=app.other))["usage"]["documents"] == 1
    assert ok(app.get("/auth/me", headers=app.owner))["usage"]["documents"] == 3
    usage = ok(app.get("/storage/usage", headers=app.other))
    assert usage["documents"] == 1 and sum(bank["documents"] for bank in usage["banks"]) == 1
    summary = ok(app.get("/drive/summary", headers=app.other))
    assert (summary["files"], summary["chunks"] > 0) == (1, True)


def test_without_a_request_everything_is_in_reach(app, world):
    """The binding belongs to one request: workers and the CLI read the whole store."""
    ok(app.get("/drive", headers=app.other))
    assert world.secret["id"] in {hit.chunk.document_id for hit in app.pipeline.search(QUERY, 5, mode="sparse")}
    assert FolderStore(app.pipeline.store).folders()
