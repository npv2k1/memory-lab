"""Grouping the photos of a space by the person they seem to show (UC15).

No picture of a person is used: a "face" is a coloured square, and the fake server finds squares by colour.
"""

import base64
import io
import json
from datetime import timedelta

import httpx
import pytest
from PIL import Image, ImageChops, ImageDraw
from test_media import MP4, WAV, FakeMedia
from test_photos import ADMIN, NOBODY, CONFIG, FakePhotos, add, build, encoded, ok, share, work

from memory_lab.drive import stale
from memory_lab.providers import swift_ml
from memory_lab.drive import faces, insights, video
from memory_lab.observability import action_log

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
    path = app.pipeline.store.path("drive/faces/default/record.json")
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
    assert identity not in app.pipeline.store.path("drive/faces/default/record.json").read_text()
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
    path = app.pipeline.store.path("drive/faces/trip/record.json")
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
    assert identity not in app.pipeline.store.path("drive/faces/default/record.json").read_text()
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
    return app.post(f"{BASE}/remove", json={"group_id": group, "file_id": identity}, headers=who or app.owner)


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


# --- Logs ---


def test_no_log_links_a_file_to_a_face_group(app):
    docs = album(app)
    run(app)
    group, identity = group_of(app, RED), docs["rb.png"]["id"]
    action_log.clear()
    ok(remove(app, group, identity))
    store = app.app.state.enterprise_store
    audit = store.list_audit_logs(tenant_id="default", limit=500)
    assert any(row["resource"] == f"{BASE}/remove" for row in audit)
    for entries in (audit, action_log.query(tenant_id="default", limit=500)):
        written = json.dumps(entries, default=str)
        assert group not in written
        assert not [e for e in entries if identity in json.dumps(e, default=str) and "faces" in json.dumps(e, default=str)]


@pytest.mark.parametrize("identity", ["../x", "a/b", ""])
def test_a_file_id_in_the_body_is_checked(app, identity):
    album(app)
    run(app)
    assert remove(app, group_of(app, RED), identity, ADMIN_KEY(app)).status_code == 422


# --- What is sent ---


def test_an_original_that_cannot_be_decoded_here_is_never_sent(app):
    album(app)
    heic = b"\x00\x00\x00\x18ftypheic" + b"taken-at-home" * 10
    add(app, "may.heic", heic, process=False)
    run(app)
    assert all(b"taken-at-home" not in base64.b64decode(item["data"]) for item in app.fake.requests[-1])
    [row] = shown(app)["last_run"]["left_out"]
    assert row["filename"] == "may.heic" and row["reason"] == faces.UNCONVERTED


def test_a_change_while_waiting_for_a_slot_is_not_sent(app, monkeypatch):
    """The last check happens after the slot is taken."""
    docs = album(app)
    _before_sending(app, monkeypatch, lambda: ok(app.delete(f"/documents/{docs['b1.png']['id']}", headers=app.owner)))
    run(app)
    [sent] = app.fake.requests
    assert len(sent) == 4 and docs["b1.png"]["id"] not in stored_files(app)


@pytest.mark.parametrize("change", ["off", "cancel"])
def test_switching_off_or_cancelling_while_waiting_for_a_slot_sends_nothing(app, monkeypatch, change):
    album(app)
    act = (lambda: ok(switch(app, False))) if change == "off" else (
        lambda: ok(app.delete(f"{BASE}/run", headers=ADMIN_KEY(app))))
    _before_sending(app, monkeypatch, act)
    job = run(app)
    assert face_calls(app) == [] and job_status(app, job) == "cancelled"


def _before_sending(app, monkeypatch, act):
    """``act`` runs once, when the request has its slot and is about to be checked."""
    client = app.pipeline.swift_ml
    send = client._send
    done = []

    def late(*args, **kwargs):
        ready = kwargs.get("ready")
        if ready:
            def checked():
                if not done:
                    done.append(True)
                    act()
                return ready()
            kwargs["ready"] = checked
        return send(*args, **kwargs)

    monkeypatch.setattr(client, "_send", late)


