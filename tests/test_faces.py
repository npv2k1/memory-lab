"""Grouping the photos of a space by the person they seem to show (UC15).

No picture of a person is used: a "face" is a coloured square, and the fake server finds squares by colour.
"""

import base64
import io
import json

import pytest
from PIL import Image, ImageChops, ImageDraw
from test_photos import ADMIN, NOBODY, CONFIG, FakePhotos, add, build, encoded, ok, share, work

from memory_lab.drive import faces

PEOPLE = {"red": (220, 30, 30), "blue": (30, 30, 220), "green": (30, 160, 30)}
SECRET = "c2VjcmV0LWZhY2UtdmVjdG9y"  # stands for a face vector in the answer


def snapshot(*people, shade=250, fmt="PNG"):
    """A picture with one square per person; ``shade`` tells pictures of the same people apart."""
    image = Image.new("RGB", (400, 200), (shade, shade, shade))
    draw = ImageDraw.Draw(image)
    for place, person in enumerate(people):
        draw.rectangle([20 + place * 130, 40, 119 + place * 130, 139], fill=PEOPLE[person])
    return encoded(image, fmt)


def _squares(data):
    image = Image.open(io.BytesIO(data)).convert("RGB")
    width, height = image.size
    for name, colour in PEOPLE.items():
        apart = ImageChops.difference(image, Image.new("RGB", image.size, colour)).split()
        near = [band.point(lambda value: 255 if value < 30 else 0) for band in apart]
        mask = ImageChops.darker(ImageChops.darker(near[0], near[1]), near[2])
        if box := mask.getbbox():
            left, top, right, bottom = box
            yield name, {"x": left / width, "y": top / height, "width": (right - left) / width,
                         "height": (bottom - top) / height}


class FakeFaces(FakePhotos):
    def __init__(self):
        super().__init__()
        self.requests: list[list[dict]] = []

    def __call__(self, request):
        if not request.url.path.endswith("/faces/cluster"):
            assert "face" not in request.url.path
            return super().__call__(request)
        self.calls.append("cluster")
        images = json.loads(request.content)["images"]
        self.requests.append(images)
        if "cluster" in self.on:
            self.on["cluster"]()
        if "cluster" in self.broken:
            return self.broken["cluster"]
        found, entities = [], {}
        for item in images:
            for person, box in _squares(base64.b64decode(item["data"])):
                entity = f"entity-{person}"
                entities.setdefault(entity, []).append(item["id"])
                found.append({"faceId": f"f{len(found)}", "assetId": item["id"], "entityId": entity,
                              "box": box, "embedding": SECRET, "age": 30})
        return httpx_ok({"durationMs": 1, "faces": found, "entities": [
            {"entityId": entity, "assetIds": ids, "faceCount": len(ids), "vector": SECRET}
            for entity, ids in entities.items()
        ]})


def httpx_ok(data):
    import httpx

    return httpx.Response(200, json={"success": True, "data": data})


@pytest.fixture
def app(tmp_path):
    return build(tmp_path, FakeFaces())


BASE = "/drive/spaces/default/faces"


def shown(app, who=None, bank="default"):
    return ok(app.get(f"/drive/spaces/{bank}/faces", headers=who or ADMIN_KEY(app)))


def ADMIN_KEY(app):
    if not hasattr(app, "boss"):
        key = app.post("/admin/api-keys", json={"name": "boss", "role": "admin"}, headers=ADMIN).json()
        app.boss = {"X-API-Key": key["api_key"]}
    return app.boss


def switch(app, enabled, who=None, bank="default", **body):
    body = {"enabled": enabled, "confirmed": True, **body}
    return app.put(f"/drive/spaces/{bank}/faces", json=body, headers=who or ADMIN_KEY(app))


def run(app, *, worked=True):
    job = ok(app.post(f"{BASE}/run", headers=ADMIN_KEY(app)), 202)
    if worked:
        work(app)
    return job


