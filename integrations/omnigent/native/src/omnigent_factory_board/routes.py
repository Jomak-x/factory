"""An authenticated, finite Factory board transport for the Omnigent host."""
import asyncio
import json
import os
import re
from dataclasses import dataclass
from ipaddress import ip_address
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

ORBIT_LABEL = "factory_chat_mode"

MAX_REQUEST = 64 * 1024
MAX_RESPONSE = 2 * 1024 * 1024
CHAT_ID = re.compile(r"(?:[0-9a-f]{32}|conv_[a-zA-Z0-9_-]{1,175})")
PLAN_FIELDS = {
    "title": "Use nonempty text of up to 100 characters for plan.title.",
    "goal": "Use nonempty text of up to 4000 characters for plan.goal.",
    "tasks": "Use a list of 1–30 task objects for plan.tasks.",
}
TASK_FIELDS = {
    "key": "Use a task key starting with a lowercase letter, with up to 32 lowercase letters, digits or hyphens.",
    "title": "Use nonempty text of up to 100 characters for each task title.",
    "description": "Use nonempty text of up to 4000 characters for each task description.",
    "depends": "Use a list of up to 12 earlier task keys for depends.",
    "write_paths": "Use a list of up to 16 literal repository-relative file or directory paths for write_paths.",
}
ORBIT_PLAN_FIELDS = {
    "project_id": "Use the draft ID returned by Plan for project_id.",
    "revision": "Use a positive integer for revision and pair it with the current draft's project_id.",
    "request_id": "Use 16–48 lowercase hexadecimal characters or hyphens for a new draft's request_id.",
    "stack": "Use a boolean for stack when creating a draft.",
    "mayhem": "Use a boolean for mayhem with a non-stacked milestone plan.",
    "view": "Use the drafts view when saving a plan.",
}
ORBIT_PLAN_SHAPE = (
    "Use plan with title, goal and tasks. For edits, provide project_id and the current revision together. "
    "Use stack or request_id only when creating a draft."
)
ORBIT_ACCOUNT_POOL_RECOVERY = (
    "The saved account pool no longer meets Factory's Send off routing policy. "
    "Ask the Factory operator to restore compatible routing, or create a new plan under the current policy."
)
# Match exact controller diagnostics and render only fixed messages at the bridge.
ORBIT_PLAN_REJECTIONS = {
    (422, "Use literal repository-relative file or directory paths"):
        "Use literal repository-relative file or directory paths for write_paths. Remove traversal, .git and glob patterns.",
    (422, "The plan must contain between one task and the project task limit"):
        "Use at least one task and keep the plan within the project task limit.",
    (422, "Use unique task keys and list each dependency before its child task"):
        "Use unique task keys and list each dependency before its child task.",
    (422, "Use a single task or enable stacked PRs"):
        "Use one task or create a draft with stack enabled.",
    (422, "The demo supports the totals, names, and tags tasks"):
        "For the demo, use only the totals, names or tags task keys.",
    (422, "Choose only configured included Codex accounts for this plan"):
        "A saved Codex account is no longer available. Ask the Factory operator to restore access "
        "before retrying, or create a new plan using configured included Codex accounts.",
    (422, "Select accounts that cover build, review, and repair under the routing policy"): ORBIT_ACCOUNT_POOL_RECOVERY,
    (422, "Select only accounts allowed by the Send off policy"): ORBIT_ACCOUNT_POOL_RECOVERY,
    (422, "Select at least one distinct Send off account"): ORBIT_ACCOUNT_POOL_RECOVERY,
    (409, "The draft changed. Reload it before saving your revision."):
        "Reload the latest draft, reapply only your intended changes, and retry with the revision you loaded.",
    (409, "The Send off policy changed. Save the plan again."):
        "The Send off policy changed. Save the plan again.",
    (409, "This plan was sent. Start a follow-up to revise it."):
        "This plan was sent. Start a follow-up to revise it.",
    (409, "This request ID already belongs to an existing plan. Reload or start a new draft."):
        "Reload the draft or use a fresh request_id to create a new draft.",
    (409, "This request belonged to a deleted plan. Start a new draft."):
        "Create a new draft with a fresh request_id.",
    (409, "Stage Mayhem milestones in an owned chat with Mayhem selected"):
        "Select Mayhem mode in this chat and save the plan again.",
    (409, "Revise Mayhem milestones from Mayhem mode"):
        "Select Mayhem mode in this chat and retry the revision.",
    (409, "Create a separate Mayhem milestone plan"):
        "Create a separate Mayhem milestone plan.",
}