def test_clustering_is_a_long_call_with_the_media_timeout_and_slot(app, monkeypatch):
    asked = []
    original = httpx.Client

    def client(*args, **kwargs):
        asked.append(kwargs.get("timeout"))
        return original(*args, **kwargs)

    album(app)
    app.pipeline.swift_ml.media_timeout = 321.0
    slot = app.pipeline.swift_ml._media_slot
    free = []
    app.fake.on["cluster"] = lambda: free.append(slot._value)
    monkeypatch.setattr("memory_lab.providers.swift_ml.httpx.Client", client)
    run(app)
    [timeout] = asked
    assert timeout.read == 321 and timeout.connect == swift_ml.CONNECT_TIMEOUT_S
    assert free == [slot._initial_value - 1] and slot._value == slot._initial_value


def test_video_frames_and_generated_files_are_never_sent(app, monkeypatch):
    media = FakeMedia()
    frame = snapshot("red", fmt="JPEG")  # a face that would be found, if it were ever sent
    monkeypatch.setattr(video, "extract_frame", lambda path, at_ms: (frame, at_ms))

    def handler(request):
        path = request.url.path
        if path.startswith(("/v1/speech/", "/v1/media/video/")):
            return media(request)
        return app.fake(request)

    app.pipeline.swift_ml._transport = httpx.MockTransport(handler)
    album(app)
    clip = add(app, "clip.mp4", MP4, process=False)
    sound = add(app, "talk.wav", WAV, process=False)
    ok(app.post(f"/drive/files/{sound['id']}/transcribe", params={"locale": "en-US"}, headers=app.owner), 202)
    done = work(app)
    assert {"video", "transcribe"} <= {job["job_type"] for job in done}
    assert media.sent("/video/analyze") and media.sent("/transcribe") and not app.fake.requests
    assert ok(app.get(f"/drive/files/{clip['id']}/video", headers=app.owner))["video"]["key_frame_ms"] == 5000
    run(app)
    [images] = app.fake.requests
    assert len(images) == 5  # the five photos, nothing made from the video or the recording
    assert shown(app)["last_run"]["left_out"] == []  # not even looked at


# --- The answer ---


def _answer(*boxes, entity="e"):
    rows = [{"assetId": str(asset), "entityId": entity, "box": box} for asset, box in boxes]
    return httpx_ok({"faces": rows, "entities": []})


def test_an_answer_without_a_usable_face_keeps_the_previous_groups(app):
    album(app)
    run(app)
    app.fake.broken["cluster"] = _answer((99, {"x": 0, "y": 0, "width": 1, "height": 1}), (0, {"x": "?"}))
    job = run(app)
    assert job_status(app, job) == "failed" and members(shown(app)) == [BLUE, RED]


def test_faces_without_a_group_of_their_own_make_no_group_and_no_failure(app):
    album(app)
    run(app)
    box = {"x": 0.1, "y": 0.1, "width": 0.5, "height": 0.5}
    app.fake.broken["cluster"] = httpx_ok(
        {"faces": [{"faceId": str(n), "assetId": str(n), "box": box} for n in range(3)], "entities": []}
    )
    job = run(app)
    assert job_status(app, job) == "completed" and shown(app)["groups"] == []


def test_boxes_stay_inside_the_picture_and_are_limited_per_image(app, monkeypatch):
    monkeypatch.setattr(faces, "MAX_FACES_PER_IMAGE", 2)
    album(app)
    wide = {"x": -0.5, "y": 0.5, "width": 2.0, "height": 2.0}
    small = {"x": 0.1, "y": 0.1, "width": 0.01, "height": 0.01}
    app.fake.broken["cluster"] = _answer((0, small), (0, wide), (0, wide), (1, wide))
    run(app)
    [group] = record(app)["groups"]
    assert len(group["faces"]) == 3
    assert all(face["box"] == {"x": 0.0, "y": 0.5, "width": 1.0, "height": 0.5} for face in group["faces"])


# --- Leftovers ---


