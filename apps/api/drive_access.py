"""Binds the caller to each request, serves sharing, activity and citations (docs/drive.md), and trims
the records that are not files but name them: jobs, web sources, experiment reports and the action log.
"""

from collections.abc import Callable
from typing import Any, Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from memory_lab.core.models import (
    AccessPolicy,
    BenchmarkDataset,
    Chunk,
    ExperimentReport,
    SpaceSettings,
)
from memory_lab.documents.web.sources import WebSource, WebSourceStore
from memory_lab.drive import access, activity
from memory_lab.drive.access import person
from memory_lab.drive.derived import share_derived
from memory_lab.drive.models import Conflict
from memory_lab.drive.service import View
from memory_lab.drive.transcribe import transcript_id
from memory_lab.drive.translate import is_translation
from memory_lab.enterprise.auth import AuthContext
from memory_lab.enterprise.store import EnterpriseStore
from memory_lab.enterprise.tenant_registry import TenantServices
from memory_lab.enterprise.web_sources import require_source_change

Kind = Literal["files", "folders", "spaces"]
MAX_PEOPLE = 200
MAX_PRINCIPAL = 500


class PolicyBody(BaseModel):
    """``AccessPolicy`` as sent by a client: unknown fields are refused, a typo must not open a file."""

    model_config = ConfigDict(extra="forbid")

    everyone: Literal["edit", "view", "none"]
    people: dict[str, Literal["edit", "view"]] = Field(default_factory=dict, max_length=MAX_PEOPLE)

    @field_validator("people")
    @classmethod
    def _principals(cls, people: dict) -> dict:
        if any(not principal.strip() or len(principal) > MAX_PRINCIPAL for principal in people):
            raise ValueError("principal must be a non-empty string")
        return people


class SharingUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access: PolicyBody | None  # required: null resets to inherited


def bind(request: Request, ctx: AuthContext, services: TenantServices, ent_store: EnterpriseStore, *, edit: bool) -> None:
    """Restrict the request to what the caller may see, and check the items its path names.

    ``edit`` = the route changes things (it needs more than the viewer role).
    """
    request_id = request.state.request_id

    def write(action: str, resource: str, metadata: dict[str, Any]) -> None:
        ent_store.record_audit(
            tenant_id=ctx.tenant_id, actor=ctx.actor, role=ctx.role, action=action, resource=resource,
            status_code=200, request_id=request_id, metadata=metadata,
        )

    access.bind(services.store, ctx.actor, ctx.role)
    activity.bind(write)
    access.current(services.store).guard(request.path_params, edit=edit)


def unbind() -> None:
    access.unbind()
    activity.unbind()


# --- Records that name files ---


def shown_job(svc: TenantServices, job: dict[str, Any]) -> dict[str, Any] | None:
    """None when the job is about a file or web source the caller may not see."""
    caller = access.current(svc.store)
    if caller.full:
        return job
    if job.get("job_type") == "faces":  # who is grouped and when is for administrators
        return None
    payload = job.get("payload") or {}
    if document_id := payload.get("document_id"):
        if not caller.can_view(document_id):
            return None
        result_id = (job.get("result") or {}).get("document_id")
        return job if not result_id or caller.can_view(result_id) else {**job, "result": None}
    if source_id := payload.get("source_id"):
        source = WebSourceStore(svc.store).find(source_id)
        if source is None:  # its errors and counts may name pages nobody can check any more
            return {**job, "result": None, "error": None}
        if shown_source(svc, source) is None:
            return None
        if _hidden_pages(svc, source):
            return {**job, "result": None, "error": None}
    return job


