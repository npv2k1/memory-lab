from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from authlib.integrations.starlette_client.apps import StarletteOAuth2App
from fastapi import HTTPException
from fastapi.testclient import TestClient

from apps.api.main import create_app
from memory_lab.core.config import Settings
from memory_lab.enterprise.store import EnterpriseStore
from memory_lab.enterprise.workspaces import Workspaces


def enterprise_app(tmp_path):
    return create_app(
        Settings(
            data_dir=tmp_path,
            auth_mode="enterprise",
            jwt_secret="0123456789abcdef" * 3,
            admin_bootstrap_key="operator",
            oidc_issuer="https://id.example",
            oidc_client_id="lab",
            oidc_client_secret="private",
            workspace_url="https://lab.example",
            qdrant_url=":memory:",
        )
    )


def test_personal_oidc_invites_and_revocation(tmp_path, monkeypatch):
    app = enterprise_app(tmp_path)
    identity = {
        "iss": "https://id.example",
        "sub": "one",
        "email": "one@example.com",
        "email_verified": True,
    }

    async def claims(self, request):
        return {"userinfo": identity}

    monkeypatch.setattr(StarletteOAuth2App, "authorize_access_token", claims)

    async def metadata(self):
        return {
            "issuer": "https://id.example",
            "authorization_endpoint": "https://id.example/login",
        }

    monkeypatch.setattr(StarletteOAuth2App, "load_server_metadata", metadata)
    delivered = []
    monkeypatch.setattr(
        "memory_lab.enterprise.mail.send_invitation",
        lambda settings, email, team, token: delivered.append(token),
    )
    with (
        TestClient(app, base_url="https://lab.example") as owner,
        TestClient(app, base_url="https://lab.example") as member,
    ):
        for client in (member, owner):
            client.headers.update(
                {"Origin": "https://lab.example", "X-Workspace-Request": "1"}
            )
        redirect = owner.get("/auth/oidc/login", follow_redirects=False)
        params = parse_qs(urlsplit(redirect.headers["location"]).query)
        assert {"state", "nonce", "code_challenge"} <= params.keys()
        assert params["redirect_uri"] == ["https://lab.example/api/auth/oidc/callback"]
        assert (
            owner.get("/auth/oidc/callback", follow_redirects=False).status_code == 303
        )
        payload = {"name": "Example", "request_id": str(uuid4())}
        assert (
            owner.post(
                "/workspace/teams",
                json=payload,
                headers={"Origin": "https://elsewhere.example"},
            ).status_code
            == 403
        )
        first = owner.post("/workspace/teams", json=payload).json()
        assert owner.post("/workspace/teams", json=payload).json() == first
        second = owner.post(
            "/workspace/teams",
            json={**payload, "org_id": first["org_id"], "name": "Other"},
        ).json()
        owner.headers["X-Tenant-ID"] = first["team_id"]
        identity.update(sub="two", email="two@example.com")
        member.get("/auth/oidc/callback", follow_redirects=False)
        invite = {"email": identity["email"], "role": "editor"}
        for _ in range(2):
            assert owner.post("/workspace/invitations", json=invite).status_code == 201
        assert (
            member.post("/workspace/accept", json={"token": delivered[0]}).status_code
            == 410
        )
        for _ in range(2):
            assert (
                member.post("/workspace/accept", json={"token": delivered[1]}).json()[
                    "team_id"
                ]
                == first["team_id"]
            )
        member.headers["X-Tenant-ID"] = first["team_id"]
        assert member.get("/auth/me").json()["role"] == "editor"
        assert member.post("/auth/token").status_code == 403
        assert (
            member.get("/jobs", headers={"X-Tenant-ID": second["team_id"]}).status_code
            == 403
        )
        member_id = member.get("/auth/me").json()["actor"]
        assert (
            owner.put(
                "/workspace/members/" + member_id, json={"role": "viewer"}
            ).status_code
            == 200
        )
        assert member.get("/auth/me").json()["role"] == "viewer"
        assert owner.delete("/workspace/members/" + member_id).status_code == 200
        assert member.get("/documents").status_code == 403
        assert owner.get("/workspace/usage").json()["source_bytes"] == 0
        assert member.post("/auth/logout").status_code == 200
        assert not member.get("/workspace").json()["authenticated"]
        identity.update(iss="https://wrong.example")
        assert (
            member.get("/auth/oidc/callback", follow_redirects=False).status_code == 401
        )


