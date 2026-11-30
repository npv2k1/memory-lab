from typing import Literal
from uuid import UUID

from authlib.integrations.base_client import OAuthError
from authlib.integrations.starlette_client import OAuth
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from memory_lab.core.models import utc_now_iso
from memory_lab.enterprise.auth import AuthContext
from memory_lab.enterprise.workspaces import Workspaces


class Provision(BaseModel):
    name: str = Field(min_length=1, max_length=120, pattern=r"\S")
    request_id: UUID
    org_id: str | None = None


class MemberRole(BaseModel):
    role: Literal["admin", "editor", "viewer"]


class Invite(MemberRole):
    email: str = Field(max_length=254, pattern=r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")


class Acceptance(BaseModel):
    token: str = Field(min_length=20, max_length=128)


class StorageLimit(BaseModel):
    bytes: int | None = Field(ge=0)


class JobLimit(BaseModel):
    limit: int = Field(ge=1, le=1024)


def install_workspaces(app, settings, store, resolve, resolve_admin):
    ws = Workspaces(store)
    origin = settings.workspace_url.rstrip("/")
    oidc = None
    if settings.auth_mode == "enterprise" and settings.oidc_issuer:
        if (
            not origin.startswith("https://")
            or not settings.oidc_issuer.startswith("https://")
            or len(settings.jwt_secret) < 32
            or settings.jwt_secret.startswith("change-me")
            or not settings.oidc_client_id
            or not settings.oidc_client_secret
        ):
            raise ValueError(
                "OIDC requires HTTPS, client credentials and a private JWT_SECRET of at least 32 characters"
            )
        app.add_middleware(
            SessionMiddleware,
            secret_key=settings.jwt_secret,
            session_cookie="mlab_oidc",
            https_only=True,
            max_age=600,
            same_site="lax",
        )
        oidc = OAuth().register(
            "provider",
            client_id=settings.oidc_client_id,
            client_secret=settings.oidc_client_secret,
            server_metadata_url=settings.oidc_issuer.rstrip("/")
            + "/.well-known/openid-configuration",
            client_kwargs={"scope": "openid email", "code_challenge_method": "S256"},
        )

    @app.middleware("http")
    async def protect_session_writes(request, call_next):
        if (
            request.cookies.get("mlab_session")
            and request.method
            not in {
                "GET",
                "HEAD",
                "OPTIONS",
            }
            and (
                request.headers.get("origin") != origin
                or request.headers.get("X-Workspace-Request") != "1"
            )
        ):
            return JSONResponse(
                {"detail": "Same-origin workspace request required"},
                status_code=403,
            )
        response = await call_next(request)
        if request.cookies.get("mlab_session") or request.url.path.startswith(
            ("/workspace", "/auth/oidc")
        ):
            response.headers["Cache-Control"] = "no-store"
        return response

    def person(request):
        if not oidc:
            raise HTTPException(401, "Personal sign-in is not configured")
        return ws.user(request.cookies.get("mlab_session", ""))

    @app.get("/auth/oidc/login")
    async def login(request: Request):
        if not oidc:
            raise HTTPException(503, "OIDC is not configured")
        return await oidc.authorize_redirect(
            request, origin + "/api/auth/oidc/callback"
        )

    @app.get("/auth/oidc/callback")
    async def callback(request: Request):
        if not oidc:
            raise HTTPException(503, "OIDC is not configured")
        try:
            token = await oidc.authorize_access_token(request)
        except OAuthError as exc:
            raise HTTPException(401, "Login could not be verified") from exc
        claims = token.get("userinfo") or {}
        if claims.get("iss") != settings.oidc_issuer or not claims.get("sub"):
            raise HTTPException(401, "Invalid identity")
        email = claims.get("email", "") if claims.get("email_verified") is True else ""
        session = ws.login(claims["iss"], claims["sub"], email)
        response = RedirectResponse(origin + "/", status_code=303)
        response.set_cookie(
            "mlab_session",
            session,
            max_age=28800,
            httponly=True,
            secure=True,
            samesite="lax",
        )
        return response

    @app.post("/auth/logout")
    def logout(request: Request):
        ws.logout(request.cookies.get("mlab_session", ""))
        response = JSONResponse({"signed_out": True})
        response.delete_cookie("mlab_session")
        return response

    @app.get("/workspace")
    def workspace(request: Request):
        if not request.cookies.get("mlab_session"):
            return {"authenticated": False, "login_available": bool(oidc)}
        try:
            user = person(request)
        except HTTPException:
            response = JSONResponse(
                {"authenticated": False, "login_available": bool(oidc)}
            )
            response.delete_cookie("mlab_session")
            return response
        return {
            "authenticated": True,
            "email": user["email"],
            "teams": ws.teams(user["id"]),
        }

    @app.post("/workspace/teams", status_code=201)
    def provision(request: Request, payload: Provision):
        user = person(request)
        result = ws.provision(
            user["id"], payload.name, str(payload.request_id), payload.org_id
        )
        request.state.auth_ctx = AuthContext(
            result["team_id"], user["id"], "admin", "session"
        )
        return result

    @app.get("/workspace/members")
    def members(request: Request):
        ctx, _ = resolve_admin(request)
        with store._conn() as c:
            pending = store._fetchall(
                c,
                "SELECT id,email,role,expires FROM invitations WHERE team_id=? AND revoked=0 AND accepted_by IS NULL ORDER BY email",
                (ctx.tenant_id,),
            )
        return {"members": ws.members(ctx.tenant_id), "invitations": pending}

    @app.put("/workspace/members/{user_id}")
    def update_member(user_id: str, payload: MemberRole, request: Request):
        ctx, _ = resolve_admin(request)
        ws.change_member(ctx.tenant_id, user_id, payload.role)
        return {"role": payload.role}

    @app.delete("/workspace/members/{user_id}")
    def remove_member(user_id: str, request: Request):
        ctx, _ = resolve_admin(request)
        ws.change_member(ctx.tenant_id, user_id, None)
        return {"removed": True}

    @app.post("/workspace/invitations", status_code=201)
    def invite(payload: Invite, request: Request):
        ctx, _ = resolve_admin(request)
        return ws.invite(ctx.tenant_id, payload.email, payload.role, settings)

    @app.delete("/workspace/invitations/{invite_id}")
    def revoke(invite_id: str, request: Request):
        ctx, _ = resolve_admin(request)
        with store.write_transaction() as c:
            if not store._execute(
                c,
                "UPDATE invitations SET revoked=1 WHERE id=? AND team_id=? AND accepted_by IS NULL",
                (invite_id, ctx.tenant_id),
            ):
                raise HTTPException(404, "Invitation not found")
        return {"revoked": True}

    @app.post("/workspace/accept")
    def accept(payload: Acceptance, request: Request):
        user = person(request)
        result = ws.accept(payload.token, user)
        request.state.auth_ctx = AuthContext(
            result["team_id"], user["id"], result["role"], "session"
        )
        return result

    @app.post("/jobs/{job_id}/{action}")
    def job_action(request: Request, job_id: str, action: Literal["retry", "cancel"]):
        ctx, _ = resolve(request, "editor")
        return {"status": store.transition_job(ctx.tenant_id, job_id, action)}

    @app.put("/workspace/job-limit")
    def job_limit(payload: JobLimit, request: Request):
        ctx, _ = resolve_admin(request)
        if ctx.auth_method != "admin_secret":
            raise HTTPException(403, "Platform operator required")
        with store.write_transaction() as c:
            store._execute(
                c,
                "UPDATE teams SET job_limit=? WHERE id=?",
                (payload.limit, ctx.tenant_id),
            )
        return {"job_limit": payload.limit}

    @app.put("/workspace/storage-limit")
    def storage_limit(payload: StorageLimit, request: Request):
        ctx, _ = resolve_admin(request)
        if ctx.auth_method != "admin_secret":
            raise HTTPException(403, "Platform operator required")
        with store.write_transaction() as c:
            store._execute(
                c,
                "UPDATE teams SET max_source_bytes=? WHERE id=?",
                (payload.bytes, ctx.tenant_id),
            )
        return {"max_source_bytes": payload.bytes}

    @app.get("/workspace/usage")
    def usage(request: Request):
        ctx, svc = resolve_admin(request)
        with store._conn() as c:
            result = store._fetchone(
                c,
                """SELECT max_documents,max_memories,max_source_bytes,job_limit,
                (SELECT count(*) FROM jobs WHERE tenant_id=t.id AND status IN ('running','cancelling')) AS running
                FROM tenants t JOIN teams g ON g.id=t.id WHERE t.id=?""",
                (ctx.tenant_id,),
            )
        root = svc.store.root
        return {
            **result,
            "documents": sum(1 for _ in root.glob("documents/*/*/metadata.json")),
            "memories": sum(1 for _ in root.glob("memory/records/*.json")),
            "source_bytes": svc.store.source_bytes(),
            "as_of": utc_now_iso(),
        }
