"""Chat-scoped plan editing and structured run updates."""
import time

from .accounts import reported_usage
from .engine import Conflict, deadline, decode

RUN_FIELDS = (
    "id", "task_key", "title", "state", "round", "base_sha", "candidate_sha", "base_branch",
    "session_url", "attempt", "created_at", "worker_fence",
)
PR_FIELDS = (
    "url", "number", "title", "state", "is_draft", "base", "base_sha", "head", "commit", "ci",
    "ci_required", "ci_checks",
    "author_login", "author_id",
    "review_session_id", "review_session_url", "review_error",
)
EVENT_FIELDS = (
    "candidate_sha", "base_sha", "base_branch", "plan_revision", "round", "passed", "url",
    "finding", "rebuttal", "stage", "reason", "check", "reset_at", "route_id", "role", "model", "route_pinned", "resume",
    "question", "question_id", "workspace_sha", "workspace", "checks_passed", "next_action", "usage",
    "helper_kind", "workload",
)
PROJECT_FIELDS = (
    "id", "title", "goal", "mode", "stack", "status", "revision", "approved_revision", "max_tasks",
    "max_rounds", "max_minutes", "issue_intake", "profile", "source_session", "created_at",
    "parent_project_id", "chat_snapshot", "routing",
)


def pick(mapping, fields):
    return {field: mapping[field] for field in fields if field in mapping}


def check_receipt(value):
    return pick(value, ("name", "code")) if isinstance(value, dict) else None


def event_receipt(event):
    data = event["data"]
    public = pick(data, EVENT_FIELDS)
    if event["kind"] == "infra_retry":
        public.pop("reason", None)
    if event["kind"] == "verification":
        public["candidate"] = [check_receipt(item) for item in data.get("candidate", [])]
        public["base"] = [check_receipt(item) for item in data.get("base", [])]
    if "reproduction" in data:
        public["reproduction"] = check_receipt(data["reproduction"])
    event["data"] = {key: value[:500] if isinstance(value, str) else value for key, value in public.items()}
    return event


def approved_profile_receipt(project):
    if project["approved_revision"] != project["revision"]:
        return None
    snapshot = project["chat_snapshot"] or {}
    preview = snapshot.get("approval_preview")
    if not isinstance(preview, dict) or preview.get("profile") != project["profile"]:
        return None
    signature = project["profile_signature"]
    if not signature or signature != snapshot.get("profile_sha256"):
        return None
    checks = snapshot.get("checks_sha256")
    approved = project["approved_checks_sha256"]
    if checks and (checks == approved or (approved is None and preview.get("check_source") == "fixture")):
        return preview
    return None


