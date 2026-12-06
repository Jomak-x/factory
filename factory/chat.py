"""Chat-scoped plan editing and structured run updates."""
from functools import cache
from hashlib import sha256
import json
from pathlib import PurePath
import time

from . import repository_writes
from .accounts import reported_usage
from .engine import (
    PUBLICATION_LOOKUP_RETRY_GUIDANCE, PUBLICATION_RECOVERY_GUIDANCE, QUESTION_ERROR, SEND_OFF_OPTIONS, STALE_CI_REPAIR_ERROR,
    STALE_PUBLICATION_ERROR, STALE_PUBLICATION_RENEW_ERROR, Conflict, deadline, decode, hide_worker_chat_links,
    sendoff_can_delete, task_paths,
)
from .gitops import TransientFailure
from .live import GitHubError
from .policies import SkillRegistration, effective_policy, policy_settings
from .review_feedback import StaleReviewFeedback

RUN_FIELDS = (
    "id", "task_key", "title", "state", "round", "base_sha", "candidate_sha", "base_branch",
    "session_url", "attempt", "created_at", "worker_fence", "processing_ms", "budget_stage", "capacity_wait",
)
PR_FIELDS = (
    "url", "number", "title", "state", "is_draft", "base", "base_sha", "head", "commit", "ci",
    "ci_required", "ci_checks",
    "author_login", "author_id",
    "review_session_id", "review_session_url", "review_error",
)
EVENT_FIELDS = (
    "candidate_sha", "base_sha", "base_branch", "plan_revision", "round", "attempt", "passed", "url",
    "finding", "rebuttal", "stage", "reason", "check", "reset_at", "route_id", "role", "model", "route_pinned", "resume",
    "question", "question_id", "workspace_sha", "workspace", "checks_passed", "next_action", "usage", "research",
    "previous_paths", "kept_paths",
    "helper_kind", "workload", "provider", "model_tier", "activity", "skills", "duration_ms", "context_resumed",
)
ACCOUNT_FIELDS = (
    "id", "label", "kind", "provider", "status", "limit_status", "observed_at", "resets_at",
    "ordinary_usage_allowed", "credit_balance", "credit_usage_allowed",
)
PROJECT_FIELDS = (
    "id", "title", "goal", "mode", "stack", "status", "revision", "approved_revision", "max_tasks",
    "max_rounds", "max_minutes", "issue_intake", "profile", "source_session", "created_at",
    "parent_project_id", "chat_snapshot", "routing", "model_account", "model_accounts", "queued_at", "queue_error", "policy_snapshot",
    "worker_cleanup_started_at", "account_pause_owner",
)


def pick(mapping, fields):
    return {field: mapping[field] for field in fields if field in mapping}


def check_receipt(value):
    return pick(value, ("name", "code", "worker", "duration_ms")) if isinstance(value, dict) else None


def account_receipt(snapshot):
    if not isinstance(snapshot, dict):
        return None
    return {**pick(snapshot, ACCOUNT_FIELDS), "limits": [
        pick(limit, ("name", "used_percent", "resets_at", "window_minutes"))
        for limit in (snapshot.get("limits") or []) if isinstance(limit, dict)
    ]}


def event_receipt(event):
    data = event["data"]
    public = pick(data, EVENT_FIELDS)
    if event["kind"] == "stop" and data.get("source") == "owner_chat":
        public.update(pick(data, ("action", "source", "checkpoint_event_id")))
    if event["kind"] == "infra_retry":
        public.pop("reason", None)
    if event["kind"] == "publication_recovery_blocked":
        public.update(pick(data, ("branch", "pull_number", "observed_base_sha")))
    if event["kind"] in {"review", "challenge"}:
        public.update(pick(data, ("reviewer_context", "reviewer_retention", "prior_finding_event", "reviewed_verification")))
    if event["kind"] == "verification":
        public["candidate"] = [check_receipt(item) for item in data.get("candidate", [])]
        public["base"] = [check_receipt(item) for item in data.get("base", [])]
    if "reproduction" in data:
        public["reproduction"] = check_receipt(data["reproduction"])
    if event["kind"] in {"account_pause", "account_resume", "account_route"}:
        public["account"] = account_receipt(data.get("snapshot"))
    if event["kind"] == "account_budget_grant":
        public.update({key: data[key] for key in ("previous_cap_cents", "approved_cap_cents")
                       if type(data.get(key)) is int})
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


def learning_note(note):
    if not isinstance(note, str) or not 1 <= len(note.strip()) <= 1200:
        raise ValueError("Enter a workflow note of up to 1200 characters")
    return note.strip()


def learning_provenance(source):
    reference = (
        f"GitHub PR #{source['pr_number']}, commit {source['commit']}, "
        f"feedback {source['feedback_id']}, digest {source['feedback_digest']}"
    )
    return f"{reference}, earlier review" if source.get("retrospective") else reference