def test_team_admin_scoping(tmp_path):
    app = enterprise_app(tmp_path)
    store = app.state.enterprise_store
    store.ensure_tenant("b", "B")
    other = store.create_api_key("b", "b")
    with TestClient(app) as client:
        for role in ("admin", "viewer", "editor"):
            key = store.create_api_key("default", role, role)
            machine = {"X-API-Key": key["api_key"]}
            bearer = client.post("/auth/token", headers=machine).json()["access_token"]
            for auth in (machine, {"Authorization": "Bearer " + bearer}):
                for path in (
                    "/documents",
                    "/memory/records",
                    "/experiments/reports",
                    "/jobs",
                ):
                    assert (
                        client.get(
                            path, headers={**auth, "X-Tenant-ID": "b"}
                        ).status_code
                        == 403
                    )
                assert (
                    client.post(
                        "/mcp",
                        json={"method": "tools/list"},
                        headers={**auth, "X-Tenant-ID": "b"},
                    ).status_code
                    == 403
                )
                assert client.get("/admin/tenants", headers=auth).status_code == 403
                assert (
                    client.get("/admin/api-keys?tenant_id=b", headers=auth).status_code
                    == 403
                )
                assert client.delete(
                    "/admin/api-keys/" + other["id"], headers=auth
                ).status_code in (403, 404)
            store.revoke_api_key(key["id"])
            assert (
                client.get(
                    "/documents", headers={"Authorization": "Bearer " + bearer}
                ).status_code
                == 401
            )


def exercise_transactions(stores):
    a, b = stores
    # Separate connections model two workers and two concurrent team administrators.
    ws = Workspaces(a)
    owner = ws.user(ws.login("issuer", "owner", "one@example.org"))
    second = ws.user(ws.login("issuer", "second", "two@example.org"))
    team = ws.provision(owner["id"], "A", str(uuid4()))["team_id"]
    with a.write_transaction() as c:
        a._execute(
            c, "INSERT INTO memberships VALUES(?,?,'admin')", (team, second["id"])
        )
        a._execute(c, "UPDATE teams SET job_limit=1 WHERE id=?", (team,))

    def demote(item):
        store, user = item
        try:
            Workspaces(store).change_member(team, user["id"], "viewer")
            return 200
        except HTTPException as exc:
            return exc.status_code

    with ThreadPoolExecutor(2) as executor:
        assert sorted(executor.map(demote, zip(stores, [owner, second]))) == [200, 409]
    a.create_job(team, "test", {})
    a.create_job(team, "test", {})
    another = ws.provision(owner["id"], "B", str(uuid4()))["team_id"]
    a.create_job(another, "test", {})
    with ThreadPoolExecutor(2) as executor:
        jobs = list(executor.map(lambda s: s.claim_next_queued_job("worker"), stores))
    assert {job["tenant_id"] for job in jobs} == {team, another}
    assert not a.claim_next_queued_job("worker")
    job = next(j for j in jobs if j["tenant_id"] == team)
    assert a.transition_job(team, job["id"], "cancel") == "cancelling"
    assert not a.claim_next_queued_job("worker")
    assert (
        a.update_job(job["id"], status="completed", progress=100)["status"]
        == "cancelled"
    )
    assert a.transition_job(team, job["id"], "retry") == "queued"
    assert b.claim_next_queued_job("worker")["tenant_id"] == team