def album(app):
    """Two photos of red, two of blue, one of green alone."""
    ok(switch(app, True))
    docs = {
        "r1.png": add(app, "r1.png", snapshot("red")),
        "r2.png": add(app, "r2.png", snapshot("red", shade=240)),
        "b1.png": add(app, "b1.png", snapshot("blue")),
        "rb.png": add(app, "rb.png", snapshot("red", "blue")),
        "g1.png": add(app, "g1.png", snapshot("green")),
    }
    work(app)
    return docs


def members(result):
    return sorted(sorted(item["filename"] for item in group["files"]) for group in result["groups"])


RED = ["r1.png", "r2.png", "rb.png"]
BLUE = ["b1.png", "rb.png"]


def record(app):
    path = app.pipeline.store.path("drive/faces/default.json")
    return json.loads(path.read_text()) if path.exists() else None


def stored_files(app):
    return {face["document_id"] for group in (record(app) or {}).get("groups", []) for face in group["faces"]}


def job_status(app, job):
    return ok(app.get(f"/jobs/{job['id']}", headers=ADMIN_KEY(app)))["status"]


def face_calls(app):
    return [name for name in app.fake.calls if name in ("cluster", "faces")]


# --- Off ---


def test_off_by_default_and_nothing_calls_a_face_endpoint(tmp_path):
    app = build(tmp_path, FakeFaces())
    doc = add(app, "r1.png", snapshot("red"))
    add(app, "r2.png", snapshot("red", shade=240))
    work(app)
    url = f"/documents/{doc['id']}/versions/{doc['version']}/process"
    ok(app.post(url, json=CONFIG, headers=app.owner))
    ok(app.post(f"/drive/files/{doc['id']}/photo", headers=app.owner), 202)
    work(app)
    ok(app.get(f"/drive/files/{doc['id']}/similar", headers=app.owner))
    for name, arguments in (("document_get", {"document_id": doc["id"]}), ("image_similar", {"document_id": doc["id"]}),
                            ("document_search", {"query": "pattern"})):
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        ok(app.post("/mcp", json=call, headers=app.owner))
    again = build(tmp_path, app.fake)  # a restart
    work(again)
    state = shown(app)
    assert state["enabled"] is False and "groups" not in state
    assert app.post(f"{BASE}/run", headers=ADMIN_KEY(app)).status_code == 409
    assert face_calls(app) == []
    assert not app.pipeline.store.path("drive/faces").exists()


def test_a_job_left_from_before_it_was_turned_off_sends_nothing(app):
    album(app)
    job = run(app, worked=False)
    ok(switch(app, False))
    work(app)
    assert face_calls(app) == [] and record(app) is None
    assert job_status(app, job) == "cancelled"


def test_only_an_administrator_turns_it_on_after_confirming_and_nothing_starts(app):
    add(app, "r1.png", snapshot("red"))
    work(app)
    assert switch(app, True, who=app.owner).status_code == 403
    assert switch(app, True, confirmed=False).status_code == 422
    assert shown(app)["enabled"] is False
    assert ok(switch(app, True))["enabled"] is True
    assert work(app) == [] and face_calls(app) == []
    for request in (app.post(f"{BASE}/run", headers=app.owner), app.delete(f"{BASE}/run", headers=app.owner),
                    switch(app, False, who=app.owner)):
        assert request.status_code == 403
    assert shown(app, app.owner)["can_manage"] is False and shown(app)["can_manage"] is True
    assert switch(app, True, bank="nowhere").status_code == 404


def test_it_cannot_be_turned_on_without_swift_ml(tmp_path):
    app = build(tmp_path, None)
    assert switch(app, True).status_code == 409
    assert shown(app) == {"enabled": False, "available": False, "can_manage": True}


# --- Grouping ---