class ChatFactory:
    def __init__(self, controller, chat_id, policy_scope=None):
        self.svc = controller
        self.chat_id = chat_id
        self.policy_scope = policy_scope

    def project(self, project_id, run_id=None):
        with self.svc.connect() as db:
            project = self.svc.row(db, "projects", project_id)
            if project["source_session"] != self.chat_id:
                raise KeyError("Plan is not in this chat")
            if run_id and self.svc.row(db, "runs", run_id)["project_id"] != project_id:
                raise KeyError("Run is not in this plan")
        return project

    def stage(self, plan, project_id=None, revision=None, request_id=None, *, follow_up=False, request_intent=None):
        scope = self.policy_scope
        if project_id:
            project = self.project(project_id)
            if not follow_up and not scope:
                scope = "plan:" + project_id
            if follow_up and project["approved_revision"] is None:
                raise Conflict("Send the current plan before starting a follow-up")
            if not follow_up and project["approved_revision"] is not None:
                raise Conflict("This plan was sent. Start a follow-up to revise it.")
        plan, policy = self.svc.prepare_policy_plan(plan, scope)
        snapshot = self.svc.plan_receipt(plan)
        if project_id and not follow_up:
            return self.svc.edit_chat_plan(self.chat_id, project_id, revision, plan, snapshot,
                                          policy_scope=scope, staged_policy=policy)
        return self.svc.create(plan, self.chat_id, snapshot=snapshot, parent_id=project_id,
                               request_id=request_id, policy_scope=scope, staged_policy=policy,
                               request_intent=request_intent)

    def collect_learning(self, pr_number, *, retrospective=False):
        return self.read_learning_feedback(pr_number, retrospective=retrospective)

    def read_learning_feedback(self, pr_number, *, expected_commit=None, retrospective=False):
        if not self.svc.live:
            raise Conflict("Connect a live GitHub repository to collect review feedback")
        try:
            if retrospective:
                return self.svc.live.review_feedback(pr_number, expected_commit=expected_commit, retrospective=True)
            return self.svc.live.review_feedback(pr_number, expected_commit=expected_commit)
        except StaleReviewFeedback as exc:
            raise Conflict("The pull request changed. Reload its review feedback.") from exc
        except TransientFailure as exc:
            raise Conflict("GitHub review feedback is temporarily unavailable. Try again later.") from exc
        except GitHubError as exc:
            if exc.status == 404:
                if expected_commit is None:
                    raise KeyError("Pull request not found or inaccessible in the configured repository") from exc
                raise Conflict("The selected pull request is unavailable. Reload its review feedback.") from exc
            if exc.retryable:
                raise Conflict("GitHub review feedback is temporarily unavailable. Try again later.") from exc
            if exc.status in (401, 403):
                raise Conflict("Check the Factory GitHub connection and its pull request read access.") from exc
            raise Conflict("GitHub could not return review feedback. Try again.") from exc

    def learning_reference(self, source):
        if source is None:
            return None
        number, commit = source["pr_number"], source["commit"]
        feedback_id, digest = source["feedback_id"], source["feedback_digest"]
        retrospective = source.get("retrospective", False)
        review = self.read_learning_feedback(number, expected_commit=commit, retrospective=retrospective)
        if review["number"] != number or not any(
                item["id"] == feedback_id and item["digest"] == digest
                and (item.get("commit") if retrospective else review["commit"]) == commit for item in review["items"]):
            raise Conflict("This finding changed or is no longer available. Reload the review feedback.")
        return learning_provenance(source)

    def stage_learning(self, note, paths, request_id, source=None):
        if not self.svc.live:
            raise Conflict("Connect a live repository to draft a workflow improvement")
        if not request_id:
            raise ValueError("A request ID is required to draft a workflow improvement")
        note = learning_note(note)
        paths = repository_writes.approved_paths(paths)
        if not paths or paths == repository_writes.ALL_PATHS:
            raise ValueError("Choose specific files or directories for the workflow improvement")
        source = {**source, "retrospective": source.get("retrospective", False)} if source else None
        intent = sha256(json.dumps(["learning", note, paths, source], sort_keys=True).encode()).hexdigest()
        with self.svc.connect() as db:
            previous = self.svc.chat_request_receipt(db, self.chat_id, request_id, intent)
        if previous:
            return pick(previous, ("id", "revision"))
        reference = self.learning_reference(source)
        description = (
            f"{note}\n\n"
            "Check the request against the pinned base. Reproduce confirmed behavioral problems and add or "
            "strengthen a regression check. For a reusable workflow change, record the procedure and verify "
            "it through its normal entry point. Report any result you cannot confirm and summarize the "
            "verification evidence in the PR."
        )
        if reference and source.get("retrospective"):
            description += (
                "\n\nCheck whether the pinned base still exhibits the behavior from this earlier review. "
                "If it has been fixed, verify the regression coverage before proposing changes. "
                f"Include the source reference in the PR summary. {reference}."
            )
        elif reference:
            description += (
                "\n\nCheck whether the pinned base contains the behavior reported in the source review. "
                "If it only occurs in the unmerged source pull request, report where it occurs and what you "
                "could verify on the pinned base. "
                f"Include the source reference in the PR summary. {reference}."
            )
        plan = {
            "title": "Evaluate workflow feedback",
            "goal": "Verify a workflow improvement and document the evidence in a pull request.",
            "mode": "pr",
            "profile": "ponytail-pstack",
            "tasks": [{
                "key": "apply-workflow-feedback", "title": "Evaluate workflow feedback",
                "description": description, "depends": [], "write_paths": paths,
            }],
        }
        if pool := self.svc.accounts.default_account_pool(self.svc.profiles.require(plan["profile"]).get("builder")):
            plan["send_off_account_pool"] = pool
        receipt = self.stage(plan, request_id=request_id, request_intent=intent)
        return pick(receipt, ("id", "revision"))

    def save_learning(self, name, note, source=None):
        note = learning_note(note)
        description = "Owner-curated workflow lesson."
        if source is not None:
            description = f"{description} {learning_provenance(source)}."
        skill = SkillRegistration(name=name, description=description, roles=["builder", "reviewer"], instructions=note)
        if existing := self.svc.learning_skill_receipt(skill.name, skill.description, skill.roles, skill.instructions):
            return {"id": existing, "name": skill.name}
        self.learning_reference(source)
        library = self.svc.register_skill(**skill.model_dump(), learning=True)
        return {"id": library["skill_id"], "name": skill.name}

    def editable_drafts(self, project_id=None):
        with self.svc.connect() as db:
            rows = db.execute("""SELECT id, revision, title, goal, mode, stack, profile, tasks
                FROM projects WHERE source_session=? AND approved_revision IS NULL AND status='planning'
                AND (? IS NULL OR id=?) ORDER BY rowid DESC""", (self.chat_id, project_id, project_id))
            drafts = [decode(row, "tasks") for row in rows]
        if project_id and not drafts:
            raise KeyError("Editable draft not found in this chat")
        return drafts

    def account_checkpoint(self, db, run, project, *, neon_health=None):
        if run["state"] != "needs_you":
            return None
        history = self.svc.account_history(db, run)
        pause = history.get("account_pause")
        if (not pause or run["error"] != pause["message"]
                or history.get("account_resume", {}).get("event_id", 0) > pause["event_id"]):
            return None
        routing = project["routing"] or {}
        reason = pause["reason"]
        cap = self.svc.effective_neon_cap(db, project) if reason in {"paid_cap", "neon_gateway"} else None
        budget = self.svc.accounts.neon_budget if cap else None
        neon_health = neon_health or cache(self.svc.accounts.neon_health)
        offer = None
        additional = {}
        if run["worker_fence"]:
            action = "confirm_worker_stopped"
        elif project["status"] == "complete" and not self.svc.mayhem_account_may_resume(project, run, history):
            action = "approve_new_plan"
        elif not self.svc.routing_is_current(project):
            action = "approve_new_plan"
        elif (expires := deadline(project)) is not None and expires <= time.time():
            action = "renew_time_window"
        elif budget and (offer := self.svc.neon_checkpoint_offer(db, project, run, pause, display_health=neon_health)) is not None:
            if offer.get("restore_neon_gateway"):
                action = "restore_neon_gateway"
            elif offer.get("waiting_for_funds"):
                action = "wait_for_neon_funds"
                additional.update(pick(offer, ("wait_requires_increase",)))
            elif offer["increase_cents"]:
                action = "approve_neon_extension"
                additional["neon_extension"] = offer
            else:
                action = "resume_funded_neon"
                additional["neon_resume"] = offer
        elif routing and reason in {"paid_cap", "neon_gateway"}:
            if reason == "paid_cap" and budget and not neon_health()[0]:
                action = "restore_neon_gateway"
            elif self.svc.can_retry_undispatched_builder(db, project, run, pause):
                action = "retry_approved_pool"
            elif reason == "paid_cap" or (budget and neon_health()[0]):
                action = "approve_new_plan"
            else:
                action = "resume_checkpoint"
        else:
            action = "resume_checkpoint"
        if action in {"restore_neon_gateway", "wait_for_neon_funds"} and self.svc.can_retry_undispatched_builder(
            db, project, run, pause,
        ):
            additional["retry_approved_pool"] = True
        if budget and (reason == "paid_cap" or offer):
            active_cap = offer["active_cap_cents"] if offer and not offer.get("restore_neon_gateway") else cap
            scope = f"{project['id']}:{project['approved_revision']}"
            additional.update(neon_cap_cents=cap, neon_remaining_cents=budget.remaining(scope, active_cap) // 10_000)
        fallbacks = self.svc.reviewer_checkpoint_fallbacks(db, run, project, history)
        if fallbacks:
            additional.update(reviewer_fallbacks=fallbacks, checkpoint_event_id=pause["event_id"])
        return {**pick(pause, ("reason", "message", "route_id", "stage", "round", "attempt", "project_paused",
                              "workspace_sha", "checks_passed")),
                **(pick(pause, ("worker_session_url",)) if not project["worker_cleanup_started_at"] else {}),
                "account": account_receipt(pause.get("snapshot")), "action": action,
                "routing_pinned": bool(routing), **additional}

    def handback_approval_current(self, project):
        scope = f"plan:{project['id']}"
        return (project["revision"] == project["approved_revision"]
                and (project["policy_scope"] or scope) == (self.policy_scope or scope))

    def handback_project_current(self, project):
        return (project["status"] in {"active", "paused"} and not project["worker_cleanup_started_at"]
                and self.handback_approval_current(project))

    @staticmethod
    def failed_build_checkpoint(db, run):
        row = db.execute("""SELECT idx,message,json_extract(data,'$.workspace_sha') AS sha FROM events
            WHERE run_id=? AND kind='error' AND json_extract(data,'$.stage')='build'
            AND json_extract(data,'$.attempt')=? AND json_extract(data,'$.round')=?
            AND json_extract(data,'$.base_sha')=? AND json_extract(data,'$.candidate_sha') IS ?
            ORDER BY idx DESC LIMIT 1""", (run["id"], run["attempt"], run["round"], run["base_sha"], run["candidate_sha"])).fetchone()
        if row and row["sha"] and row["message"] == run["error"]:
            return {"checkpoint_event_id": row["idx"], "workspace_sha": row["sha"]}
        return None

    def completed_owner_handback(self, db, run_id, revision, attempt, checkpoint_event_id):
        # The completion stores the checkout path, so link it to the stop with no intervening stop request.
        row = db.execute("""SELECT json_extract(completed.data,'$.workspace') AS workspace
            FROM events AS stopped
            JOIN events AS failed ON failed.run_id=stopped.run_id AND failed.idx=?
            JOIN events AS completed ON completed.run_id=stopped.run_id AND completed.idx=(
                SELECT MIN(next.idx) FROM events AS next WHERE next.run_id=stopped.run_id AND next.idx>stopped.idx
                AND next.kind IN ('stop','taken_over')
            )
            WHERE stopped.run_id=? AND stopped.kind='stop' AND completed.kind='taken_over'
            AND failed.idx<stopped.idx AND failed.kind='error'
            AND json_extract(failed.data,'$.stage')='build' AND json_extract(failed.data,'$.attempt')=?
            AND json_extract(stopped.data,'$.source')='owner_chat' AND json_extract(stopped.data,'$.action')='takeover'
            AND json_extract(stopped.data,'$.plan_revision')=? AND json_extract(stopped.data,'$.attempt')=?
            AND json_extract(stopped.data,'$.checkpoint_event_id')=failed.idx
            AND json_extract(stopped.data,'$.workspace_sha')=json_extract(failed.data,'$.workspace_sha')
            ORDER BY completed.idx DESC LIMIT 1""", (checkpoint_event_id, run_id, attempt, revision, attempt)).fetchone()
        workspace = row["workspace"] if row else None
        return isinstance(workspace, str) and PurePath(workspace).name == self.svc.takeover_path(run_id, attempt).name

    def request_owner_handback(self, project_id, run_id, revision, attempt, checkpoint_event_id):
        with self.svc.connect(True) as db:
            project = self.svc.row(db, "projects", project_id)
            run = self.svc.row(db, "runs", run_id)
            if project["source_session"] != self.chat_id or run["project_id"] != project_id:
                raise KeyError("Run is not in this chat")
            if not self.handback_approval_current(project) or revision != project["approved_revision"]:
                raise Conflict("The approved Sendoff changed. Read its current recovery status.")
            if attempt <= run["attempt"] and self.completed_owner_handback(db, run_id, revision, attempt, checkpoint_event_id):
                return
            if attempt != run["attempt"] or not self.handback_project_current(project):
                raise Conflict("The approved Sendoff changed. Read its current recovery status.")
            checkpoint = self.failed_build_checkpoint(db, run)
            if (not checkpoint or checkpoint["checkpoint_event_id"] != checkpoint_event_id
                    or self.svc.takeover_checkpoint(db, run) != checkpoint["workspace_sha"]):
                raise Conflict("The saved builder checkpoint changed. Read this run again.")
            if run["state"] == "stopping" and run["stop_action"] == "takeover":
                recorded = db.execute("""SELECT 1 FROM events WHERE run_id=? AND kind='stop'
                    AND json_extract(data,'$.source')='owner_chat'
                    AND json_extract(data,'$.plan_revision')=? AND json_extract(data,'$.attempt')=?
                    AND json_extract(data,'$.checkpoint_event_id')=? LIMIT 1""",
                    (run_id, revision, attempt, checkpoint_event_id)).fetchone()
                if recorded:
                    return
            if run["state"] != "needs_you" or self.svc.worker_fenced(db):
                raise Conflict("This run is no longer eligible for a saved workspace handback.")
            self.svc.request_stop(db, run_id, "takeover", source="owner_chat", plan_revision=revision,
                                  attempt=attempt, **checkpoint)
        self.svc.wakeup.set()

    def control_recovery(self, db, project, run, writers, fenced):
        state = run["state"]
        if state not in {"queued", "build", "stopping", "needs_you", "taken_over"}:
            return {}
        claim = repository_writes.run_status(run, task_paths(project, run), writers, include_blockers=True)
        receipt = {}
        if state in {"stopping", "needs_you", "taken_over"}:
            last = db.execute("""SELECT data FROM events WHERE run_id=? AND kind='verification'
                ORDER BY idx DESC LIMIT 1""", (run["id"],)).fetchone()
            if last:
                receipt["last_verification"] = pick(json.loads(last["data"]), ("attempt", "round", "candidate_sha", "base_sha", "passed"))
        if state in {"stopping", "needs_you", "taken_over"} and run["base_sha"]:
            checkpoint = self.svc.takeover_checkpoint(db, run)
            if checkpoint:
                receipt["workspace_sha"] = checkpoint
        failed = self.failed_build_checkpoint(db, run) if receipt.get("workspace_sha") else None
        paused = (project["status"] == "paused" and state in {"queued", "build"}
                  and not self.svc.project_allows_stage(project, run))
        resume = ("Resolve the account pause in this Sendoff to resume its queue."
                  if project["account_pause_owner"] not in (None, "operator", "worker_fence")
                  else "Choose Resume queue in this Sendoff.")
        if fenced:
            cause = "worker_fence"
            step = "The controller must confirm worker termination on its original runtime before recovery."
        elif claim.get("repository_wait"):
            cause = "paused_claim_wait" if paused else "claim_wait"
            step = (f"Wait for the overlapping edit paths to be released. {resume}"
                    if paused else "Factory continues this attempt automatically when the overlapping edit paths are released.")
            receipt["blocked_paths"] = claim["repository_blocked_paths"]
            owners = []
            for blocker in claim["repository_blocker_run_ids"]:
                row = db.execute("""SELECT r.id,r.attempt,r.state,r.project_id,p.source_session,c.attempt AS claim_attempt,c.kind
                    FROM runs r JOIN projects p ON p.id=r.project_id JOIN repository_reservations c ON c.run_id=r.id
                    WHERE r.id=?""", (blocker,)).fetchone()
                if not row:
                    continue
                if row["attempt"] != row["claim_attempt"] or (row["kind"] == "builder" and row["state"] in {"merged", "cancelled", "taken_over"}):
                    cause = "claim_cleanup"
                    step = "An edit claim remains after its worker attempt ended. Confirm cleanup on the original runtime."
                    if paused:
                        step = f"{step} {resume}"
                if row["source_session"] == self.chat_id:
                    owner = pick(dict(row), ("project_id", "id", "state", "attempt", "kind"))
                    if row["kind"] == "takeover":
                        owner["next_step"] = "When the editor is finished, release editing access in this run. Its checkout is retained."
                    owners.append(owner)
            if owners:
                receipt["blocking_runs"] = owners
        elif state == "stopping":
            cause = "takeover_pending" if run["stop_action"] == "takeover" else "stop_pending"
            step = "Factory is waiting for worker cleanup to finish the requested handback." if cause == "takeover_pending" else (
                "Factory is waiting for the worker to stop.")
        elif paused:
            cause = "project_paused"
            step = resume
        elif state == "build" and any(w["run_id"] == run["id"] and w["kind"] == "builder" for w in writers):
            cause = "builder_claim"
            step = "The builder holds these edit paths and Factory releases them when its work and cleanup finish."
            receipt["write_paths"] = claim.get("write_paths") or repository_writes.ALL_PATHS
        elif state == "taken_over":
            cause = "operator_workspace"
            step = "Open this run to reverify your edits. When finished editing, release access to let overlapping work proceed."
            receipt["repository_reserved"] = bool(claim.get("repository_reserved"))
        elif state == "needs_you" and (run["pr"] or {}).get("ci") == "stale":
            cause = "stale_publication"
            step = "Check the current PR head and base. Factory needs fresh evidence before it can act on the changed PR."
        elif state == "needs_you" and run["budget_stage"]:
            cause = "time_expired"
            step = "Review the saved stage and approve more time in this Sendoff to continue."
        elif state == "needs_you" and run["error"] == QUESTION_ERROR:
            cause = "operator_question"
            step = "Answer the pending question in this run to continue its saved attempt."
        elif state == "needs_you" and failed:
            cause = "builder_failed"
            step = ("Open this run in the source chat and confirm Take over. Then review the saved changes and "
                    "choose Reverify workspace or release editing access.")
        elif state == "needs_you" and run["candidate_sha"] and (
            self.control_evidence(db, run).get("review", {}).get("verdict") == "challenge"
        ):
            cause = "review_challenge"
            step = "Read the review finding for this exact candidate. Take over, address the finding, and reverify the edits."
        elif state == "needs_you":
            cause = "stage_stopped"
            step = "Read this run's verification, review and worker events before choosing recovery."
        else:
            return {}
        return {"recovery": {"cause": cause, "next_step": step, **receipt}}

    def control_run(self, project_id, run_id, after_event):
        with self.svc.connect() as db:
            db.execute("BEGIN")
            project = self.svc.row(db, "projects", project_id)
            run = self.svc.row(db, "runs", run_id)
            if project["source_session"] != self.chat_id or run["project_id"] != project_id:
                raise KeyError("Run is not in this chat")
            rows = db.execute("""SELECT idx,kind,created_at,message,data FROM events
                WHERE run_id=? AND idx>? ORDER BY idx LIMIT 26""", (run_id, after_event)).fetchall()
            output = pick(run, RUN_FIELDS)
            output.update(self.control_recovery(db, project, run, self.svc.repository_writers(db), self.svc.worker_fenced(db)))
            if run["state"] == "stale" or (run["pr"] or {}).get("ci") == "stale":
                output["candidate_sha"] = None
            elif run["candidate_sha"] and run["base_sha"]:
                output.update(self.control_evidence(db, run, detailed=True))
            fields = PR_FIELDS if self.svc.live else ("number", "state", "ci")
            output["pr"] = pick(run["pr"], fields) if run["pr"] else None
            checkpoint = self.account_checkpoint(db, run, project)
            if checkpoint and output.get("recovery", {}).get("cause") == "stage_stopped":
                output["recovery"].update(cause="account_pause", next_step=checkpoint["action"])
            events = [event_receipt(self.svc.run_event(run_id, row)) for row in rows[:25]]
            if project["worker_cleanup_started_at"]:
                hide_worker_chat_links(output, events)
            return {
                "backend": "live" if self.svc.live else "demo", "project_id": project_id,
                "approved_revision": project["approved_revision"], "run": output, "account_pause": checkpoint,
                "events": events, "worker_cleanup_started_at": project["worker_cleanup_started_at"],
                "next_after_event": rows[24]["idx"] if len(rows) > 25 else None,
            }

    def control_status(self, project_id=None):
        neon_health = cache(self.svc.accounts.neon_health)
        with self.svc.connect() as db:
            db.execute("BEGIN")
            drafts = [dict(row) for row in db.execute("""SELECT id,title,revision,substr(goal,1,240) AS goal,
                COUNT(*) OVER () AS total FROM projects
                WHERE source_session=? AND approved_revision IS NULL AND status='planning'
                AND (? IS NULL OR id=?) ORDER BY rowid DESC LIMIT 12""", (self.chat_id, project_id, project_id))]
            counts = {"drafts": drafts[0]["total"] if drafts else 0, "in_flight": 0, "review": 0}
            for draft in drafts:
                draft.pop("total")
            projects = db.execute("""SELECT projects.id,title,status,approved_revision,queue_error,queued_at,worker_cleanup_started_at,
                (status IN ('queued','queue_blocked','paused') OR EXISTS (
                    SELECT 1 FROM runs WHERE project_id=projects.id AND state NOT IN (
                        'ready_to_publish','draft','merged','stopped','failed','taken_over','cancelled','stale'
                    )
                )) AS in_flight
                FROM projects WHERE source_session=? AND approved_revision IS NOT NULL AND mode!='plan'
                AND (? IS NULL OR projects.id=?)
                ORDER BY in_flight DESC, (status='queued'),
                    CASE WHEN status='queued' THEN queued_at END, projects.rowid DESC""",
                (self.chat_id, project_id, project_id)).fetchall()
            send_offs = []
            writers = self.svc.repository_writers(db)
            fenced = self.svc.worker_fenced(db)
            for project in projects:
                section = "in_flight" if project["in_flight"] else "review"
                counts[section] += 1
                if counts[section] > 12:
                    continue
                runs = []
                approved = self.svc.row(db, "projects", project["id"])
                for row in db.execute("""SELECT id,title,state,pr,base_sha,candidate_sha,attempt,error,worker_fence,
                    round,repair_round,repair_attempt,edit_paths,stop_action,task_key,budget_stage
                    FROM runs WHERE project_id=?
                    ORDER BY rowid LIMIT 30""", (project["id"],)):
                    run = decode(row, "pr")
                    run.update(self.control_recovery(db, approved, run, writers, fenced))
                    pr = run["pr"]
                    if pr:
                        fields = ("number", "url", "state", "ci") if self.svc.live else ("number", "state", "ci")
                        run["pr"] = pick(pr, fields)
                    stale = run["state"] == "stale" or bool(pr and pr.get("ci") == "stale")
                    activity = db.execute("""SELECT kind,created_at,
                        CASE WHEN kind='verification' THEN json_extract(data,'$.passed') END AS passed
                        FROM events WHERE run_id=? AND kind IN (
                            'candidate','verification','challenge','question','account_pause',
                            'ci_blocked','draft','merged','cancelled','stale'
                        ) ORDER BY idx DESC LIMIT 1""", (run["id"],)).fetchone()
                    if activity:
                        run["activity"] = {key: value for key, value in dict(activity).items() if value is not None}
                    if stale:
                        run["candidate_sha"] = None
                    elif run["candidate_sha"] and run["base_sha"]:
                        run.update(self.control_evidence(db, run))
                    if run["state"] == "needs_you":
                        checkpoint = self.account_checkpoint(
                            db, self.svc.row(db, "runs", run["id"]), self.svc.row(db, "projects", project["id"]),
                            neon_health=neon_health,
                        )
                        if checkpoint:
                            run["account_pause"] = checkpoint
                            if run.get("recovery", {}).get("cause") == "stage_stopped":
                                run["recovery"].update(cause="account_pause", next_step=checkpoint["action"])
                        question = db.execute("""SELECT kind,data FROM events
                            WHERE run_id=? AND kind IN ('question','answer')
                            AND json_extract(data,'$.attempt')=? ORDER BY idx DESC LIMIT 1""",
                            (run["id"], run["attempt"])).fetchone()
                        if question and question["kind"] == "question":
                            run["question"] = str(decode(question, "data")["data"].get("question", ""))[:240]
                    run.pop("edit_paths")
                    run.pop("stop_action")
                    run.pop("error")
                    run.pop("worker_fence")
                    run.pop("repair_round")
                    run.pop("repair_attempt")
                    runs.append(run)
                fields = dict(project)
                fields.pop("in_flight")
                send_offs.append({**fields, "section": section, "runs": runs})
            if project_id and not drafts and not send_offs:
                raise KeyError("Draft or Send off not found in this chat")
            return {
                "backend": "live" if self.svc.live else "demo", "project_id": project_id,
                "counts": counts, "drafts": drafts, "send_offs": send_offs,
            }

    @staticmethod
    def control_evidence(db, run, *, detailed=False):
        latest = {}
        for event in db.execute("""SELECT idx,kind,data FROM events
            WHERE run_id=? AND kind IN ('verification','review','challenge')
            AND json_extract(data,'$.candidate_sha')=?
            AND json_extract(data,'$.base_sha')=?
            AND json_extract(data,'$.attempt')=? ORDER BY idx DESC""",
            (run["id"], run["candidate_sha"], run["base_sha"], run["attempt"])):
            section = "verification" if event["kind"] == "verification" else "review"
            if section in latest:
                continue
            data = decode(event, "data")["data"]
            if section == "verification":
                latest[section] = {
                    "passed": data.get("passed"),
                    "checks": [check_receipt(check) for check in data.get("candidate", [])][:12],
                }
            else:
                finding = str(data.get("finding", ""))
                latest[section] = {"verdict": data.get("verdict"), "finding": finding if detailed else finding[:240],
                                   "event_id": event["idx"], "round": data.get("round")}
            if len(latest) == 2:
                break
        return latest

    def intake(self, project_id, source, task):
        self.project(project_id)
        return self.svc.receive(project_id, source, task)

    def action(self, action, project_id, revision=None, run_id=None, **options):
        if action == "delete_draft":
            return self.svc.delete_chat_draft(self.chat_id, project_id, revision)
        if action == "delete_sendoff":
            return self.svc.delete_chat_sendoff(self.chat_id, project_id, revision)
        project = self.project(project_id, run_id)
        if (action == "start_mayhem" and project["mode"] != "mayhem") or (
            action in {"queue", "send"} and project["mode"] == "mayhem"
        ):
            raise Conflict("Use the approval action for this plan's mode")
        resumes_pinned_checkpoint = (
            action == "account_resume" and project["routing"]
            and (options.get("approved_cap_cents") is not None or options.get("checkpoint_event_id") is not None)
        )
        if resumes_pinned_checkpoint or action in {
            "queue", "send", "start_mayhem", "publish_as_user", "approve_merge", "retry_claim", "retry_publication",
            "account_resume_review",
        }:
            bound_scope = project.get("policy_scope") or ""
            if self.policy_scope != bound_scope:
                if bound_scope.startswith("native:"):
                    raise Conflict("The chat project changed. Save the plan in its current project.")
                if self.policy_scope:
                    # Plans saved before the native project binding are safe only under the same effective policy.
                    with self.svc.connect() as db:
                        if effective_policy(db, self.policy_scope) != policy_settings(project.get("policy_snapshot")):
                            raise Conflict("The chat project has a different Send off policy. Save the plan again.")
        if action in {"queue", "send", "start_mayhem"}:
            if not project["chat_snapshot"]:
                raise Conflict("Save the plan in this chat to review the exact base and checks before sending")
            self.svc.project_action(project_id, "approve", revision, repeat=True, hold=action == "queue",
                                    policy_scope=self.policy_scope,
                                    mayhem_chat=self.chat_id if action == "start_mayhem" else None)
        elif action in {"pause", "resume", "stop", "cancel_queue"}:
            self.svc.project_action(project_id, action)
        elif action == "renew":
            self.svc.project_action(project_id, action, minutes=options["minutes"],
                                    only_if_expired=options.get("only_if_expired", False))
        elif action == "account_resume":
            self.svc.resume_account(
                run_id, options["route_id"], options["approved_cap_cents"],
                chat_id=self.chat_id, revision=revision, checkpoint_event_id=options.get("checkpoint_event_id"),
                previous_cap_cents=options.get("previous_cap_cents"), model=options.get("model"),
                policy_scope=self.policy_scope,
            )
        elif action == "account_resume_review":
            self.svc.resume_review_on_included_route(
                self.chat_id, project_id, run_id, revision,
                options["checkpoint_event_id"], options["route_id"], options["model"],
                policy_scope=self.policy_scope,
            )
        elif action == "answer":
            self.svc.answer_question(run_id, options["question_id"], options["answer"])
        elif action == "publish_as_user":
            self.svc.approve_user_publication(self.chat_id, project_id, run_id, options["candidate_sha"])
        elif action == "release":
            self.svc.run_action(run_id, action, attempt=options["attempt"])
        elif action == "retry_claim":
            self.svc.run_action(run_id, action, attempt=options["attempt"], candidate_sha=options["candidate_sha"])
        elif action == "retry_publication":
            self.svc.retry_publication_lookup(run_id, attempt=options["attempt"], candidate_sha=options["candidate_sha"])
        elif action == "approve_merge":
            self.svc.merge_with_policy(run_id, candidate=options["candidate_sha"], chat_id=self.chat_id)
        elif action == "takeover" and options.get("checkpoint_event_id") is not None:
            self.request_owner_handback(project_id, run_id, revision, options["attempt"], options["checkpoint_event_id"])
        elif action in {"takeover", "sync", "reverify"}:
            self.svc.run_action(run_id, action)

    def run_receipt(self, db, row, project, writers, *, neon_health):
        run = self.svc.run_with_duration(db, row)
        output = {**pick(run, RUN_FIELDS), **repository_writes.run_status(row, task_paths(project, row), writers)}
        if run["state"] == "needs_you" and self.handback_project_current(project):
            checkpoint = self.failed_build_checkpoint(db, run)
            if (checkpoint and self.svc.takeover_checkpoint(db, run) == checkpoint["workspace_sha"]
                    and not self.svc.worker_fenced(db)):
                output["failed_build_handback"] = {"revision": project["revision"], "attempt": run["attempt"],
                                                   "checkpoint_event_id": checkpoint["checkpoint_event_id"]}
        if project["status"] == "active" and not run["worker_fence"] and self.svc.rejected_claim(db, run):
            output["retry_claim"] = True
        if checkpoint := self.svc.publication_lookup_checkpoint(db, run, project):
            output["retry_publication"] = checkpoint
        checkpoint = self.account_checkpoint(db, run, project, neon_health=neon_health)
        if checkpoint:
            output["account_pause"] = checkpoint
        output["pr"] = pick(run["pr"], PR_FIELDS) if run["pr"] else None
        if run["pr"]:
            output["review_session_id"] = run["pr"].get("review_session_id")
            if run["pr"].get("ci") == "stale":
                output["candidate_sha"] = None
        rows = db.execute("""SELECT kind,created_at,message,data FROM events WHERE idx IN (
            SELECT idx FROM events WHERE run_id=? AND kind!='queued' ORDER BY idx DESC LIMIT 8
        ) OR idx IN (
            SELECT MAX(idx) FROM events WHERE run_id=? AND kind IN (
                'challenge', 'verification', 'question', 'answer', 'account_pause', 'account_resume', 'account_budget_grant',
                'repository_narrowed', 'repository_expanded', 'repository_retained',
                'verification_started', 'check_reproduction_started',
                'budget_checkpoint', 'delivery_evidence'
            ) GROUP BY kind
        ) OR idx IN (
            SELECT idx FROM events WHERE run_id=? AND kind IN ('session','helper_session') ORDER BY idx DESC LIMIT 16
        ) OR idx IN (
            SELECT idx FROM events WHERE run_id=? AND kind='worker_context_resumed' ORDER BY idx DESC LIMIT 16
        ) OR idx IN (
            SELECT MAX(idx) FROM events WHERE run_id=? AND kind='account_route'
            AND json_extract(data,'$.attempt')=? AND json_extract(data,'$.workload') IS NOT NULL
            GROUP BY json_extract(data,'$.role')
        ) ORDER BY idx""", (run["id"], run["id"], run["id"], run["id"], run["id"], run["attempt"])).fetchall()
        output["events"] = [event_receipt(self.svc.run_event(run["id"], event)) for event in rows]
        if project["worker_cleanup_started_at"]:
            hide_worker_chat_links(output, output["events"])
            for event in output["events"]:
                event["data"].pop("workspace", None)
        totals = {}
        for row in db.execute("SELECT data FROM events WHERE run_id=? AND kind='model_usage'", (run["id"],)):
            usage = reported_usage(decode(row, "data")["data"].get("usage"))
            for name, count in usage.items():
                totals[name] = totals.get(name, 0) + count
        if totals:
            output["model_usage"] = {name: count for name, count in totals.items() if count < 2**53}
        if run["state"] == "ready_to_publish":
            output["publish_review"] = self.svc.user_publication_preview(db, run, project)
            if output["publish_review"] is None and (error := self.svc.ready_publication_error(run, project)):
                output["error"] = error
        error = run["error"] or ""
        if run["state"] == "needs_you" and (
            error in {STALE_PUBLICATION_ERROR, STALE_PUBLICATION_RENEW_ERROR}
            or error.endswith((PUBLICATION_RECOVERY_GUIDANCE, PUBLICATION_LOOKUP_RETRY_GUIDANCE))
        ):
            output["error"] = error
        if run["state"] == "awaiting_ci" and error == STALE_CI_REPAIR_ERROR:
            output["error"] = error
        if run["state"] == "draft" and not self.svc.policy_merge_error(db, run, project, candidate=run["candidate_sha"]):
            output["merge_approval"] = {"candidate_sha": run["candidate_sha"]}
        return output

    def state(self):
        projects = []
        neon_health = cache(self.svc.accounts.neon_health)
        now = time.time()
        with self.svc.connect() as db:
            db.execute("BEGIN")
            mayhem_enabled = self.svc.mayhem_enabled(db, self.chat_id)
            writers = self.svc.repository_writers(db, now=now)
            rows = db.execute("""SELECT * FROM projects WHERE source_session=?
                ORDER BY rowid DESC""", (self.chat_id,))
            for row in rows:
                project = decode(row, "tasks", "chat_snapshot", "required_ci", "routing", "model_accounts")
                expires = deadline(project)
                run_rows = db.execute("SELECT * FROM runs WHERE project_id=?", (project["id"],)).fetchall()
                runs = {run["task_key"]: self.run_receipt(db, run, project, writers, neon_health=neon_health) for run in run_rows}
                mayhem_draining = self.svc.mayhem_has_drain(db, project, run_rows)
                cap = self.svc.effective_neon_cap(db, project)
                project = {
                    **pick(project, PROJECT_FIELDS), "tasks": project["tasks"],
                    "approved_profile": approved_profile_receipt(project),
                    "time_window_expired": expires is not None and expires <= now,
                    "can_delete_sendoff": not mayhem_draining and sendoff_can_delete(project["status"], runs.values()),
                    "mayhem_draining": mayhem_draining,
                }
                snapshot = project["chat_snapshot"] or {}
                project.update({key: snapshot[key] for key in SEND_OFF_OPTIONS if key in snapshot})
                protected = getattr(self.svc.live, "protected", ())
                if protected and project["approved_revision"] is None and project["mode"] != "plan":
                    if scope := repository_writes.protected_publication_scope(project["tasks"], protected):
                        project["protected_publication"] = scope
                budget = self.svc.accounts.neon_budget
                if budget and cap:
                    revision = project["approved_revision"] or project["revision"]
                    scope = f"{project['id']}:{revision}"
                    project["neon_effective_cap_cents"] = cap
                    project["neon_remaining_cents"] = budget.remaining(scope, cap) // 10_000
                for task in project["tasks"]:
                    task["run"] = runs.get(task["key"])
                projects.append(project)
        active_run_id = next((task["run"]["id"] for project in projects for task in project["tasks"]
                              if task["run"] and task["run"]["state"] in {
                                  "build", "review", "verify", "ready_to_publish", "publish", "needs_you", "draft",
                              }), None)
        catalog_options = {"neon_ready": neon_health()[0]} if self.svc.accounts.neon_budget else {}
        return {
            "backend": "live" if self.svc.live else "demo", "projects": projects,
            "mayhem_enabled": mayhem_enabled,
            "repository": self.svc.repository_receipt(), "profiles": self.svc.public_profiles(),
            "accounts": self.svc.account_catalog(active_run_id, **catalog_options),
            "model_accounts": self.svc.accounts.selectable_model_accounts(),
            "send_off_accounts": {
                "default_route": self.svc.accounts.default,
                "builder_only": bool(self.svc.accounts.role_routes),
                "routes": [route.id for route in self.svc.accounts.routes.values()
                           if route.kind == "subscription" and (not self.svc.accounts.role_routes or route.broker)],
            },
            "send_off_account_pool": self.svc.accounts.public_account_pool(**catalog_options),
            "send_off_neon_cap_cents": self.svc.accounts.neon_cap_cents,
            "send_off_neon_default_cap_cents": self.svc.accounts.neon_default_cap_cents,
            "send_off_model_choices": self.svc.accounts.public_model_choices(),
        }