def shown_jobs(svc: TenantServices, jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [shown for job in jobs if (shown := shown_job(svc, job))]


def _hidden_pages(svc: TenantServices, source: WebSource) -> set[str]:
    hidden = access.current(svc.store).hidden
    return {url for url, page in source.pages.items() if page.document_id in hidden}


def shown_source(svc: TenantServices, source: WebSource, *, pages: bool = True) -> dict[str, Any] | None:
    """The source without the pages the caller may not see; None when that leaves nothing to show."""
    caller = access.current(svc.store)
    if caller.full:
        return source.public(pages=pages)
    hidden = _hidden_pages(svc, source)
    visible = {url: page for url, page in source.pages.items() if url not in hidden}
    if source.root_url in hidden:
        return None
    if not visible and (source.pages or caller.space_level(source.bank_id) is None):
        return None
    if hidden:  # the crawl error can quote the address of any page
        source = source.model_copy(update={"pages": visible, "error": None})
    return source.public(pages=pages)


def shown_sources(svc: TenantServices, sources: list[WebSource]) -> list[dict[str, Any]]:
    return [shown for source in sources if (shown := shown_source(svc, source, pages=False))]


def get_source(svc: TenantServices, source_id: str) -> dict[str, Any]:
    shown = shown_source(svc, WebSourceStore(svc.store).get(source_id))
    if shown is None:
        raise FileNotFoundError(f"Source not found: {source_id}")
    return shown


def require_source(svc: TenantServices, source_id: str) -> None:
    """Before a source is refreshed, changed or deleted: it must be visible and all its files editable."""
    if access.current(svc.store).full:
        return
    get_source(svc, source_id)
    source = WebSourceStore(svc.store).get(source_id)
    require_source_change(svc.store, source.bank_id, source)


def _hidden_run(svc: TenantServices, run_id: str) -> bool:
    try:
        access.current(svc.store).require_run(run_id)
    except (FileNotFoundError, ValueError):
        return True
    return False


def _redacted_config(svc: TenantServices, config: dict[str, Any]) -> dict[str, Any]:
    caller = access.current(svc.store)
    document_id, run_id = config.get("document_id"), config.get("pipeline_run_id")
    if (document_id and document_id in caller.hidden) or (run_id and _hidden_run(svc, run_id)):
        return {**config, "document_id": None, "version": None, "pipeline_run_id": None}
    return config


def _visible_chunks(svc: TenantServices, chunk_ids: list[str]) -> set[str]:
    return {chunk.id for chunk in svc.pipeline.sparse_index.get_many(chunk_ids, svc.pipeline.namespace)}


def shown_report(svc: TenantServices, report: ExperimentReport) -> ExperimentReport:
    """A report keeps what its runner found; another reader only sees the chunks they may see."""
    if not access.current(svc.store).hidden or report.target != "documents":
        return report
    visible = _visible_chunks(svc, [i for case in report.case_results for i in case.retrieved_ids])
    cases = [
        case.model_copy(update={"retrieved_ids": [i for i in case.retrieved_ids if i in visible]})
        for case in report.case_results
    ]
    config = _redacted_config(svc, report.config_snapshot)
    return report.model_copy(update={"case_results": cases, "config_snapshot": config})


def shown_comparison(svc: TenantServices, comparison: dict[str, Any]) -> dict[str, Any]:
    rows = [
        {**row, "config_snapshot": _redacted_config(svc, row["config_snapshot"])} for row in comparison["reports"]
    ]
    return {**comparison, "reports": rows}


def shown_dataset(svc: TenantServices, dataset: BenchmarkDataset) -> BenchmarkDataset:
    hidden = access.current(svc.store).hidden
    if not hidden:
        return dataset
    visible = _visible_chunks(svc, [i for case in dataset.cases for i in case.relevant_chunk_ids])
    cases = [
        case.model_copy(update={
            "relevant_document_ids": [i for i in case.relevant_document_ids if i not in hidden],
            "relevant_chunk_ids": [i for i in case.relevant_chunk_ids if i in visible],
        })
        for case in dataset.cases
    ]
    return dataset.model_copy(update={"cases": cases})


# --- Citations ---


def cite(chunk: Chunk | dict[str, Any], heading: str, chunk_index: int | None) -> dict[str, Any]:
    data = chunk if isinstance(chunk, dict) else chunk.model_dump(include={"id", "document_id"})
    return {
        "document_id": data["document_id"], "chunk_id": data["id"],
        "chunk_index": chunk_index, "heading": heading,
    }


# --- Sharing ---


def _members(ent_store: EnterpriseStore, ctx: AuthContext) -> dict[str, dict[str, str]]:
    """The tenant's active API keys and the caller, by principal."""
    members = {}
    for key in ent_store.list_api_keys(tenant_id=ctx.tenant_id):
        if not int(key["revoked"]):
            principal = f"key:{key['id']}:{key['name']}"
            members[principal] = {"principal": principal, "name": key["name"], "role": key["role"]}
    members.setdefault(ctx.actor, {**person(ctx.actor), "role": ctx.role})
    return members


def _named(members: dict[str, dict[str, str]], principal: str) -> dict[str, str]:
    return members.get(principal) or person(principal)


def _require_space_exists(svc: TenantServices, view: View, bank_id: str) -> None:
    if bank_id not in svc.drive._bank_ids(view):
        raise FileNotFoundError(f"Space not found: {bank_id}")
    view.access.require_space(bank_id)


def _target(svc: TenantServices, view: View, kind: Kind, target_id: str) -> dict[str, Any]:
    """What ``Sharing`` says about one file, folder or space."""
    if kind == "files":
        if target_id not in view.files:
            raise FileNotFoundError(f"File not found: {target_id}")
        versions, doc = view.documents[target_id], view.files[target_id][-1]
        return {
            "name": doc.filename, "file_count": 1, "owner": access.owner_of(versions), "access": doc.access,
            "rule": access.file_rule(versions, view.folders, view.spaces), "level": view.level(doc),
        }
    if kind == "folders":
        folder = view.folder(target_id)
        return {
            "name": folder.name, "file_count": sum(view.kinds_by_folder.get(folder.id, {}).values()),
            "owner": folder.created_by, "access": folder.access, "level": view.level(folder),
            "rule": access.folder_rule(folder.id, folder.bank_id, view.folders, view.spaces),
        }
    _require_space_exists(svc, view, target_id)
    space = svc.drive.space_view(target_id)
    settings = view.spaces.get(target_id)
    return {
        "name": space["name"], "file_count": space["file_count"], "owner": None,
        "access": settings.access if settings else None, "level": view.space_level(target_id),
        "rule": access.folder_rule(None, target_id, {}, view.spaces),
    }


def _inherited_from(svc: TenantServices, view: View, rule: access.Rule, kind: Kind, target_id: str) -> dict | None:
    """Where the policy comes from when it is not the item's own; a hidden place is not named."""
    if rule.source is None or rule.source == (kind, target_id):
        return None
    source_kind, source_id = rule.source
    if source_kind == "folders":
        folder = view.folders[source_id]
        return {"type": source_kind, "id": source_id, "name": folder.name} if view.visible(folder) else None
    if view.space_level(source_id) is None:
        return None
    return {"type": source_kind, "id": source_id, "name": svc.drive.space_view(source_id)["name"]}


def sharing(
    svc: TenantServices, ent_store: EnterpriseStore, ctx: AuthContext, kind: Kind, target_id: str
) -> dict[str, Any]:
    view = svc.drive.view()
    target = _target(svc, view, kind, target_id)
    members = _members(ent_store, ctx)
    rule, owner = target["rule"], target["owner"]
    return {
        "target": {"type": kind, "id": target_id, "name": target["name"], "file_count": target["file_count"]},
        "owner": _named(members, owner) if owner else None,
        "access": target["access"].model_dump() if target["access"] else None,
        "effective": rule.policy.model_dump(),
        "inherited_from": _inherited_from(svc, view, rule, kind, target_id),
        "people": [{**_named(members, p), "access": level} for p, level in rule.policy.people.items()],
        "member_count": len(members),
        "can_edit": ctx.role != "viewer" and target["level"] == "edit",
    }


def _refuse_lock_out(ctx: AuthContext, level: access.Level, owner: str | None) -> None:
    if level != "edit" and ctx.actor != owner:
        raise ValueError("Không thể tự bỏ quyền sửa của chính bạn")


def _share_file(svc: TenantServices, ctx: AuthContext, identity: str, policy: AccessPolicy | None) -> None:
    caller = access.current(svc.store)
    with svc.store.lock(identity):
        caller.require_file(identity, edit=True)
        svc.drive.resolve_file(identity)  # not in the trash
        if is_translation(svc.store, identity):
            raise Conflict("Bản dịch luôn dùng quyền của tệp gốc: hãy chia sẻ tệp gốc")
        versions = svc.store.versions(identity)
        changed = [doc.model_copy(update={"access": policy}) for doc in versions]
        _refuse_lock_out(ctx, caller.file_level(changed), access.owner_of(versions))
        for doc in changed:
            svc.store.save_document(doc, keep_order=True)
        share_derived(svc.store, identity, policy)  # a transcript or translation says what its source says
    activity.record("shared", identity, detail=_described(policy))


def _share_folder(svc: TenantServices, ctx: AuthContext, folder_id: str, policy: AccessPolicy | None) -> None:
    with svc.drive.records.lock(svc.drive.folder(folder_id).bank_id):
        view = svc.drive.view()
        view.access.require_folder(folder_id, edit=True)
        changed = view.folder(folder_id).model_copy(update={"access": policy})
        level = view.access.folder_level(changed, {**view.folders, folder_id: changed}, view.spaces)
        _refuse_lock_out(ctx, level, changed.created_by)
        svc.drive.records.save_folder(changed)


def _share_space(svc: TenantServices, ctx: AuthContext, bank_id: str, policy: AccessPolicy | None) -> None:
    with svc.drive.records.lock(bank_id):
        view = svc.drive.view()
        _require_space_exists(svc, view, bank_id)
        view.access.require_space(bank_id, edit=True)
        settings = view.spaces.get(bank_id) or SpaceSettings(bank_id=bank_id)
        changed = settings.model_copy(update={"access": policy})
        _refuse_lock_out(ctx, view.access.space_level(bank_id, {**view.spaces, bank_id: changed}), None)
        svc.drive.records.save_space(changed)


def _described(policy: AccessPolicy | None) -> str:
    if policy is None:
        return "Thừa hưởng quyền của nơi chứa"
    everyone = {"edit": "có thể sửa", "view": "chỉ xem", "none": "không có quyền"}[policy.everyone]
    return f"Mọi người: {everyone}; {len(policy.people)} người được chọn riêng"


SHARE = {"files": _share_file, "folders": _share_folder, "spaces": _share_space}


# --- Activity ---


def file_activity(svc: TenantServices, ent_store: EnterpriseStore, ctx: AuthContext, identity: str) -> list[dict]:
    view = svc.drive.view()
    if identity not in view.files:
        raise FileNotFoundError(f"File not found: {identity}")
    versions = view.documents[identity]
    bank_id = view.files[identity][-1].bank_id
    transcripts = []
    for doc in versions:
        found = view.files.get(transcript_id(doc))  # visible ones only
        if found:
            transcripts.append((doc.version, found[0]))

    def folder_name(folder_id: str | None) -> str:
        if folder_id is None:
            return svc.drive.space_view(bank_id)["name"]
        folder = view.folders.get(folder_id)
        return folder.name if folder and view.visible(folder) else ""

    runs = [run for run in svc.knowledge.run_manifests() if run.get("document_id") == identity]
    audit = ent_store.list_audit_logs(
        tenant_id=ctx.tenant_id, resource=activity.resource_of(identity),
        action_prefix=activity.AUDIT_PREFIX, limit=200,
    )
    return activity.history(versions, runs, audit, transcripts, folder_name)


def register(app: FastAPI, resolve: Callable, *, ent_store: EnterpriseStore) -> None:
    """``resolve(request, role)`` authenticates, binds the caller and returns ``(AuthContext, TenantServices)``."""

    @app.exception_handler(access.Forbidden)
    async def forbidden(_request, exc):
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    @app.get("/drive/members")
    def members(request: Request):
        ctx, _svc = resolve(request, "viewer")
        return sorted(_members(ent_store, ctx).values(), key=lambda m: (m["name"].casefold(), m["principal"]))

    def add_sharing_routes(kind: Kind, path: str, parameter: str) -> None:
        def read(request: Request):
            ctx, svc = resolve(request, "viewer")
            return sharing(svc, ent_store, ctx, kind, request.path_params[parameter])

        def write(request: Request, payload: SharingUpdate):
            ctx, svc = resolve(request, "editor")
            target_id = request.path_params[parameter]
            policy = AccessPolicy(**payload.access.model_dump()) if payload.access else None
            SHARE[kind](svc, ctx, target_id, policy)
            access.current(svc.store).invalidate()
            return sharing(svc, ent_store, ctx, kind, target_id)

        app.add_api_route(path, read, methods=["GET"], name=f"get_{kind}_access")
        app.add_api_route(path, write, methods=["PUT"], name=f"put_{kind}_access")

    add_sharing_routes("files", "/drive/files/{identity}/access", "identity")
    add_sharing_routes("folders", "/drive/folders/{folder_id}/access", "folder_id")
    add_sharing_routes("spaces", "/drive/spaces/{bank_id}/access", "bank_id")

    @app.get("/drive/files/{identity}/activity")
    def get_activity(request: Request, identity: str):
        ctx, svc = resolve(request, "viewer")
        return file_activity(svc, ent_store, ctx, identity)

    @app.get("/drive/files/{identity}/citations")
    def get_citations(request: Request, identity: str):
        ctx, svc = resolve(request, "viewer")
        svc.drive.resolve_file(identity)
        return activity.citations(svc.store, ctx.actor, identity)