def test_groups_are_unnamed_and_hold_two_photos_at_least(app):
    docs = album(app)
    job = run(app)
    result = shown(app)
    assert members(result) == [BLUE, RED]
    assert [group["name"] for group in result["groups"]] == ["Nhóm 1", "Nhóm 2"]
    [item] = [f for f in result["groups"][0]["files"] if f["filename"] == "r1.png"]
    assert item["id"] == docs["r1.png"]["id"] and item["can_remove"] is True
    [box] = item["boxes"]
    assert box == pytest.approx({"x": 0.05, "y": 0.2, "width": 0.25, "height": 0.5}, abs=0.02)
    assert result["job"]["id"] == job["id"] and result["job"]["status"] == "completed"
    assert result["last_run"]["included"] == 5 and result["last_run"]["left_out"] == []
    assert docs["g1.png"]["id"] not in stored_files(app)  # alone, so nothing is kept about it


def test_only_file_box_and_group_are_stored(app):
    docs = album(app)
    run(app)
    saved = record(app)
    assert set(saved) == {"bank_id", "run", "job_id", "groups", "removed", "last_run"}
    for group in saved["groups"]:
        assert set(group) == {"id", "faces"}
        for face in group["faces"]:
            assert set(face) == {"document_id", "version", "box"} and set(face["box"]) == {"x", "y", "width", "height"}
    for path in app.pipeline.store.root.rglob("*"):
        if path.is_file():
            content = path.read_bytes()
            assert SECRET.encode() not in content and b"entity-red" not in content, path
    [sent] = app.fake.requests
    identities = {doc["id"] for doc in docs.values()}
    assert {item["id"] for item in sent} == {"0", "1", "2", "3", "4"} and not identities & {i["id"] for i in sent}
    jobs = ok(app.get("/jobs", headers=ADMIN_KEY(app)))
    assert "box" not in json.dumps([job for job in jobs if job["job_type"] == "faces"])
    assert not app.pipeline.index.client.collection_exists(app.pipeline.index.name("faces"))


def test_the_exif_of_a_photo_is_not_sent(app):
    ok(switch(app, True))
    image = Image.open(io.BytesIO(snapshot("red")))
    exif = Image.Exif()
    exif[0x010E] = "taken-at-home"
    for name, shade in (("a.jpg", 250), ("b.jpg", 240)):
        image = Image.open(io.BytesIO(snapshot("red", shade=shade)))
        add(app, name, encoded(image, "JPEG", exif=exif, quality=95))
    work(app)
    run(app)
    for item in app.fake.requests[-1]:
        assert b"taken-at-home" not in base64.b64decode(item["data"])


def test_nothing_about_faces_reaches_mcp_search_or_other_members(app):
    docs = album(app)
    run(app)
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "document_get", "arguments": {"document_id": docs["r1.png"]["id"]}}}
    answer = ok(app.post("/mcp", json=call, headers=app.owner))["result"]["content"][0]["text"]
    assert "face" not in answer.lower() and "Nhóm" not in answer
    assert not [job for job in ok(app.get("/jobs", headers=app.owner)) if job["job_type"] == "faces"]
    theirs = shown(app, app.viewer)
    assert theirs["can_manage"] is False and "job" not in theirs and "last_run" not in theirs
    assert members(theirs) == [BLUE, RED]
    assert not any(item["can_remove"] for group in theirs["groups"] for item in group["files"])


def test_one_photo_is_not_worth_a_call(app):
    ok(switch(app, True))
    add(app, "r1.png", snapshot("red", "red"))
    work(app)
    job = run(app)
    assert job_status(app, job) == "completed" and face_calls(app) == [] and shown(app)["groups"] == []


def test_later_uploads_join_only_when_run_again(app):
    album(app)
    run(app)
    add(app, "g2.png", snapshot("green", shade=240))
    work(app)
    assert len(face_calls(app)) == 1 and members(shown(app)) == [BLUE, RED]
    run(app)
    assert members(shown(app)) == [BLUE, ["g1.png", "g2.png"], RED]


def test_a_space_only_groups_its_own_photos(app):
    album(app)
    add(app, "w.png", snapshot("green", shade=230), bank_id="work")
    work(app)
    run(app)
    assert members(shown(app)) == [BLUE, RED] and len(app.fake.requests[-1]) == 5


# --- Files that leave ---