@pytest.mark.parametrize("how", ["off", "purge", "space"])
def test_temporary_copies_of_the_record_are_removed(app, how):
    ok(app.post("/memory/banks", json={"id": "trip", "name": "Trip"}, headers=app.owner), 201)
    ok(switch(app, True, bank="trip"))
    leftover = app.pipeline.store.path("drive/faces/trip") / ".tmp.killed"
    leftover.write_bytes(b"{}")
    if how == "off":
        ok(switch(app, False, bank="trip"))
    elif how == "space":
        ok(app.delete("/memory/banks/trip", headers=ADMIN_KEY(app)))
    else:
        doc = add(app, "a.png", snapshot("red"), process=False)
        ok(app.delete(f"/documents/{doc['id']}", headers=app.owner))
        ok(app.delete(f"/documents/{doc['id']}", params={"purge": True}, headers=app.owner))
    assert not leftover.exists()


def test_a_left_out_file_that_is_being_purged_is_not_written(app):
    album(app)
    doc = add(app, "hong.png", b"\x89PNG\r\n\x1a\nnot a picture", process=False)
    held = app.pipeline.store.lock(doc["id"])  # as a purge holds it
    app.fake.on["cluster"] = held.__enter__
    try:
        run(app)
    finally:
        held.__exit__(None, None, None)
    assert doc["id"] not in json.dumps(record(app))


def test_face_data_goes_even_when_the_purge_then_fails(app, monkeypatch):
    docs = album(app)
    run(app)
    identity = docs["b1.png"]["id"]
    ok(app.delete(f"/documents/{identity}", headers=app.owner))

    def down(*_args, **_kwargs):
        raise RuntimeError("qdrant is down")

    monkeypatch.setattr(app.pipeline.index, "delete_points", down)
    with pytest.raises(RuntimeError):
        app.delete(f"/documents/{identity}", params={"purge": True}, headers=app.owner)
    assert identity not in stored_files(app)


# --- More changes while it runs ---


def test_a_file_trashed_or_restricted_while_it_runs_is_not_stored(app):
    docs = album(app)

    def change():
        ok(app.delete(f"/documents/{docs['b1.png']['id']}", headers=app.owner))
        share(app, docs["r1.png"], NOBODY)

    app.fake.on["cluster"] = change
    run(app)
    assert not {docs["b1.png"]["id"], docs["r1.png"]["id"]} & stored_files(app)
    assert members(shown(app)) == [["r2.png", "rb.png"]]


def test_a_removal_made_while_it_runs_is_kept(app):
    docs = album(app)
    run(app)
    app.fake.on["cluster"] = lambda: ok(remove(app, group_of(app, RED), docs["rb.png"]["id"]))
    run(app)
    assert members(shown(app)) == [BLUE, ["r1.png", "r2.png"]]


def test_a_dead_worker_can_be_followed_by_a_new_run(app, monkeypatch):
    album(app)
    dead = run(app, worked=False)
    queue = app.app.state.job_queue
    queue.store.update_job(dead["id"], status="running", progress=25)
    monkeypatch.setattr(stale, "limit", lambda: timedelta(0))
    state = shown(app)["job"]
    assert state["status"] == "failed" and state["error"] == insights.STALE_ERROR
    assert run(app, worked=False)["id"] != dead["id"]
    old = queue.store.get_job(dead["id"])
    queue.execute_job(old, app.app.state.registry)  # the old worker comes back
    assert face_calls(app) == [] and record(app)["groups"] == []


# --- Texts ---


def test_the_administrator_sees_no_raw_error(app):
    album(app)
    app.fake.broken["cluster"] = httpx.Response(503, json={"success": False, "error": {"code": "unavailable"}})
    run(app)
    assert shown(app)["job"] == {"id": shown(app)["job"]["id"], "status": "failed", "error": faces.MAC_FAILED}


def test_the_count_is_of_images_really_compared_and_the_limit_is_flagged(app, monkeypatch):
    ok(switch(app, True))
    add(app, "r1.png", snapshot("red"))
    work(app)
    run(app)
    assert shown(app)["last_run"]["included"] == 0 and shown(app)["last_run"]["limited"] is False
    add(app, "r2.png", snapshot("red", shade=240))
    add(app, "r3.png", snapshot("red", shade=230))
    work(app)
    monkeypatch.setattr(faces, "MAX_IMAGES", 2)
    run(app)
    assert shown(app)["last_run"]["included"] == 2 and shown(app)["last_run"]["limited"] is True