def orbit_plan_error(status, detail):
    if status == 404:
        return "Factory planning is unavailable for this draft."
    if isinstance(detail, str):
        return ORBIT_PLAN_REJECTIONS.get((status, detail), "Factory API rejected this request")
    if status == 422 and isinstance(detail, list) and detail and isinstance(detail[0], dict):
        error = detail[0]
        loc = error.get("loc")
        extra = error.get("type") == "extra_forbidden"
        match loc:
            case ["body", "plan", "tasks", int(), str() as field, *_]:
                if extra:
                    return "Use only key, title, description, depends and write_paths in a task."
                return TASK_FIELDS.get(field, PLAN_FIELDS["tasks"])
            case ["body", "plan", "tasks", *_] if not extra:
                return PLAN_FIELDS["tasks"]
            case ["body", "plan", str() as field, *_] if not extra:
                return PLAN_FIELDS.get(field, "Use title, goal and tasks in the plan object.")
            case ["body", "plan", *_]:
                return "Use only title, goal and tasks in the plan object."
            case ["body", str()] if extra:
                return "Remove unsupported top-level fields. " + ORBIT_PLAN_SHAPE
            case ["body", str() as field, *_] if not extra:
                return ORBIT_PLAN_FIELDS.get(field, ORBIT_PLAN_SHAPE)
            case ["body", *_]:
                return ORBIT_PLAN_SHAPE
    return "Factory API rejected this request"


Operation = Literal[
    "state", "metrics", "suggest", "createProject", "editPlan", "projectAction", "getPolicies", "savePolicy",
    "getCodexCreditSetting", "saveCodexCreditSetting",
    "registerPolicySkill", "getPolicySkill", "intake", "getRun", "runAction", "getDraft", "replay", "proposal",
]
ID = Annotated[str, Field(pattern=r"^[0-9a-f]{12}$")]
TARGETS = {
    "state": ("GET", "/api/state"),
    "metrics": ("GET", "/api/metrics"),
    "getPolicies": ("GET", "/api/policies"),
    "savePolicy": ("PATCH", "/api/policies"),
    "getCodexCreditSetting": ("GET", "/api/settings/codex-credits"),
    "saveCodexCreditSetting": ("PATCH", "/api/settings/codex-credits"),
    "registerPolicySkill": ("POST", "/api/policies/skills"),
    "getPolicySkill": ("POST", "/api/policies/skill-details"),
    "suggest": ("POST", "/api/plan/suggest"),
    "createProject": ("POST", "/api/projects"),
    "editPlan": ("PATCH", "/api/projects/{id}/plan"),
    "projectAction": ("POST", "/api/projects/{id}/action"),
    "intake": ("POST", "/api/projects/{id}/intake"),
    "getRun": ("GET", "/api/runs/{id}"),
    "runAction": ("POST", "/api/runs/{id}/action"),
    "getDraft": ("GET", "/api/drafts/{id}"),
    "replay": ("POST", "/api/replay"),
    "proposal": ("POST", "/api/replays/{id}/proposal"),
}


class Envelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Operation
    id: ID | None = None
    body: dict[str, Any] | None = None

    def target(self):
        method, path = TARGETS[self.operation]
        if ("{id}" in path) != (self.id is not None):
            raise HTTPException(422, "This operation has an invalid resource ID")
        if method == "GET" and self.body is not None:
            raise HTTPException(422, "This operation does not accept a body")
        return method, path.replace("{id}", self.id or "")


