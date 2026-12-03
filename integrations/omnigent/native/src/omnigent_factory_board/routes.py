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

MAX_REQUEST = 64 * 1024
MAX_RESPONSE = 2 * 1024 * 1024
CHAT_ID = re.compile(r"(?:[0-9a-f]{32}|conv_[a-zA-Z0-9_-]{1,175})")
Operation = Literal[
    "state", "metrics", "suggest", "createProject", "editPlan", "projectAction",
    "intake", "getRun", "runAction", "getDraft", "replay", "proposal",
]
ID = Annotated[str, Field(pattern=r"^[0-9a-f]{12}$")]
TARGETS = {
    "state": ("GET", "/api/state"),
    "metrics": ("GET", "/api/metrics"),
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


def create_board_router(settings, auth_provider, *, transport=None, owns_chat=None):
    """Bind a route to the real Omnigent auth provider configured by the host."""
    if auth_provider is None:
        raise ValueError("Factory board requires Omnigent authentication")
    settings.validate()
    router = APIRouter()

    def require_actor(request, header):
        actor = auth_provider.get_user_id(request)
        if actor is None:
            raise HTTPException(401, "Sign in to Omnigent to open Factory")
        if actor != settings.owner:
            raise HTTPException(403, "Your Omnigent account cannot use this Factory board")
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

    async def forward(method, path, body=None, *, timeout=12, actor=None):
        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        if actor is not None:
            headers["X-Factory-Actor"] = actor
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
            if isinstance(detail, str) and status in {404, 409, 422}:
                raise HTTPException(status, detail[:512])
            raise HTTPException(status, "Factory API rejected this request")
        if path == "/api/state" and actor is not None and isinstance(data, dict):
            data["source_chats"] = await asyncio.to_thread(owned_sources, data, actor)
        return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})

    @router.post("/extensions/factory-board", include_in_schema=False)
    async def factory_board(request: Request):
        actor = require_actor(request, "x-omnigent-factory-board")
        try:
            envelope = Envelope.model_validate_json(await _read_json(request))
        except ValidationError as exc:
            raise HTTPException(422, "Invalid Factory board operation") from exc
        method, path = envelope.target()
        timeout = 300.0 if envelope.operation in {"suggest", "replay"} else 12.0
        return await forward(method, path, envelope.body, timeout=timeout,
                             actor=actor if envelope.operation == "state" else None)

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
        suffix = "/board" if board else ""
        timeout = 45 if body.get("action") in ("stage", "follow_up", "stage_task") else 12
        if body.get("action") == "account_resume":
            timeout = 150
        return await forward("POST", f"/api/factory-chat/{chat_id}{suffix}", body, timeout=timeout, actor=actor)

    if owns_chat is not None:
        @router.post("/extensions/factory-chat/{chat_id}", include_in_schema=False)
        async def factory_chat(request: Request, chat_id: str):
            return await chat_request(request, chat_id)

        @router.post("/extensions/factory-chat/{chat_id}/board", include_in_schema=False)
        async def factory_chat_board(request: Request, chat_id: str):
            return await chat_request(request, chat_id, board=True)

    return router


def enabled_board_router(auth_provider, permission_store, conversation_store):
    settings = Settings.from_environ()
    if settings is None:
        return None
    from omnigent.server.routes._auth_helpers import is_session_owner

    def owns_chat(actor, chat_id):
        if permission_store is None:
            return False
        conversation = conversation_store.get_conversation(chat_id)
        return conversation is not None and is_session_owner(
            actor, conversation, auth_provider=auth_provider, permission_store=permission_store
        )

    return create_board_router(settings, auth_provider, owns_chat=owns_chat)
