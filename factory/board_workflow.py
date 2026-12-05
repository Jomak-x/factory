"""Link a board task to a human-approved Factory plan and project its trusted receipts."""
import json
from uuid import uuid4

from .collaboration import identifier
from .engine import Conflict, iso, json_dump
from .investigation import SnapshotError, investigate

ACTIVE_BUILDER = {"build", "verify"}
ACTIVE_REVIEWER = {"review", "publish"}


class BoardWorkflow:
    def __init__(self, collaboration):
        self.board = collaboration
        self.controller = collaboration.controller
        self.connect = collaboration.connect
        self.controller.board_workflow = self

    def stage_task(self, owner, scope, actor, task_id, *, policy_scope=None):
        owner, scope = identifier(owner, "owner"), identifier(scope, "board scope")
        actor, task_id = identifier(actor, "actor"), identifier(task_id, "task ID")
        with self.connect() as db:
            self.board._task(db, owner, scope, task_id)
            link = self._link(db, task_id)
        if link is None:
            snapshot = self.controller.repository_receipt(refresh=True)
            with self.connect() as db:
                finding = self._approved_finding(db, owner, scope, task_id)
            if finding and finding["commit"] != snapshot["base_sha"]:
                raise Conflict("The approved finding is for an older base. Rerun the investigation on the current base.")
            try:
                scope_path = finding["scopes"][0] if finding else "."
                result = investigate(self.controller.repo, snapshot["base_sha"], [scope_path])
            except SnapshotError as error:
                raise Conflict(str(error)) from error
            report, = result["reports"]
            if report["state"] == "failed":
                raise Conflict("The pinned repository could not be investigated")
            receipt = {
                "commit": snapshot["base_sha"], "files_checked": report["files_checked"],
                "state": report["state"], "note": report["note"],
            }
            if finding:
                reproduced = next((item for item in result["findings"] if item["id"] == finding["id"]), None)
                if not reproduced or reproduced["line_sha256"] != finding["line_sha256"]:
                    raise Conflict("The approved finding could not be reproduced on the pinned tree")
                receipt["finding"] = {name: finding[name] for name in ("id", "path", "line", "rule", "line_sha256")}
            snapshot["investigation"] = receipt
            # The random server-held key lets Controller.create safely recover an interrupted link.
            task_key = "board-task" if self.controller.live else "totals"
            with self.connect(True) as db:
                link = self._link(db, task_id)
                task = self.board._task(db, owner, scope, task_id)
                if link is None:
                    self._reserve(db, task, actor, task_key, snapshot, receipt)
                    link = self._link(db, task_id)
        if link["project_id"] is None:
            with self.connect() as db:
                task = self.board._task(db, owner, scope, task_id)
            project = self.controller.create({
                "title": task["title"], "goal": task["description"], "mode": "pr", "max_tasks": 1,
                "tasks": [{"key": link["task_key"], "title": task["title"],
                           "description": task["description"], "depends": []}],
            }, scope, snapshot=json.loads(link["snapshot"]), request_id=link["request_id"], policy_scope=policy_scope)
            with self.connect(True) as db:
                db.execute("UPDATE collaboration_links SET project_id=? WHERE task_id=?",
                           (project["id"], task_id))
                if self._link(db, task_id)["project_id"] != project["id"]:
                    raise Conflict("This board task already belongs to another plan")
        state = self.board.state(owner, scope, task_id)
        task = state["thread"]["task"]
        return {"project_id": task["project_id"], "task": task}

    def _link(self, db, task_id):
        return db.execute("SELECT * FROM collaboration_links WHERE task_id=?", (task_id,)).fetchone()

    def _approved_finding(self, db, owner, scope, task_id):
        row = db.execute("""SELECT approval.finding_id, swarm.report FROM collaboration_approvals approval
            JOIN collaboration_swarms swarm ON swarm.id=approval.swarm_id
            WHERE approval.task_id=? AND swarm.owner=? AND swarm.scope=?""", (task_id, owner, scope)).fetchone()
        if row:
            findings = json.loads(row["report"]).get("findings", [])
            finding = next((item for item in findings if item["id"] == row["finding_id"]), None)
            if finding is None:
                raise Conflict("The approved investigation evidence is unavailable")
            return finding
        return None

    def _reserve(self, db, task, actor, task_key, snapshot, receipt):
        if task["role"] != "investigator":
            raise Conflict("This task has already been handed off outside the Factory workflow")
        investigator = f"Factory investigator · {task['id']}"
        # A human or independently delegated worker's active claim retains ownership.
        self.board._claim(db, task["owner"], task["scope"], investigator, task,
                          {"role": "investigator"}, self.board.clock())
        claimed = self.board._task(db, task["owner"], task["scope"], task["id"])
        evidence = [{"kind": "reproduction", "reference": f"Tree {receipt['commit']} · reproduce the source inventory"}]
        if finding := receipt.get("finding"):
            evidence.append({"kind": "reproduction", "reference":
                             f"Line {finding['line']} · SHA-256 {finding['line_sha256']}"})
        self.board._settle(db, investigator, claimed, {
            "action": "handoff", "fence": claimed["fence"], "outcome": "ready",
            "summary": (
                f"Read {receipt['files_checked']} tracked source files at the pinned commit. "
                f"Investigation scope was {receipt['state']}."
            ),
            "evidence": evidence,
        }, self.board.clock())
        db.execute(
            """INSERT INTO collaboration_links(task_id,request_id,task_key,snapshot,investigation)
               VALUES(?,?,?,?,?)""",
            (task["id"], uuid4().hex, task_key, json_dump(snapshot), json_dump(receipt)),
        )
        self.board._note(db, task["id"], actor, "plan", "Prepared a plan for review in this chat")

    def reconcile(self):
        """Apply existing controller receipts; recovery replays only unseen events."""
        with self.connect(True) as db:
            links = db.execute(
                """SELECT link.*, task.owner, task.scope, run.id AS run_id, run.state,
                          project.status AS project_status
                   FROM collaboration_links link
                   JOIN collaboration_tasks task ON task.id=link.task_id
                   JOIN projects project ON project.id=link.project_id
                   JOIN runs run ON run.project_id=project.id AND run.task_key=link.task_key
                   WHERE EXISTS (SELECT 1 FROM events WHERE run_id=run.id AND idx>link.seen_event)
                      OR (task.role IS NOT NULL AND project.status='active' AND
                          run.state IN ('build','verify','review','publish') AND COALESCE(task.expires,0)<=?)
                      OR (task.holder IS NOT NULL AND project.status!='active')
                   ORDER BY link.rowid LIMIT 25""", (self.board.clock() + 60,),
            ).fetchall()
            for link in links:
                self._reconcile_link(db, link)
        return bool(links)

    def reconcile_project(self, db, project_id):
        links = db.execute("""
            SELECT link.*, task.owner, task.scope, run.id AS run_id, run.state, project.status AS project_status
            FROM collaboration_links link
            JOIN collaboration_tasks task ON task.id=link.task_id
            JOIN projects project ON project.id=link.project_id
            JOIN runs run ON run.project_id=project.id AND run.task_key=link.task_key
            WHERE project.id=? AND EXISTS (
                SELECT 1 FROM events WHERE run_id=run.id AND idx>link.seen_event
            )
            ORDER BY link.rowid
        """, (project_id,)).fetchall()
        for link in links:
            self._reconcile_link(db, link)

    def _reconcile_link(self, db, link):
        events = db.execute("SELECT * FROM events WHERE run_id=? AND idx>? ORDER BY idx",
                            (link["run_id"], link["seen_event"])).fetchall()
        for event in events:
            task = self._task(db, link)
            data = json.loads(event["data"])
            kind = event["kind"]
            if kind == "pinned":
                self._record_base_change(db, link, task, data["base_sha"])
                if task["role"] == "builder":
                    self._holder(db, link, task, "builder")
            elif kind == "verification":
                self._verification(db, link, task, event, data)
            elif kind == "draft" and data.get("ci_required"):
                continue
            elif kind in {"ci", "ci_wait", "ci_repair", "ci_blocked", "budget"} and data.get("ci_required"):
                if task["role"] is None or kind in {"ci_wait", "ci_repair"}:
                    self._release(db, link, task, event["message"])
                    role = "builder" if kind == "ci_repair" else "reviewer"
                    db.execute("UPDATE collaboration_tasks SET role=?,updated_at=? WHERE id=?",
                               (role, iso(), task["id"]))
                self.board._note(db, task["id"], "Factory", kind, event["message"])
            elif kind in {"challenge", "draft", "ci_ready"}:
                self._review(db, link, task, event, data)
            elif kind == "stale":
                self._release(db, link, task, event["message"])
                db.execute("UPDATE collaboration_tasks SET role='builder',updated_at=? WHERE id=?",
                           (iso(), task["id"]))
                self.board._note(db, task["id"], "Factory", "stale", event["message"])
            elif kind in {"stop", "taken_over", "cancelled", "account_pause", "question"}:
                self._release(db, link, task, event["message"])
        if events:
            db.execute("UPDATE collaboration_links SET seen_event=? WHERE task_id=?",
                       (events[-1]["idx"], link["task_id"]))

        task = self._task(db, link)
        if link["project_status"] == "active" and (
            task["role"] == "builder" and link["state"] in ACTIVE_BUILDER or
            task["role"] == "reviewer" and link["state"] in ACTIVE_REVIEWER
        ):
            self._holder(db, link, task, task["role"])
        elif task["holder"]:
            self._release(db, link, task, "Factory is waiting for the next approved step")

    def _task(self, db, link):
        return self.board._task(db, link["owner"], link["scope"], link["task_id"])

    def _record_base_change(self, db, link, task, base):
        if json.loads(link["investigation"])["commit"] != base:
            self.board._note(db, task["id"], "Factory", "pinned",
                             f"The run pinned {base} after the initial investigation")

    def _holder(self, db, link, task, role):
        actor = f"Factory {role} · {link['run_id']}"
        now = self.board.clock()
        if task["holder"] == actor and task["expires"] > now:
            if task["expires"] <= now + 60:
                self.board._settle(db, actor, task, {
                    "action": "heartbeat", "fence": task["fence"],
                }, now)
        else:
            self.board._claim(db, link["owner"], link["scope"], actor, task, {"role": role}, now)
        return actor, self._task(db, link)

    def _settle(self, db, link, task, outcome, summary, evidence, commit):
        actor, claimed = self._holder(db, link, task, task["role"])
        self.board._settle(db, actor, claimed, {
            "action": "handoff", "fence": claimed["fence"], "outcome": outcome,
            "summary": summary, "evidence": evidence, "commit": commit,
        }, self.board.clock())

    def _release(self, db, link, task, message):
        if not task["holder"]:
            return
        db.execute("UPDATE collaboration_tasks SET holder=NULL,expires=NULL,updated_at=? WHERE id=?",
                   (iso(), task["id"]))
        self.board._note(db, link["task_id"], task["holder"], "released", message)

    def _verification(self, db, link, task, event, receipt):
        commit = receipt.get("candidate_sha")
        if not commit or not receipt.get("candidate"):
            return
        if task["role"] != "builder" and task["candidate"] != commit:
            # An operator-reverified or rebased candidate replaces its prior evidence.
            self._release(db, link, task, "A fresh candidate needs new review")
            db.execute("UPDATE collaboration_tasks SET role='builder' WHERE id=?", (task["id"],))
            task = self._task(db, link)
        if task["role"] == "builder":
            self._settle(db, link, task, "ready", "Builder handed off the checked candidate", [
                {"kind": "commit", "reference": commit},
                {"kind": "check", "reference": self._check_reference(link, event["idx"], receipt)},
            ], commit)

    def _matching_event(self, db, link, kind, candidate, before):
        return db.execute(
            """SELECT * FROM events WHERE run_id=? AND kind=? AND idx<?
               AND json_extract(data,'$.candidate_sha')=? ORDER BY idx DESC LIMIT 1""",
            (link["run_id"], kind, before, candidate),
        ).fetchone()

    def _check_reference(self, link, event_id, receipt):
        checks = receipt["candidate"]
        passed = sum(check["code"] == 0 for check in checks)
        return f"Run {link['run_id']} · verification {event_id} · {passed}/{len(checks)} checks passed"

    def _review(self, db, link, task, event, receipt):
        changes_requested = event["kind"] == "challenge"
        commit = receipt.get("candidate_sha" if changes_requested else "commit")
        if task["role"] != "reviewer" or commit != task["candidate"]:
            return
        verified = self._matching_event(db, link, "verification", commit, event["idx"])
        if not verified:
            return
        checks = json.loads(verified["data"])
        evidence = [{"kind": "check", "reference": self._check_reference(link, verified["idx"], checks)}]
        if changes_requested:
            reproduced = receipt.get("reproduction")
            if reproduced:
                evidence.append({"kind": "reproduction",
                                 "reference": f"{reproduced['name']} · exit {reproduced['code']}"})
            summary = receipt.get("finding") or "Reviewer requested changes"
            self._settle(db, link, task, "changes_requested", summary[:4000], evidence, commit)
            return
        accepted = self._matching_event(db, link, "review", commit, event["idx"])
        if accepted is None or accepted["idx"] <= verified["idx"] or not checks["passed"]:
            return
        if event["kind"] == "ci_ready":
            if receipt.get("ci") != "passed" or not receipt.get("ci_checks"):
                return
            evidence.append({"kind": "check", "reference": f"Required GitHub checks passed · event {event['idx']}"})
        draft = receipt.get("url")
        if draft:
            evidence.append({"kind": "artifact", "reference": draft[:400]})
        self._settle(db, link, task, "accepted", "Reviewer accepted the verified draft commit", evidence, commit)