@dataclass(frozen=True, repr=False)
class Settings:
    owner: str
    public_origin: str
    factory_origin: str
    factory_username: str
    factory_password: str

    @classmethod
    def from_environ(cls):
        required = {
            "owner": "OMNIGENT_FACTORY_OWNER",
            "public_origin": "OMNIGENT_FACTORY_PUBLIC_ORIGIN",
            "factory_origin": "OMNIGENT_FACTORY_API_ORIGIN",
            "factory_username": "OMNIGENT_FACTORY_API_USER",
            "factory_password": "OMNIGENT_FACTORY_API_PASSWORD",
        }
        values = {key: os.environ.get(name, "") for key, name in required.items()}
        if not any(values.values()):
            return None
        if not all(values.values()):
            raise ValueError("Set every OMNIGENT_FACTORY_* board setting")
        settings = cls(**values)
        settings.validate()
        return settings

    def validate(self):
        if not self.owner.strip() or self.owner == "local":
            raise ValueError("Factory board needs an explicit authenticated Omnigent owner")
        if len(self.factory_password) < 20:
            raise ValueError("Factory board needs a distinct Factory API password")
        _check_origin(self.factory_origin, loopback=True)
        _check_origin(self.public_origin, loopback=False)


def _check_origin(origin, *, loopback):
    parsed = urlsplit(origin)
    if (
        not parsed.hostname or parsed.scheme not in {"http", "https"}
        or parsed.username is not None or parsed.password is not None
        or parsed.path or parsed.query or parsed.fragment
        or origin != f"{parsed.scheme}://{parsed.netloc}"
    ):
        raise ValueError("Factory board origins must have a scheme and host only")
    try:
        local = ip_address(parsed.hostname).is_loopback
    except ValueError:
        local = False
    if loopback and (not local or parsed.port is None):
        raise ValueError("Factory API must be a fixed loopback address and port")
    if (not loopback and not local) and parsed.scheme != "https":
        raise ValueError("Omnigent Factory board requires HTTPS outside loopback")


async def _read_json(request):
    if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
        raise HTTPException(415, "Send a JSON board request")
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > MAX_REQUEST:
            raise HTTPException(413, "Factory board request is too large")
    return raw