def test_a_restricted_file_leaves_every_group(app):
    docs = album(app)
    run(app)
    share(app, docs["b1.png"], NOBODY)
    assert members(shown(app)) == [RED]  # the owner and the administrator too: one photo is left of blue
    assert members(shown(app, app.viewer)) == [RED]
    run(app)
    assert len(app.fake.requests[-1]) == 4 and docs["b1.png"]["id"] not in stored_files(app)


def test_a_trashed_file_leaves_the_groups_until_restored(app):
    docs = album(app)
    run(app)
    identity = docs["b1.png"]["id"]
    ok(app.delete(f"/documents/{identity}", headers=app.owner))
    assert members(shown(app)) == [RED]
    ok(app.post(f"/documents/{identity}/restore", headers=app.owner))
    assert members(shown(app)) == [BLUE, RED]


def test_a_file_that_moved_to_another_space_loses_its_face_data(app):
    docs = album(app)
    run(app)
    doc = app.pipeline.store.document(docs["b1.png"]["id"], docs["b1.png"]["version"])
    app.pipeline.store.save_document(doc.model_copy(update={"bank_id": "work"}), keep_order=True)
    assert members(shown(app)) == [RED]
    assert doc.id not in stored_files(app)


def test_purging_a_file_deletes_its_face_data_at_once(app):
    docs = album(app)
    run(app)
    identity = docs["b1.png"]["id"]
    ok(app.delete(f"/documents/{identity}", headers=app.owner))
    ok(app.delete(f"/documents/{identity}", params={"purge": True}, headers=app.owner))
    assert identity not in app.pipeline.store.path("drive/faces/default.json").read_text()
    assert members(shown(app)) == [RED]


def test_turning_it_off_deletes_everything_and_on_again_starts_empty(app):
    album(app)
    run(app)
    assert ok(switch(app, False))["enabled"] is False
    assert not list(app.pipeline.store.path("drive/faces").glob("*"))
    ok(switch(app, True))
    assert shown(app)["groups"] == []


def test_deleting_the_space_deletes_its_face_data(app):
    ok(app.post("/memory/banks", json={"id": "trip", "name": "Trip"}, headers=app.owner), 201)
    ok(switch(app, True, bank="trip"))
    path = app.pipeline.store.path("drive/faces/trip.json")
    assert path.exists()
    ok(app.delete("/memory/banks/trip", headers=ADMIN_KEY(app)))
    assert not path.exists()


# --- While it runs ---


def test_turning_it_off_while_it_runs_leaves_nothing(app):
    album(app)
    app.fake.on["cluster"] = lambda: ok(switch(app, False))
    job = run(app)
    assert record(app) is None and job_status(app, job) == "cancelled"


def test_turning_it_off_and_on_while_it_runs_does_not_bring_the_old_result(app):
    album(app)
    app.fake.on["cluster"] = lambda: (ok(switch(app, False)), ok(switch(app, True)))
    run(app)
    assert record(app)["groups"] == []


def test_a_file_purged_while_it_runs_is_not_written_back(app):
    docs = album(app)
    identity = docs["r1.png"]["id"]

    def purge():
        ok(app.delete(f"/documents/{identity}", headers=app.owner))
        ok(app.delete(f"/documents/{identity}", params={"purge": True}, headers=app.owner))

    app.fake.on["cluster"] = purge
    run(app)
    assert identity not in app.pipeline.store.path("drive/faces/default.json").read_text()
    assert members(shown(app)) == [BLUE, ["r2.png", "rb.png"]]


def test_cancelling_keeps_the_previous_groups(app):
    album(app)
    run(app)
    add(app, "g2.png", snapshot("green", shade=240))
    work(app)
    queued = run(app, worked=False)
    ok(app.delete(f"{BASE}/run", headers=ADMIN_KEY(app)))
    work(app)
    assert job_status(app, queued) == "cancelled" and len(face_calls(app)) == 1
    app.fake.on["cluster"] = lambda: ok(app.delete(f"{BASE}/run", headers=ADMIN_KEY(app)))
    running = run(app)
    assert job_status(app, running) == "cancelled" and len(face_calls(app)) == 2
    assert members(shown(app)) == [BLUE, RED]


