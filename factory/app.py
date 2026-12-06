"""Factory web application and single-worker service."""
import asyncio
import fcntl
import hmac
import json
import logging
import os
import re
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, model_validator

from .accounts import AccountRoutes
from .board_workflow import BoardWorkflow
from .chat import ChatFactory
from .collaboration import Collaboration
from .engine import SEND_OFF_OPTIONS, Conflict, Controller, plan_tasks
from .policies import PolicyEdit, Scope, SkillLookup, SkillRegistration
from .profiles import Profiles

MODE = Literal["plan", "pr", "auto"]
LOGGER = logging.getLogger(__name__)
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Goal = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
Key = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
NATIVE_CHAT_PATTERN = r"(?:[0-9a-f]{32}|conv_[a-zA-Z0-9_-]{1,175})"
ChatId = Annotated[str, StringConstraints(pattern=rf"^{NATIVE_CHAT_PATTERN}$")]
RecordId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{12}$")]
RequestId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f-]{16,48}$")]
LearningNote = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1200)]
LearningPaths = Annotated[list[str], Field(min_length=1, max_length=16)]
PullNumber = Annotated[int, Field(ge=1, le=2**53 - 1, strict=True)]


class Task(BaseModel):
    key: Key
    title: Title
    description: Goal
    depends: list[Key] = Field(default_factory=list, max_length=12)
    write_paths: list[str] | None = Field(None, max_length=16)


class Plan(BaseModel):
    title: Title
    goal: Goal


class Edit(Plan):
    tasks: list[Task] = Field(min_length=1, max_length=30)


class Project(Plan):
    mode: MODE
    stack: bool = False
    issue_intake: bool = False
    profile: Key = "default"
    model_account: Key | None = None
    model_accounts: list[Key] | None = None
    max_tasks: int = Field(6, ge=1, le=30)
    max_rounds: int = Field(3, ge=0, le=8)
    max_minutes: int = Field(30, ge=1, le=1440)
    tasks: list[Task] | None = Field(None, min_length=1, max_length=30)


class StagedProject(Project):
    source_session: str | None = Field(None, max_length=200)
    request_id: RequestId | None = None
    expected_base: str | None = Field(None, pattern=r"^[0-9a-f]{40}$")


class LearningSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pr_number: PullNumber
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    feedback_id: str = Field(pattern=r"^(?:review|inline):[1-9][0-9]{0,19}$")
    feedback_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    retrospective: StrictBool = False


class OrbitLearningDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: LearningNote
    write_paths: LearningPaths


class OrbitDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    view: Literal["drafts", "control"] = "drafts"
    recovery: Literal["handback"] | None = None
    attempt: int | None = Field(None, strict=True, ge=0)
    checkpoint_event_id: int | None = Field(None, strict=True, gt=0)
    workspace_sha: str | None = Field(None, pattern=r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
    mayhem: StrictBool = False
    plan: Edit | None = None
    project_id: RecordId | None = None
    run_id: RecordId | None = None
    after_event: int = Field(0, ge=0, le=2**53 - 1)
    revision: int | None = Field(None, ge=1)
    request_id: RequestId | None = None
    stack: bool = False
    learning: OrbitLearningDraft | None = None

    @model_validator(mode="after")
    def edit_target(self):
        recovery_fields = {"recovery", "attempt", "checkpoint_event_id", "workspace_sha"}
        if self.model_fields_set & recovery_fields:
            required = recovery_fields | {"view", "project_id", "run_id", "revision"}
            if self.view != "control" or self.model_fields_set != required or any(getattr(self, key) is None for key in required):
                raise ValueError("Use the exact recovery request from this Control run receipt")
            return self
        if "learning" in self.model_fields_set:
            if self.learning is None or not self.request_id or self.model_fields_set - {"learning", "request_id"}:
                raise ValueError("Create a learning draft with its feedback, edit paths and request ID")
            return self
        if self.view == "control" and self.model_fields_set - {"view", "project_id", "run_id", "after_event"}:
            raise ValueError("Control only reads Send off status")
        if self.model_fields_set & {"run_id", "after_event"} and not (
            self.view == "control" and self.project_id and self.run_id
        ):
            raise ValueError("Read run history in Control with both the Send off ID and run ID")
        if "mayhem" in self.model_fields_set and (self.plan is None or self.view != "drafts" or self.stack):
            raise ValueError("Mayhem saves an explicit non-stacked milestone plan")
        editing = self.plan is not None and self.project_id is not None
        if editing != (self.revision is not None):
            raise ValueError("Provide the draft ID and its current revision together when updating a plan")
        if (self.plan is None or self.project_id is not None) and self.model_fields_set & {"stack", "request_id"}:
            raise ValueError("Set stacking or a request ID only when creating a plan")
        return self


class SendOffModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    route: Key
    model: str = Field(min_length=1, max_length=124)


class CodexCreditSetting(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool


class ChatPlan(Project):
    mode: Literal["plan", "pr", "auto", "mayhem"]
    send_off_account: Key | None = None
    send_off_account_pool: list[Key] | None = Field(None, min_length=1, max_length=8)
    send_off_models: dict[Literal["builder", "reviewer", "repair"], SendOffModel] | None = None
    neon_cap_cents: int | None = Field(None, ge=1, strict=True)


class ProjectAction(BaseModel):
    action: Literal["approve", "pause", "resume", "renew", "stop"]
    revision: int | None = Field(None, ge=1)
    minutes: int | None = Field(None, ge=1, le=1440)
    only_if_expired: bool = False


class RunAction(BaseModel):
    action: Literal["takeover", "cancel", "retry", "merge", "sync", "reverify", "release", "publish", "approve_merge"]
    attempt: int | None = Field(None, ge=0, strict=True)

    candidate_sha: str | None = Field(None, pattern=r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")

    @model_validator(mode="after")
    def attempt_shape(self):
        if self.action == "retry":
            if (self.attempt is None) != (self.candidate_sha is None):
                raise ValueError("Provide both the saved attempt and candidate when retrying a draft lookup")
            return self
        if (self.action == "release") != (self.attempt is not None):
            raise ValueError("Provide the current attempt only when releasing the repository")
        return self


class Intake(BaseModel):
    source: Title
    task: Task


class Replay(BaseModel):
    run_id: Annotated[str | None, Field(pattern=r"^[0-9a-f]{12}$")] = None


class ChatAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["state", "stage", "delete_draft", "delete_sendoff", "queue", "send", "follow_up", "pause", "resume",
                    "takeover", "sync", "reverify", "release", "stop", "cancel_queue", "renew",
                    "account_resume", "account_resume_review", "answer", "intake", "publish_as_user", "approve_merge",
                    "start_mayhem", "orbit_mode", "retry_claim", "retry_publication", "collect_learning", "stage_learning",
                    "save_learning"]
    mode: Literal["plan", "control", "mayhem"] | None = None
    plan: ChatPlan | None = None
    intake: Intake | None = None
    project_id: RecordId | None = None
    run_id: RecordId | None = None
    revision: int | None = Field(None, ge=1)
    attempt: int | None = Field(None, ge=0, strict=True)
    request_id: RequestId | None = None
    route_id: Key | None = None
    previous_cap_cents: int | None = Field(None, gt=0, strict=True)
    approved_cap_cents: int | None = Field(None, gt=0, strict=True)
    checkpoint_event_id: int | None = Field(None, gt=0, strict=True)
    model: str | None = Field(None, min_length=1, max_length=124)
    minutes: int | None = Field(None, ge=1, le=1440)
    only_if_expired: bool = False
    question_id: RecordId | None = None
    answer: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2500)] | None = None
    candidate_sha: str | None = Field(None, pattern=r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
    pr_number: PullNumber | None = None
    retrospective: StrictBool = False
    learning_note: LearningNote | None = None
    learning_source: LearningSource | None = None
    write_paths: LearningPaths | None = None
    lesson_name: str | None = Field(None, pattern=r"^[a-z][a-z0-9-]{0,63}$")

    @model_validator(mode="after")
    def shape(self):
        required = {
            "state": set(),
            "orbit_mode": {"mode"},
            "start_mayhem": {"project_id", "revision"},
            "stage": {"plan", "project_id", "revision"} if self.project_id else {"plan"},
            "delete_draft": {"project_id", "revision"},
            "delete_sendoff": {"project_id", "revision"},
            "follow_up": {"plan", "project_id"},
            "intake": {"project_id", "intake"},
            "queue": {"project_id", "revision"},
            "send": {"project_id", "revision"},
            "renew": {"project_id", "minutes"},
            "pause": {"project_id"},
            "resume": {"project_id"},
            "stop": {"project_id"},
            "cancel_queue": {"project_id"},
            "takeover": {"project_id", "run_id"},
            "sync": {"project_id", "run_id"},
            "reverify": {"project_id", "run_id"},
            "retry_claim": {"project_id", "run_id", "attempt", "candidate_sha"},
            "retry_publication": {"project_id", "run_id", "attempt", "candidate_sha"},
            "release": {"project_id", "run_id", "attempt"},
            "account_resume": {"project_id", "run_id"},
            "account_resume_review": {"project_id", "run_id", "revision", "route_id", "model", "checkpoint_event_id"},
            "answer": {"project_id", "run_id", "question_id", "answer"},
            "publish_as_user": {"project_id", "run_id", "candidate_sha"},
            "approve_merge": {"project_id", "run_id", "candidate_sha"},
            "collect_learning": {"pr_number"},
            "stage_learning": {"learning_note", "write_paths", "request_id"},
            "save_learning": {"learning_note", "lesson_name"},
        }[self.action]
        optional = {
            "stage": {"request_id"} if not self.project_id else set(),
            "follow_up": {"request_id"},
            "account_resume": {
                "route_id", "model", "previous_cap_cents", "approved_cap_cents", "revision", "checkpoint_event_id",
            },
            "renew": {"only_if_expired"},
            "collect_learning": {"retrospective"},
            "stage_learning": {"learning_source"},
            "save_learning": {"learning_source"},
        }.get(self.action, set())
        supplied = self.model_fields_set - {"action"}
        if not required <= supplied <= required | optional or any(
            getattr(self, name) is None for name in required
        ):
            raise ValueError("Invalid fields for this chat action")
        return self


def match_secret(a, b):
    return hmac.compare_digest(a.encode(), b.encode())


def make_app(root=None, config=None, worker=True, *, fixture_model=False):
    root = Path(root or os.getenv("FACTORY_DATA", ".factory-data")).resolve()
    config_path = os.getenv("FACTORY_CONFIG")
    config = config if config is not None else (json.loads(Path(config_path).read_text()) if config_path else {})
    live_config = config.get("live")
    profiles = Profiles(config)
    password = os.getenv("FACTORY_PASSWORD", "")
    stage_token = os.getenv("FACTORY_STAGE_TOKEN", "")
    upstream_token = os.getenv("FACTORY_UPSTREAM_STAGE_TOKEN", "")
    upstream_chat = os.getenv("FACTORY_UPSTREAM_SOURCE_SESSION", "")
    username = os.getenv("FACTORY_USER", "factory")
    if live_config and len(password) < 20:
        raise RuntimeError("Live mode requires a strong FACTORY_PASSWORD and private HTTPS")
    if password and stage_token and match_secret(password, stage_token):
        raise RuntimeError("Use a separate credential for the staging API")
    basic = HTTPBasic(auto_error=False)

    def authenticated(credentials: Annotated[HTTPBasicCredentials | None, Depends(basic)]):
        if password and (
            credentials is None or not match_secret(credentials.username, username)
            or not match_secret(credentials.password, password)
        ):
            raise HTTPException(status_code=401, detail="Sign in to Factory",
                                headers={"WWW-Authenticate": 'Basic realm="Factory"'})

    @asynccontextmanager
    async def lifespan(app):
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (root / "controller.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("A Factory controller already owns this data directory") from exc
            live = None
            if live_config:
                from .live import FactoryLive
                live = FactoryLive(live_config, root / "repository")
            worker_runtime = live.worker_runtime_fingerprint() if live else None
            service = Controller(root, live, profiles=profiles, worker_runtime=worker_runtime)
            service.chat_fixture_model = fixture_model
            broker_probe = None
            if live and live.omnigent and live.omnigent.subscription_split:
                from .codex_broker_probe import BrokerAccountProbe

                if "accounts" not in config:
                    raise ValueError("Split Codex requires named broker subscription routes")
                broker_probe = BrokerAccountProbe(
                    live.omnigent.control, live.container_user, root, cleanup_label=live.container_label,
                )
            if "accounts" in config:
                if not live or not live.omnigent:
                    raise ValueError("Named account routes require a managed Omnigent deployment")
                service.accounts = AccountRoutes(config["accounts"], broker_probe=broker_probe,
                                                 credit_preference=service.codex_credits_enabled)
                if "send_off_neon_gateway" in config["accounts"]:
                    from .neon_budget import NeonBudget

                    budget = NeonBudget(root, config["accounts"]["send_off_neon_gateway"])
                    if not budget.config.socket_path:
                        raise ValueError("Configure the private Neon gateway socket path")
                    service.accounts.neon_budget = budget
                if getattr(live, "owner_publish_login", None):
                    for route in service.accounts.routes.values():
                        if route.broker:
                            live.github.require_separate(route.broker.credential_directory)
            service.accounts.validate_profile_routing(profiles)
            if live:
                live.clean_orphan_containers()
                service.recover_fences(("docker", "omnigent") if live.omnigent else ("docker",))
                service.prepare_verification_storage()
                service.record_worker_runtime(worker_runtime, clean=False)
            service.recover_repository_writer()
            app.state.service = service
            app.state.collaboration = collaboration = Collaboration(service)
            app.state.board_workflow = board_workflow = BoardWorkflow(collaboration)

            def investigations():
                while not service.halt.is_set():
                    try:
                        swept = collaboration.step_swarm()
                        reconciled = board_workflow.reconcile()
                        if swept or reconciled:
                            continue
                    except Exception:
                        LOGGER.exception("Factory investigation worker could not advance")
                    service.halt.wait(1)

            threads = [
                threading.Thread(target=service.loop, daemon=True, name="factory-worker"),
                threading.Thread(target=investigations, daemon=True, name="factory-investigations"),
            ]
            if live:
                threads.append(threading.Thread(target=service.github_loop, daemon=True, name="factory-github"))
            if worker:
                for thread in threads:
                    thread.start()
            try:
                yield
            finally:
                service.halt.set()
                service.wakeup.set()
                service.github_wakeup.set()
                if worker:
                    for thread in threads:
                        await asyncio.to_thread(thread.join)
                    await asyncio.to_thread(service.close_verification)
                await asyncio.to_thread(service.accounts.close)
                await asyncio.to_thread(service.telemetry.close)
                if live:
                    if await asyncio.to_thread(live.worker_runtime_fingerprint) != worker_runtime:
                        raise RuntimeError("Cannot confirm cleanup on the original Factory worker runtime")
                    await asyncio.to_thread(live.clean_orphan_containers)
                    service.record_worker_runtime(worker_runtime, clean=True)

    app = FastAPI(title="Factory", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def constraints(request, call_next):
        if request.method in {"POST", "PATCH"}:
            if request.headers.get("content-type", "").split(";")[0] != "application/json":
                return JSONResponse({"detail": "Send a JSON request"}, status_code=415)
            length = request.headers.get("content-length", "")
            if not length.isascii() or not length.isdecimal() or len(length) > 8 or int(length) > 96_000:
                return JSONResponse({"detail": "Request size unavailable or too large"}, status_code=413)
        response = await call_next(request)
        response.headers.update({
            "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
            "Content-Security-Policy": "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'",
            "Cache-Control": "no-store",
        })
        return response

    @app.exception_handler(Conflict)
    async def conflict(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(KeyError)
    async def not_found(_, exc):
        return JSONResponse({"detail": str(exc).strip("'")}, status_code=404)

    @app.exception_handler(ValueError)
    async def bad_request(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    def service(request: Request):
        return request.app.state.service

    Auth = [Depends(authenticated)]
    Service = Depends(service)

    @app.get("/healthz")
    def health():
        return {"ok": True}

    @app.get("/api/state", dependencies=Auth)
    def state(request: Request, actor: Annotated[str | None, Header(alias="X-Factory-Actor")] = None,
              svc: Controller = Service):
        snapshot = svc.state()
        if actor is not None:
            snapshot["source_chats"] = request.app.state.collaboration.task_scopes(actor)
        return snapshot

    @app.get("/api/metrics", dependencies=Auth)
    def metrics(svc: Controller = Service):
        return svc.metrics()

    @app.get("/api/settings/codex-credits", dependencies=Auth)
    def codex_credits(svc: Controller = Service):
        return svc.codex_credit_setting()

    @app.patch("/api/settings/codex-credits", dependencies=Auth)
    def update_codex_credits(body: CodexCreditSetting, svc: Controller = Service):
        return svc.codex_credit_setting(enabled=body.enabled)

    @app.post("/api/plan/suggest", dependencies=Auth)
    def suggest(body: Project, svc: Controller = Service):
        result = svc.suggest(body.model_dump(exclude={"tasks"}))
        try:
            validated = Edit(title=body.title, goal=body.goal, tasks=result).model_dump()["tasks"]
            plan_tasks(validated, body.max_tasks)
            svc.validate_mode(body.mode, body.stack, validated)
        except ValueError as exc:
            raise HTTPException(422, "The planner returned tasks outside the requested plan shape") from exc
        return {"tasks": validated}

    @app.get("/api/policies", dependencies=Auth)
    def policy_state(svc: Controller = Service):
        return svc.policy_state()

    @app.patch("/api/policies", dependencies=Auth)
    def save_policy(body: PolicyEdit, svc: Controller = Service):
        return svc.save_policy(body.scope, body.revision, body.settings.model_dump(exclude_unset=True))

    @app.post("/api/policies/skills", status_code=201, dependencies=Auth)
    def register_policy_skill(body: SkillRegistration, svc: Controller = Service):
        return svc.register_skill(**body.model_dump())

    @app.post("/api/policies/skill-details", dependencies=Auth)
    def policy_skill_details(body: SkillLookup, svc: Controller = Service):
        return svc.policy_skill(body.id)

    @app.post("/api/projects", status_code=201, dependencies=Auth)
    def create(body: Project, svc: Controller = Service):
        return svc.create(body.model_dump())

    @app.post("/api/stage", status_code=201)
    def stage(body: StagedProject, authorization: Annotated[str | None, Header()] = None,
              svc: Controller = Service):
        supplied = authorization or ""
        maintenance = len(upstream_token) >= 20 and match_secret(supplied, f"Bearer {upstream_token}")
        if maintenance:
            if (not re.fullmatch(NATIVE_CHAT_PATTERN, upstream_chat) or body.source_session != upstream_chat
                    or body.mode != "pr" or body.stack or body.issue_intake or not body.expected_base
                    or not body.request_id or len(body.tasks or []) != 1):
                raise HTTPException(403, "The maintenance credential can stage one draft in its configured chat")
        elif len(stage_token) < 20 or not match_secret(supplied, f"Bearer {stage_token}"):
            raise HTTPException(401, "A valid stage token is required")
        plan = body.model_dump(exclude={"source_session", "request_id", "expected_base"})
        snapshot = None
        if body.source_session and re.fullmatch(NATIVE_CHAT_PATTERN, body.source_session):
            plan = svc.prepare_plan(plan)
            snapshot = svc.plan_receipt(plan)
        elif body.request_id is not None or body.expected_base is not None:
            raise HTTPException(422, "Use a native chat for a pinned staging request")
        if body.expected_base is not None and snapshot["base_sha"] != body.expected_base:
            raise Conflict("The maintenance scan base changed. Run a fresh scan.")
        return svc.create(plan, body.source_session, snapshot=snapshot, request_id=body.request_id)

    @app.post("/api/factory-chat/{chat_id}", dependencies=Auth)
    def factory_chat(chat_id: ChatId, body: ChatAction, svc: Controller = Service,
                     policy_scope: Annotated[Scope | None, Header(alias="X-Factory-Policy-Scope")] = None):
        if policy_scope is not None and not policy_scope.startswith("native:"):
            raise ValueError("Invalid chat project policy scope")
        chat = ChatFactory(svc, chat_id, policy_scope)
        if body.action == "collect_learning":
            feedback = chat.collect_learning(body.pr_number, retrospective=body.retrospective)
            return {**chat.state(), "learning_feedback": feedback}
        if body.action in {"stage_learning", "save_learning"}:
            source = body.learning_source.model_dump() if body.learning_source else None
            if body.action == "stage_learning":
                receipt = chat.stage_learning(body.learning_note, body.write_paths, body.request_id, source)
                return {**chat.state(), "draft_receipt": {"id": receipt["id"], "revision": receipt["revision"]}}
            lesson = chat.save_learning(body.lesson_name, body.learning_note, source)
            return {**chat.state(), "lesson_receipt": {"id": lesson["id"], "name": lesson["name"]}}
        if body.action == "orbit_mode":
            svc.set_mayhem(chat_id, body.mode == "mayhem")
            return chat.state()
        if body.action in {"stage", "follow_up"}:
            plan = body.plan.model_dump(exclude={key for key in SEND_OFF_OPTIONS
                                                 if getattr(body.plan, key) is None})
            if not body.project_id and "profile" not in body.plan.model_fields_set and svc.live:
                plan["profile"] = "ponytail-pstack"
            receipt = chat.stage(plan, body.project_id, body.revision, body.request_id,
                                 follow_up=body.action == "follow_up")
            return {**chat.state(), "draft_receipt": {"id": receipt["id"], "revision": receipt["revision"]}}
        elif body.action == "intake":
            receipt = chat.intake(body.project_id, body.intake.source, body.intake.task.model_dump())
            return {**chat.state(), "intake_receipt": receipt}
        elif body.action != "state":
            chat.action(body.action, body.project_id, body.revision, body.run_id,
                        route_id=body.route_id, previous_cap_cents=body.previous_cap_cents,
                        approved_cap_cents=body.approved_cap_cents, model=body.model,
                        checkpoint_event_id=body.checkpoint_event_id,
                        minutes=body.minutes, only_if_expired=body.only_if_expired, question_id=body.question_id, answer=body.answer,
                        candidate_sha=body.candidate_sha, attempt=body.attempt)
        return chat.state()

    @app.post("/api/factory-chat/{chat_id}/orbit-draft", dependencies=Auth)
    def orbit_draft(chat_id: ChatId, body: OrbitDraft, svc: Controller = Service,
                    policy_scope: Annotated[Scope | None, Header(alias="X-Factory-Policy-Scope")] = None):
        if policy_scope is not None and not policy_scope.startswith("native:"):
            raise ValueError("Invalid chat project policy scope")
        chat = ChatFactory(svc, chat_id, policy_scope)
        if body.learning:
            lesson = body.learning
            receipt = chat.stage_learning(lesson.note, lesson.write_paths, body.request_id)
            return {"id": receipt["id"], "revision": receipt["revision"], "state": chat.project(receipt["id"])["status"]}
        if body.view == "control":
            if body.recovery == "handback":
                chat.request_failed_handback(body.project_id, body.run_id, body.revision, body.attempt,
                                             body.checkpoint_event_id, body.workspace_sha)
            if body.run_id:
                return chat.control_run(body.project_id, body.run_id, body.after_event)
            return chat.control_status(body.project_id)
        if body.plan is None:
            return {"drafts": chat.editable_drafts(body.project_id)}
        fields = body.plan.model_dump()
        if body.project_id:
            existing = chat.project(body.project_id)
            plan = {key: existing[key] for key in (
                "mode", "stack", "issue_intake", "profile", "model_account", "model_accounts",
                "max_tasks", "max_rounds", "max_minutes",
            )}
            if body.mayhem and existing["mode"] != "mayhem":
                raise Conflict("Create a separate Mayhem milestone plan")
            snapshot = existing["chat_snapshot"] or {}
            plan.update({key: snapshot[key] for key in SEND_OFF_OPTIONS if key in snapshot})
        else:
            plan = Project(**fields, mode="pr", stack=body.stack,
                           profile="ponytail-pstack" if svc.live else "default").model_dump()
            if svc.live and (pool := svc.accounts.default_account_pool(svc.profiles.require(plan["profile"]).get("builder"))):
                plan["send_off_account_pool"] = pool
            if body.mayhem:
                plan["mode"] = "mayhem"
        receipt = chat.stage({**plan, **fields}, body.project_id, body.revision, body.request_id)
        status = chat.project(receipt["id"])["status"] if body.request_id else "planning"
        return {"id": receipt["id"], "revision": receipt["revision"], "state": status}

    @app.post("/api/factory-chat/{chat_id}/board", dependencies=Auth)
    def factory_chat_board(chat_id: ChatId, body: dict, request: Request,
                           actor: Annotated[str, Header(alias="X-Factory-Actor")],
                           policy_scope: Annotated[Scope | None, Header(alias="X-Factory-Policy-Scope")] = None):
        board = request.app.state.collaboration
        if body.get("action") == "state":
            if not set(body) <= {"action", "task_id"}:
                raise ValueError("Invalid board view fields")
            return board.state(actor, chat_id, body.get("task_id"))
        if body.get("action") == "stage_task":
            if set(body) != {"action", "task_id"}:
                raise ValueError("Choose one task to plan in this chat")
            return request.app.state.board_workflow.stage_task(actor, chat_id, actor, body["task_id"],
                                                               policy_scope=policy_scope)
        return board.act(actor, chat_id, actor, body, operator=True)

    @app.patch("/api/projects/{project_id}/plan", dependencies=Auth)
    def edit(project_id: str, body: Edit, svc: Controller = Service):
        return svc.edit(project_id, body.model_dump())

    @app.post("/api/projects/{project_id}/action", dependencies=Auth)
    def project_action(project_id: str, body: ProjectAction, svc: Controller = Service):
        return svc.project_action(project_id, body.action, body.revision, body.minutes,
                                  only_if_expired=body.only_if_expired)

    @app.post("/api/projects/{project_id}/intake", dependencies=Auth)
    def intake(project_id: str, body: Intake, svc: Controller = Service):
        return svc.receive(project_id, body.source, body.task.model_dump())

    @app.get("/api/runs/{run_id}", dependencies=Auth)
    def run(run_id: str, svc: Controller = Service):
        return svc.detail(run_id)

    @app.post("/api/runs/{run_id}/action", dependencies=Auth)
    def run_action(run_id: str, body: RunAction, svc: Controller = Service):
        if body.action in {"publish", "approve_merge"}:
            if body.candidate_sha is None:
                raise ValueError("Review the exact candidate commit before approving")
            if body.action == "approve_merge":
                return svc.merge_with_policy(run_id, candidate=body.candidate_sha)
            return svc.approve_user_publication(None, svc.detail(run_id)["run"]["project_id"], run_id,
                                                body.candidate_sha)
        return svc.run_action(run_id, body.action, attempt=body.attempt, candidate_sha=body.candidate_sha)

    @app.get("/api/drafts/{run_id}", dependencies=Auth)
    def draft(run_id: str, svc: Controller = Service):
        receipt = svc.detail(run_id)["run"]["pr"]
        if not receipt:
            raise HTTPException(404, "No draft published")
        return receipt

    @app.post("/api/replay", dependencies=Auth)
    def replay(body: Replay, svc: Controller = Service):
        return svc.replay(body.run_id)

    @app.post("/api/replays/{replay_id}/proposal", status_code=201, dependencies=Auth)
    def replay_proposal(replay_id: str, svc: Controller = Service):
        return svc.propose_improvement(replay_id)

    return app


app = make_app()