def create_board_router(settings, auth_provider, *, transport=None, owns_chat=None, owns_orbit=None, chat_info=None,
                        runner_origin=None, chat_project=None, list_projects=None):
    """Bind a route to the real Omnigent auth provider configured by the host."""
    if auth_provider is None:
        raise ValueError("Factory board requires Omnigent authentication")
    settings.validate()
    router = APIRouter()

    def factory_actor(request):
        actor = auth_provider.get_user_id(request)
        if actor is None:
            raise HTTPException(401, "Sign in to Omnigent to open Factory")
        if actor != settings.owner:
            raise HTTPException(403, "Your Omnigent account cannot use this Factory board")
        return actor

    def require_actor(request, header):
        actor = factory_actor(request)
        if (
            request.headers.get("origin") != settings.public_origin
            or request.headers.get(header) != "1"
        ):
            raise HTTPException(403, "Factory board requires a same-origin Omnigent request")
        return actor

    def owned_sources(data, actor):
        if owns_chat is None:
            return []
        candidates = [project.get("source_session") for project in data.get("projects", [])]
        candidates.extend(data.get("source_chats", []))
        sources = dict.fromkeys(source for source in candidates if isinstance(source, str) and CHAT_ID.fullmatch(source))
        return [source for source in sources if owns_chat(actor, source)]

    async def forward(method, path, body=None, *, timeout=12, actor=None, policy_scope=None, orbit_plan=False):
        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        if actor is not None:
            headers["X-Factory-Actor"] = actor
        if policy_scope is not None:
            headers["X-Factory-Policy-Scope"] = policy_scope
        try:
            async with httpx.AsyncClient(
                base_url=settings.factory_origin,
                auth=httpx.BasicAuth(settings.factory_username, settings.factory_password),
                transport=transport,
                trust_env=False,
                follow_redirects=False,
                timeout=httpx.Timeout(timeout, connect=2.0),
                headers=headers,
            ) as client:
                kwargs = {"json": body if body is not None else {}} if method != "GET" else {}
                async with client.stream(method, path, **kwargs) as response:
                    if response.status_code in {401, 403} or response.is_redirect:
                        raise HTTPException(502, "Factory API rejected the configured bridge")
                    if response.status_code >= 500:
                        raise HTTPException(502, "Factory API could not process this operation")
                    if response.headers.get("content-type", "").split(";", 1)[0] != "application/json":
                        raise HTTPException(502, "Factory API returned a non-JSON response")
                    if response.headers.get("content-encoding", "identity") != "identity":
                        raise HTTPException(502, "Factory API returned an unexpected response encoding")
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > MAX_RESPONSE:
                            raise HTTPException(502, "Factory board response is too large")
                    status = response.status_code
        except httpx.TimeoutException as exc:
            raise HTTPException(504, "Factory API did not finish before the bridge timeout") from exc
        except httpx.RequestError as exc:
            raise HTTPException(502, "Factory API is unavailable") from exc
        try:
            data = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(502, "Factory API returned malformed JSON") from exc
        if status >= 400:
            detail = data.get("detail") if isinstance(data, dict) else None
            if orbit_plan:
                raise HTTPException(status, orbit_plan_error(status, detail))
            if isinstance(detail, str) and status in {404, 409, 422}:
                raise HTTPException(status, detail[:512])
            raise HTTPException(status, "Factory API rejected this request")
        if path == "/api/state" and actor is not None and isinstance(data, dict):
            sources = await asyncio.to_thread(owned_sources, data, actor)
            data["source_chats"] = sources
            if chat_info is not None:
                def source_info():
                    return {source: info for source in sources if (info := chat_info(actor, source))}
                data["source_chat_info"] = await asyncio.to_thread(source_info)
        if path in {"/api/policies", "/api/policies/skills"} and actor is not None and isinstance(data, dict):
            projects = await asyncio.to_thread(list_projects, actor) if list_projects else []
            allowed = {"native:" + project["id"] for project in projects}
            data["native_projects"] = projects
            data["overrides"] = {key: value for key, value in data["overrides"].items()
                                 if key.startswith("plan:") or key in allowed}
        return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})

    @router.post("/extensions/factory-board", include_in_schema=False)
    async def factory_board(request: Request):
        actor = require_actor(request, "x-omnigent-factory-board")
        try:
            envelope = Envelope.model_validate_json(await _read_json(request))
        except ValidationError as exc:
            raise HTTPException(422, "Invalid Factory board operation") from exc
        method, path = envelope.target()
        if envelope.operation == "savePolicy":
            scope = (envelope.body or {}).get("scope")
            if isinstance(scope, str) and scope.startswith("native:"):
                projects = await asyncio.to_thread(list_projects, actor) if list_projects else []
                if not any(project["id"] == scope[7:] for project in projects):
                    raise HTTPException(404, "This Omnigent project is unavailable")
        timeout = 300.0 if envelope.operation in {"suggest", "replay"} else 12.0
        return await forward(method, path, envelope.body, timeout=timeout,
                             actor=actor if envelope.operation in {"state", "getPolicies", "savePolicy", "registerPolicySkill"} else None)

    async def chat_policy_scope(chat_id):
        project_id = await asyncio.to_thread(chat_project, chat_id) if chat_project else None
        if project_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", project_id):
            raise HTTPException(409, "Unsupported Omnigent project identity")
        return f"native:{project_id}" if project_id else None

    async def chat_request(request, chat_id, *, board=False):
        actor = require_actor(request, "x-omnigent-factory-chat")
        if not CHAT_ID.fullmatch(chat_id) or not await asyncio.to_thread(owns_chat, actor, chat_id):
            raise HTTPException(404, "Factory is unavailable for this chat")
        try:
            body = json.loads(await _read_json(request))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(422, "Invalid Factory chat request") from exc
        if not isinstance(body, dict):
            raise HTTPException(422, "Invalid Factory chat request")
        action = body.get("action")
        if action in ("delete_draft", "orbit_mode", "start_mayhem", "collect_learning", "stage_learning", "save_learning") and (
            board or owns_orbit is None or not await asyncio.to_thread(owns_orbit, actor, chat_id)
        ):
            raise HTTPException(404, "This session is not an owned Orbit chat")
        suffix = "/board" if board else ""
        timeout = 45 if action in ("stage", "follow_up", "stage_task", "collect_learning", "stage_learning", "save_learning") else 12
        if action in ("account_resume", "account_resume_review"):
            timeout = 150
        if action in ("approve_merge", "retry_publication"):
            timeout = 120
        if body.get("action") == "delete_sendoff":
            timeout = 95
        return await forward("POST", f"/api/factory-chat/{chat_id}{suffix}", body, timeout=timeout, actor=actor,
                             policy_scope=await chat_policy_scope(chat_id))

    if owns_orbit is not None:
        @router.post("/extensions/factory-orbit/{chat_id}/draft", include_in_schema=False)
        async def factory_orbit_draft(request: Request, chat_id: str):
            actor = factory_actor(request)
            origin = request.headers.get("origin")
            if (request.headers.get("x-omnigent-factory-orbit") != "1"
                    or origin not in (None, settings.public_origin, runner_origin)):
                raise HTTPException(403, "Orbit drafts require an authorized Omnigent request")
            if not CHAT_ID.fullmatch(chat_id) or not await asyncio.to_thread(owns_orbit, actor, chat_id):
                raise HTTPException(404, "This session is not an owned Orbit chat")
            try:
                body = json.loads(await _read_json(request))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HTTPException(422, "Invalid Orbit draft request") from exc
            if not isinstance(body, dict):
                raise HTTPException(422, "Invalid Orbit draft request")
            return await forward("POST", f"/api/factory-chat/{chat_id}/orbit-draft", body, timeout=45,
                                 policy_scope=await chat_policy_scope(chat_id),
                                 orbit_plan="plan" in body or ("learning" not in body and body.get("view") != "control"))

    if owns_chat is not None:
        @router.post("/extensions/factory-chat/{chat_id}", include_in_schema=False)
        async def factory_chat(request: Request, chat_id: str):
            return await chat_request(request, chat_id)

        @router.post("/extensions/factory-chat/{chat_id}/board", include_in_schema=False)
        async def factory_chat_board(request: Request, chat_id: str):
            return await chat_request(request, chat_id, board=True)

    return router