@pytest.mark.parametrize("answer", ["refused", "nonsense"])
def test_a_failure_keeps_the_previous_groups_and_the_state_of_files(app, answer):
    import httpx

    docs = album(app)
    run(app)
    states = [ok(app.get(f"/drive/files/{d['id']}", headers=app.owner))["search"] for d in docs.values()]
    app.fake.broken["cluster"] = (
        httpx.Response(503, json={"success": False, "error": {"code": "unavailable"}})
        if answer == "refused" else httpx_ok({"faces": "?"})
    )
    job = run(app)
    assert job_status(app, job) == "failed"
    assert shown(app)["job"]["error"] and members(shown(app)) == [BLUE, RED]
    assert [ok(app.get(f"/drive/files/{d['id']}", headers=app.owner))["search"] for d in docs.values()] == states


def test_a_second_start_returns_the_job_under_way(app):
    album(app)
    assert run(app, worked=False)["id"] == run(app, worked=False)["id"]


# --- "Không phải người này" ---


def remove(app, group, identity, who=None):
    return app.delete(f"{BASE}/groups/{group}/files/{identity}", headers=who or app.owner)


def group_of(app, names, who=None):
    [group] = [g for g in shown(app, who)["groups"] if sorted(f["filename"] for f in g["files"]) == names]
    return group["id"]


def test_a_photo_removed_from_a_group_stays_out(app):
    docs = album(app)
    run(app)
    red = group_of(app, RED)
    identity = docs["rb.png"]["id"]
    assert remove(app, red, identity, app.viewer).status_code == 403
    assert remove(app, red, docs["b1.png"]["id"]).status_code == 404
    ok(remove(app, red, identity))
    assert members(shown(app)) == [BLUE, ["r1.png", "r2.png"]]  # its other face stays
    run(app)
    assert members(shown(app)) == [BLUE, ["r1.png", "r2.png"]]


def test_a_caller_who_cannot_edit_the_file_cannot_remove_it(app):
    docs = album(app)
    run(app)
    share(app, docs["r1.png"], {"everyone": "view", "people": {}})
    assert remove(app, group_of(app, RED), docs["r1.png"]["id"], app.other).status_code == 403


# --- Limits ---


def test_the_limits_of_one_request():
    assert faces.MAX_IMAGES == 50 and faces.MAX_BYTES == 100 * 1024 * 1024


def test_photos_beyond_one_request_are_left_out_and_named(app, monkeypatch):
    monkeypatch.setattr(faces, "MAX_IMAGES", 3)
    docs = album(app)
    for minute, doc in enumerate(docs.values()):  # uploaded within one second otherwise
        stored = app.pipeline.store.document(doc["id"], doc["version"])
        made = stored.model_copy(update={"created_at": f"2026-01-01T00:0{minute}:00Z"})
        app.pipeline.store.save_document(made, keep_order=True)
    run(app)
    result = shown(app)
    assert len(app.fake.requests[-1]) == 3 and result["last_run"]["included"] == 3
    left = result["last_run"]["left_out"]
    assert sorted(row["filename"] for row in left) == ["r1.png", "r2.png"]  # the oldest
    assert all("3 ảnh" in row["reason"] for row in left)


def test_photos_beyond_the_size_of_one_request_are_left_out(app, monkeypatch):
    album(app)
    monkeypatch.setattr(faces, "MAX_BYTES", 1)
    run(app)
    assert face_calls(app) == [] and len(shown(app)["last_run"]["left_out"]) == 5


def test_a_damaged_photo_is_left_out_with_a_reason(app):
    album(app)
    add(app, "hong.png", b"\x89PNG\r\n\x1a\nnot a picture", process=False)
    run(app)
    [row] = shown(app)["last_run"]["left_out"]
    assert row["filename"] == "hong.png" and row["reason"].startswith(faces.UNREADABLE)
    assert members(shown(app)) == [BLUE, RED]