def test_sqlite_concurrency_and_migration(tmp_path):
    import sqlite3

    from memory_lab.enterprise.store import SCHEMA_SQL

    with sqlite3.connect(tmp_path / "enterprise.db") as c:
        for ddl in SCHEMA_SQL:
            c.execute(ddl)
        c.execute(
            "INSERT INTO tenants(id,name,created_at) VALUES('legacy','Existing team','2026')"
        )
    stores = [EnterpriseStore(tmp_path), EnterpriseStore(tmp_path)]
    with stores[0]._conn() as c:
        assert (
            stores[0]._fetchone(c, "SELECT org_id FROM teams WHERE id='legacy'")[
                "org_id"
            ]
            == "legacy:legacy"
        )
    exercise_transactions(stores)


def test_postgres_concurrency(tmp_path):
    import os

    url = os.getenv("WORKSPACE_TEST_POSTGRES")
    if not url:
        pytest.skip("Set WORKSPACE_TEST_POSTGRES to a disposable PostgreSQL database")
    exercise_transactions(
        [EnterpriseStore(tmp_path, url), EnterpriseStore(tmp_path, url)]
    )


def test_usage_quota_and_duplicate_upload(tmp_path):
    app = enterprise_app(tmp_path)
    with TestClient(app) as client:
        operator = {"X-Admin-Secret": "operator"}
        key = app.state.enterprise_store.create_api_key("default", "manager", "admin")
        team = {"X-API-Key": key["api_key"]}
        assert (
            client.put(
                "/workspace/storage-limit", headers=team, json={"bytes": 3}
            ).status_code
            == 403
        )
        assert (
            client.put(
                "/workspace/storage-limit", headers=operator, json={"bytes": 3}
            ).status_code
            == 200
        )
        for _ in range(2):
            assert (
                client.post(
                    "/documents", headers=team, files={"file": ("a.txt", b"abc")}
                ).status_code
                == 201
            )
        assert (
            client.post(
                "/documents", headers=team, files={"file": ("b.txt", b"x")}
            ).status_code
            == 429
        )
        usage = client.get("/workspace/usage", headers=team).json()
        assert (
            usage["documents"],
            usage["source_bytes"],
            usage["max_source_bytes"],
        ) == (1, 3, 3)
        store = app.state.enterprise_store
        store.create_job("default", "unsupported", {})
        failed = app.state.job_queue.pop_and_execute(app.state.registry)
        assert failed["status"] == "failed"
        assert client.get("/workspace/usage", headers=team).json()["running"] == 0
        assert (
            client.post("/jobs/" + failed["id"] + "/retry", headers=team).json()[
                "status"
            ]
            == "queued"
        )


def test_provision_rollback_and_invitation_failures(tmp_path, monkeypatch):
    store = EnterpriseStore(tmp_path)
    ws = Workspaces(store)
    user = ws.user(ws.login("oidc", "1", "owner@example.com"))
    req = str(uuid4())
    execute = store._execute

    def fail(conn, sql, params=()):
        if sql.startswith("INSERT INTO memberships"):
            raise RuntimeError("simulated write failure")
        return execute(conn, sql, params)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_execute", fail)
        with pytest.raises(RuntimeError):
            ws.provision(user["id"], "A", req)
    assert len(store.list_tenants()) == 1
    team = ws.provision(user["id"], "A", req)["team_id"]
    sent = []
    monkeypatch.setattr(
        "memory_lab.enterprise.mail.send_invitation",
        lambda *args: sent.append(args[-1]),
    )
    ws.invite(team, "person@example.com", "viewer", None)
    with pytest.raises(HTTPException) as exc:
        ws.accept(sent[-1], user)
    assert exc.value.status_code == 403
    person = ws.user(ws.login("oidc", "2", "person@example.com"))
    with ThreadPoolExecutor(2) as executor:
        accepted = list(executor.map(lambda _: ws.accept(sent[-1], person), range(2)))
    assert accepted[0] == accepted[1]
    assert len(ws.members(team)) == 2
    ws.invite(team, "person@example.com", "admin", None)
    with store.write_transaction() as c:
        store._execute(c, "UPDATE invitations SET expires=0 WHERE accepted_by IS NULL")
    with pytest.raises(HTTPException) as exc:
        ws.accept(sent[-1], person)
    assert exc.value.status_code == 410