def enabled_board_router(auth_provider, permission_store, conversation_store, project_store=None):
    settings = Settings.from_environ()
    if settings is None:
        return None
    from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
    from omnigent.server.routes._auth_helpers import is_session_owner

    def owned_chat(actor, chat_id):
        if permission_store is None:
            return None
        conversation = conversation_store.get_conversation(chat_id)
        if conversation is not None and is_session_owner(
            actor, conversation, auth_provider=auth_provider, permission_store=permission_store
        ):
            return conversation
        return None

    def owns_chat(actor, chat_id):
        return owned_chat(actor, chat_id) is not None

    def owns_orbit(actor, chat_id):
        conversation = owned_chat(actor, chat_id)
        return (conversation is not None and conversation.parent_conversation_id is None
                and (conversation.labels or {}).get(ORBIT_LABEL) == "orbit")

    def chat_info(actor, chat_id):
        conversation = owned_chat(actor, chat_id)
        if conversation is None:
            return None
        labels = conversation.labels or {}
        return {"title": (conversation.title or "")[:200], "project_id": conversation.project_id,
                "project_name": labels.get("omni_project"), "orbit": labels.get(ORBIT_LABEL) == "orbit"}

    def chat_project(chat_id):
        conversation = conversation_store.get_conversation(chat_id)
        if conversation is None:
            raise HTTPException(404, "This chat is unavailable")
        return conversation.project_id

    def list_projects(actor):
        return [{"id": project.id, "name": project.name} for project in project_store.list(user_id=actor)]

    return create_board_router(settings, auth_provider, owns_chat=owns_chat, owns_orbit=owns_orbit,
                               chat_info=chat_info, runner_origin=OMNIGENT_INTERNAL_WS_ORIGIN,
                               chat_project=chat_project, list_projects=list_projects if project_store is not None else None)