class ChatFactory:
    def __init__(self, controller, chat_id):
        self.svc = controller
        self.chat_id = chat_id

    def project(self, project_id, run_id=None):
        with self.svc.connect() as db:
            project = self.svc.row(db, "projects", project_id)
            if project["source_session"] != self.chat_id:
                raise KeyError("Plan is not in this chat")
            if run_id and self.svc.row(db, "runs", run_id)["project_id"] != project_id:
                raise KeyError("Run is not in this plan")
        return project

    def stage(self, plan, project_id=None, revision=None, request_id=None, *, follow_up=False):
        if project_id:
            project = self.project(project_id)
            if follow_up and project["approved_revision"] is None:
                raise Conflict("Send the current plan before starting a follow-up")
            if not follow_up and project["approved_revision"] is not None:
                raise Conflict("This plan was sent. Start a follow-up to revise it.")
        plan = self.svc.prepare_plan(plan)
        snapshot = self.svc.plan_receipt(plan)
        if project_id and not follow_up:
            self.svc.edit_chat_plan(self.chat_id, project_id, revision, plan, snapshot)
        else:
            self.svc.create(plan, self.chat_id, snapshot=snapshot, parent_id=project_id,
                            request_id=request_id)

    def intake(self, project_id, source, task):
        self.project(project_id)
        return self.svc.receive(project_id, source, task)

    def action(self, action, project_id, revision=None, run_id=None, **options):
        project = self.project(project_id, run_id)
        if action == "send":
            if not project["chat_snapshot"]:
                raise Conflict("Save the plan in this chat to review the exact base and checks before sending")
            self.svc.project_action(project_id, "approve", revision, repeat=True)
        elif action in {"pause", "resume", "stop"}:
            self.svc.project_action(project_id, action)
        elif action == "renew":
            self.svc.project_action(project_id, action, minutes=options["minutes"])
        elif action == "account_resume":
            self.svc.resume_account(run_id, options["route_id"], options["approved_cap_cents"])
        elif action == "answer":
            self.svc.answer_question(run_id, options["question_id"], options["answer"])
        elif action == "publish_as_user":
            self.svc.approve_user_publication(self.chat_id, project_id, run_id, options["candidate_sha"])
        elif action in {"takeover", "sync", "reverify"}:
            self.svc.run_action(run_id, action)

    def run_receipt(self, db, row, project):
        run = decode(row, "pr")
        output = pick(run, RUN_FIELDS)
        output["pr"] = pick(run["pr"], PR_FIELDS) if run["pr"] else None
        if run["pr"]:
            output["review_session_id"] = run["pr"].get("review_session_id")
            if run["pr"].get("ci") == "stale":
                output["candidate_sha"] = None
        rows = db.execute("""SELECT kind,created_at,message,data FROM events WHERE idx IN (
            SELECT idx FROM events WHERE run_id=? AND kind!='queued' ORDER BY idx DESC LIMIT 8
        ) OR idx IN (
            SELECT MAX(idx) FROM events WHERE run_id=? AND kind IN (
                'challenge', 'verification', 'question', 'answer', 'account_pause', 'account_resume'
            ) GROUP BY kind
        ) OR idx IN (
            SELECT MAX(idx) FROM events WHERE run_id=? AND kind='account_route'
            AND json_extract(data,'$.attempt')=? AND json_extract(data,'$.workload') IS NOT NULL
            GROUP BY json_extract(data,'$.role')
        ) ORDER BY idx""", (run["id"], run["id"], run["id"], run["attempt"])).fetchall()
        output["events"] = [event_receipt(self.svc.run_event(run["id"], event)) for event in rows]
        totals = {}
        for row in db.execute("SELECT data FROM events WHERE run_id=? AND kind='model_usage'", (run["id"],)):
            usage = reported_usage(decode(row, "data")["data"].get("usage"))
            for name, count in usage.items():
                totals[name] = totals.get(name, 0) + count
        if totals:
            output["model_usage"] = {name: count for name, count in totals.items() if count < 2**53}
        if run["state"] == "ready_to_publish":
            output["publish_review"] = self.svc.user_publication_preview(db, run, project)
        return output

    def state(self):
        projects = []
        now = time.time()
        with self.svc.connect() as db:
            rows = db.execute("""SELECT * FROM projects WHERE source_session=?
                ORDER BY rowid DESC""", (self.chat_id,))
            for row in rows:
                project = decode(row, "tasks", "chat_snapshot", "routing")
                expires = deadline(project)
                runs = {run["task_key"]: self.run_receipt(db, run, project) for run in db.execute(
                    "SELECT * FROM runs WHERE project_id=?", (project["id"],))}
                project = {
                    **pick(project, PROJECT_FIELDS), "tasks": project["tasks"],
                    "approved_profile": approved_profile_receipt(project),
                    "time_window_expired": expires is not None and expires <= now,
                }
                budget = self.svc.accounts.neon_budget
                cap = (project["routing"] or {}).get("neon_cap_cents")
                if budget and cap:
                    scope = f"{project['id']}:{project['revision']}"
                    project["neon_remaining_cents"] = budget.remaining(scope, cap) // 10_000
                for task in project["tasks"]:
                    task["run"] = runs.get(task["key"])
                projects.append(project)
        active_run_id = next((task["run"]["id"] for project in projects for task in project["tasks"]
                              if task["run"] and task["run"]["state"] in {
                                  "build", "review", "verify", "ready_to_publish", "publish", "needs_you", "draft",
                              }), None)
        return {
            "backend": "live" if self.svc.live else "demo", "projects": projects,
            "repository": self.svc.repository_receipt(), "profiles": self.svc.public_profiles(),
            "accounts": self.svc.account_catalog(active_run_id),
            "send_off_accounts": {
                "default_route": self.svc.accounts.default,
                "builder_only": bool(self.svc.accounts.role_routes),
                "routes": [route.id for route in self.svc.accounts.routes.values()
                           if route.kind == "subscription" and (not self.svc.accounts.role_routes or route.broker)],
            },
            "send_off_account_pool": self.svc.accounts.public_account_pool(),
            "send_off_neon_cap_cents": self.svc.accounts.neon_cap_cents,
        }
