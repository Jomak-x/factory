"""Durable task threads, fenced claims, and approved investigations."""
import json
import time
from uuid import uuid4

from .engine import Conflict, iso, json_dump
from .investigation import COMMIT, SWEEP_SECONDS, SnapshotError, investigate, scopes_for

ROLES = ("investigator", "builder", "reviewer")
NEXT_ROLE = {
    ("investigator", "ready"): "builder",
    ("builder", "ready"): "reviewer",
    ("reviewer", "accepted"): None,
    ("reviewer", "changes_requested"): "builder",
}
EVIDENCE_KINDS = {"reproduction", "commit", "check", "artifact"}
MAX_TASKS = 100
MAX_MESSAGES = 200
MAX_SWARMS = 20
SCHEMA = """
    CREATE TABLE IF NOT EXISTS collaboration_tasks (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, scope TEXT NOT NULL,
        title TEXT NOT NULL, description TEXT NOT NULL, dependencies TEXT NOT NULL,
        role TEXT, candidate TEXT, builder TEXT, request_id TEXT,
        holder TEXT, expires REAL, fence INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE(owner,scope,request_id)
    );
    CREATE INDEX IF NOT EXISTS collaboration_task_scope ON collaboration_tasks(owner,scope);
    CREATE TABLE IF NOT EXISTS collaboration_notes (
        id INTEGER PRIMARY KEY, task_id TEXT NOT NULL REFERENCES collaboration_tasks(id),
        actor TEXT NOT NULL, kind TEXT NOT NULL, message TEXT NOT NULL, data TEXT NOT NULL,
        request_id TEXT, created_at TEXT NOT NULL, UNIQUE(task_id,request_id)
    );
    CREATE INDEX IF NOT EXISTS collaboration_note_thread ON collaboration_notes(task_id,id);
    CREATE TABLE IF NOT EXISTS collaboration_links (
        task_id TEXT PRIMARY KEY REFERENCES collaboration_tasks(id),
        request_id TEXT NOT NULL UNIQUE, project_id TEXT UNIQUE REFERENCES projects(id),
        task_key TEXT NOT NULL, snapshot TEXT NOT NULL, investigation TEXT NOT NULL,
        seen_event INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS collaboration_swarms (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, scope TEXT NOT NULL, actor TEXT NOT NULL,
        commit_sha TEXT NOT NULL, scopes TEXT NOT NULL, state TEXT NOT NULL, report TEXT,
        expires REAL, generation INTEGER NOT NULL DEFAULT 0, request_id TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(owner,scope,request_id)
    );
    CREATE INDEX IF NOT EXISTS collaboration_swarm_queue ON collaboration_swarms(state,expires);
    CREATE TABLE IF NOT EXISTS collaboration_approvals (
        swarm_id TEXT NOT NULL REFERENCES collaboration_swarms(id),
        finding_id TEXT NOT NULL, task_id TEXT NOT NULL REFERENCES collaboration_tasks(id),
        PRIMARY KEY(swarm_id,finding_id)
    );
"""


def clean_text(value, limit, label):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise ValueError(f"Enter {label} using 1–{limit} characters")
    return value.strip()


def identifier(value, label):
    value = clean_text(value, 200, label)
    if not value.isprintable():
        raise ValueError(f"Use a printable {label}")
    return value


def exact_commit(value):
    if not isinstance(value, str) or not COMMIT.fullmatch(value):
        raise ValueError("Provide a full Git commit ID")
    return value


def ref_list(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 8:
        raise ValueError("Provide between one and eight evidence references")
    normalized = []
    for entry in value:
        if (not isinstance(entry, dict) or not isinstance(entry.get("kind"), str) or
                entry["kind"] not in EVIDENCE_KINDS):
            raise ValueError("Use reproduction, commit, check, or artifact evidence")
        normalized.append({
            "kind": entry["kind"],
            "reference": clean_text(entry.get("reference"), 400, "an evidence reference"),
        })
    return normalized


def required_lease(seconds):
    if type(seconds) is not int or not 15 <= seconds <= 300:
        raise ValueError("Choose a lease between 15 and 300 seconds")
    return seconds


class Collaboration:
    """All access is scoped by identities resolved by the authenticated host."""

    def __init__(self, controller, clock=time.time):
        self.controller = controller
        self.connect = controller.connect
        self.clock = clock
        with self.connect() as db:
            db.executescript(SCHEMA)

    def _task(self, db, owner, scope, task_id):
        row = db.execute(
            """SELECT task.*, link.project_id, link.task_id IS NOT NULL AS managed
               FROM collaboration_tasks task LEFT JOIN collaboration_links link ON link.task_id=task.id
               WHERE task.owner=? AND task.scope=? AND task.id=?""",
            (owner, scope, task_id),
        ).fetchone()
        if row is None:
            raise KeyError("Unknown board task")
        return row

    def _tasks(self, db, owner, scope):
        return db.execute(
            """SELECT task.*, link.project_id, link.task_id IS NOT NULL AS managed
               FROM collaboration_tasks task LEFT JOIN collaboration_links link ON link.task_id=task.id
               WHERE task.owner=? AND task.scope=? ORDER BY task.rowid""",
            (owner, scope),
        ).fetchall()

    def _project_task(self, row, roles, now):
        dependencies = json.loads(row["dependencies"])
        blocked_by = [item for item in dependencies if roles.get(item, "missing") is not None]
        claim = None
        if row["holder"] and row["expires"] > now:
            claim = {"actor": row["holder"], "expires_at": row["expires"], "fence": row["fence"]}
            if row["role"] == "builder":
                claim["workspace_key"] = f"{row['id']}-{row['fence']}"
        state = "completed" if row["role"] is None else (
            "claimed" if claim else "waiting" if blocked_by else "ready"
        )
        return {
            "id": row["id"], "title": row["title"], "description": row["description"],
            "role": row["role"], "candidate": row["candidate"], "created_at": row["created_at"],
            "updated_at": row["updated_at"], "depends": dependencies, "blocked_by": blocked_by,
            "state": state, "claim": claim, "project_id": row["project_id"],
            "linked": bool(row["managed"]),
        }

    def _notes(self, db, task_id):
        rows = db.execute(
            "SELECT * FROM collaboration_notes WHERE task_id=? ORDER BY id DESC LIMIT ?",
            (task_id, MAX_MESSAGES),
        ).fetchall()
        return [
            {"id": row["id"], "actor": row["actor"], "kind": row["kind"],
             "message": row["message"], "data": json.loads(row["data"]), "created_at": row["created_at"]}
            for row in reversed(rows)
        ]

    def _note(self, db, task_id, actor, kind, message, *, request_id=None, **data):
        db.execute(
            """INSERT INTO collaboration_notes(task_id,actor,kind,message,data,request_id,created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (task_id, actor, kind, message, json_dump(data), request_id, iso()),
        )

    def _swarm(self, db, row):
        approved = {
            item["finding_id"]: item["task_id"] for item in db.execute(
                "SELECT finding_id,task_id FROM collaboration_approvals WHERE swarm_id=?", (row["id"],),
            )
        }
        report = json.loads(row["report"]) if row["report"] else {}
        for finding in report.get("findings", []):
            finding["approved_task_id"] = approved.get(finding["id"])
        return {
            "id": row["id"], "actor": row["actor"], "commit": row["commit_sha"],
            "scopes": json.loads(row["scopes"]), "state": row["state"],
            "created_at": row["created_at"], "updated_at": row["updated_at"],
            "reports": report.get("reports", []), "findings": report.get("findings", []),
            "note": report.get("note"),
        }

    def task_scopes(self, owner):
        owner = identifier(owner, "owner")
        with self.connect() as db:
            return [row["scope"] for row in db.execute(
                "SELECT scope FROM collaboration_tasks WHERE owner=? GROUP BY scope ORDER BY MIN(rowid)", (owner,),
            )]

    def state(self, owner, scope, task_id=None):
        owner, scope = identifier(owner, "owner"), identifier(scope, "board scope")
        if task_id is not None:
            task_id = identifier(task_id, "task ID")
        with self.connect() as db:
            db.execute("BEGIN")
            rows = self._tasks(db, owner, scope)
            now = self.clock()
            roles = {row["id"]: row["role"] for row in rows}
            tasks = {row["id"]: self._project_task(row, roles, now) for row in rows}
            if task_id is not None and task_id not in tasks:
                raise KeyError("Unknown board task")
            thread = ({"task": tasks[task_id], "notes": self._notes(db, task_id)}
                      if task_id is not None else None)
            swarms = [
                self._swarm(db, row) for row in db.execute(
                    """SELECT * FROM collaboration_swarms WHERE owner=? AND scope=?
                       ORDER BY rowid DESC""", (owner, scope),
                )
            ]
            return {"tasks": list(tasks.values()), "thread": thread, "swarms": swarms}

    def _create(self, db, owner, scope, actor, payload):
        title = clean_text(payload.get("title"), 100, "a task title")
        description = clean_text(payload.get("description"), 4000, "a task description")
        depends = payload.get("depends", [])
        if not isinstance(depends, list) or len(depends) > 12:
            raise ValueError("Choose up to 12 dependencies from this board")
        depends = list(dict.fromkeys(identifier(dep, "task ID") for dep in depends))
        request_id = payload.get("request_id")
        rows = self._tasks(db, owner, scope)
        existing = next((row for row in rows if request_id and row["request_id"] == request_id), None)
        if existing:
            if (existing["title"], existing["description"], json.loads(existing["dependencies"])) != (
                title, description, depends,
            ):
                raise Conflict("This request ID already created a different task")
            return existing["id"]
        if len(rows) >= MAX_TASKS:
            raise Conflict("This board reached its task limit")
        if not set(depends) <= {row["id"] for row in rows}:
            raise ValueError("Dependencies must already exist on the same board")
        task_id, now = uuid4().hex[:16], iso()
        db.execute(
            """INSERT INTO collaboration_tasks(id,owner,scope,title,description,dependencies,
               role,request_id,created_at,updated_at) VALUES(?,?,?,?,?,?,'investigator',?,?,?)""",
            (task_id, owner, scope, title, description, json_dump(depends), request_id, now, now),
        )
        self._note(db, task_id, actor, "created", "Created an investigation task")
        return task_id

    def _claim(self, db, owner, scope, actor, row, payload, now):
        role = payload.get("role")
        lease = required_lease(payload.get("lease_seconds", 180))
        if role not in ROLES or role != row["role"]:
            raise Conflict("This task is not ready for that role")
        if role == "reviewer" and row["builder"] == actor:
            raise Conflict("Review must use a different actor from the builder")
        if any(self._task(db, owner, scope, dep)["role"] for dep in json.loads(row["dependencies"])):
            raise Conflict("Complete this task's dependencies before claiming it")
        if row["holder"] and row["expires"] > now:
            if row["holder"] == actor:
                return
            raise Conflict("Another actor holds this task")
        if role == "builder" and not row["managed"] and self.controller.repository_write_reservations:
            if self.controller.worker_fenced(db) or self.controller.repository_writers(db, now=now):
                raise Conflict("Another task holds the repository for editing")
        fence = row["fence"] + 1
        db.execute(
            "UPDATE collaboration_tasks SET holder=?,expires=?,fence=?,updated_at=? WHERE id=?",
            (actor, now + lease, fence, iso(), row["id"]),
        )
        self._note(db, row["id"], actor, "claimed", f"Claimed {role} work", role=role, fence=fence)

    def _settle(self, db, actor, row, payload, now):
        action, fence = payload["action"], payload.get("fence")
        if (type(fence) is not int or row["holder"] != actor or row["fence"] != fence or
                row["expires"] is None or row["expires"] <= now):
            raise Conflict("This claim has expired or another actor holds it")
        if action == "heartbeat":
            expires = now + required_lease(payload.get("lease_seconds", 180))
            db.execute("UPDATE collaboration_tasks SET expires=?,updated_at=? WHERE id=?",
                       (expires, iso(), row["id"]))
            return
        if action == "release":
            db.execute("UPDATE collaboration_tasks SET holder=NULL,expires=NULL,updated_at=? WHERE id=?",
                       (iso(), row["id"]))
            self._note(db, row["id"], actor, "released", "Released the claim", fence=fence)
            return
        outcome = payload.get("outcome")
        role = row["role"]
        if not isinstance(outcome, str) or (role, outcome) not in NEXT_ROLE:
            raise ValueError("Choose a valid outcome for the claimed role")
        evidence = ref_list(payload.get("evidence"))
        summary = clean_text(payload.get("summary"), 4000, "a handoff summary")
        candidate, builder = row["candidate"], row["builder"]
        if role == "builder":
            candidate, builder = exact_commit(payload.get("commit")), actor
            if {"commit", "check"} - {item["kind"] for item in evidence}:
                raise ValueError("Give commit and check evidence for the candidate")
        if role == "reviewer":
            if exact_commit(payload.get("commit")) != candidate:
                raise Conflict("Review evidence must refer to the current candidate")
            if not any(item["kind"] == "check" for item in evidence):
                raise ValueError("Give a check receipt for this review")
        if role == "investigator" and not any(item["kind"] == "reproduction" for item in evidence):
            raise ValueError("Give reproducible evidence for the builder")
        db.execute(
            """UPDATE collaboration_tasks SET role=?,candidate=?,builder=?,holder=NULL,
               expires=NULL,updated_at=? WHERE id=?""",
            (NEXT_ROLE[role, outcome], candidate, builder, iso(), row["id"]),
        )
        self._note(db, row["id"], actor, "handoff", summary, role=role, fence=fence,
                   outcome=outcome, evidence=evidence, commit=candidate)

    def _reply(self, db, task_id, actor, payload):
        message = clean_text(payload.get("message"), 4000, "a reply")
        key = payload.get("request_id")
        previous = db.execute(
            "SELECT actor,message FROM collaboration_notes WHERE task_id=? AND request_id=?",
            (task_id, key),
        ).fetchone()
        if previous:
            if (previous["actor"], previous["message"]) != (actor, message):
                raise Conflict("This request ID already added a different reply")
            return
        count = db.execute(
            "SELECT COUNT(*) AS total FROM collaboration_notes WHERE task_id=? AND kind='reply'",
            (task_id,),
        ).fetchone()["total"]
        if count >= MAX_MESSAGES:
            raise Conflict("This task reached its reply limit")
        self._note(db, task_id, actor, "reply", message, request_id=key)
        db.execute("UPDATE collaboration_tasks SET updated_at=? WHERE id=?", (iso(), task_id))

    def _start_swarm(self, db, owner, scope, actor, payload):
        commit = exact_commit(payload.get("commit"))
        scopes = scopes_for(payload.get("scopes"))
        key = payload.get("request_id")
        rows = db.execute(
            "SELECT * FROM collaboration_swarms WHERE owner=? AND scope=?", (owner, scope),
        ).fetchall()
        for row in rows:
            same_input = row["commit_sha"] == commit and json.loads(row["scopes"]) == scopes
            if key and row["request_id"] == key:
                if not same_input:
                    raise Conflict("This request ID already started a different investigation")
                return self._swarm(db, row)
            if row["state"] in {"queued", "running"}:
                if same_input:
                    return self._swarm(db, row)
                raise Conflict("Wait for the pending investigation on this board")
        if len(rows) >= MAX_SWARMS:
            raise Conflict("This board reached its investigation limit")
        swarm_id, now = uuid4().hex[:16], iso()
        db.execute(
            """INSERT INTO collaboration_swarms(id,owner,scope,actor,commit_sha,scopes,state,
               request_id,created_at,updated_at) VALUES(?,?,?,?,?,?,'queued',?,?,?)""",
            (swarm_id, owner, scope, actor, commit, json_dump(scopes), key, now, now),
        )
        row = db.execute("SELECT * FROM collaboration_swarms WHERE id=?", (swarm_id,)).fetchone()
        self.controller.wakeup.set()
        return self._swarm(db, row)

    def _approve_finding(self, db, owner, scope, actor, payload):
        swarm_id = identifier(payload.get("swarm_id"), "investigation ID")
        finding_id = identifier(payload.get("finding_id"), "finding ID")
        swarm = db.execute(
            "SELECT report FROM collaboration_swarms WHERE id=? AND owner=? AND scope=?",
            (swarm_id, owner, scope),
        ).fetchone()
        findings = json.loads(swarm["report"]).get("findings", []) if swarm and swarm["report"] else []
        finding = next((item for item in findings if item["id"] == finding_id), None)
        if finding is None:
            raise KeyError("Unknown investigation finding")
        previous = db.execute(
            "SELECT task_id FROM collaboration_approvals WHERE swarm_id=? AND finding_id=?",
            (swarm_id, finding_id),
        ).fetchone()
        if previous:
            return previous["task_id"]
        task_id = self._create(db, owner, scope, actor, {
            "title": finding["title"],
            "description": (f"Investigate {finding['path']} line {finding['line']} at "
                            f"{finding['commit']}. Compare the source line's SHA-256 with "
                            f"{finding['line_sha256']} before acting."),
        })
        self._note(db, task_id, actor, "approved", "Approved an investigation finding", finding=finding)
        db.execute(
            "INSERT INTO collaboration_approvals(swarm_id,finding_id,task_id) VALUES(?,?,?)",
            (swarm_id, finding_id, task_id),
        )
        return task_id

    def act(self, owner, scope, actor, payload, *, operator=False):
        owner, scope, actor = (identifier(owner, "owner"), identifier(scope, "board scope"),
                               identifier(actor, "actor"))
        if not isinstance(payload, dict):
            raise ValueError("Send a board action")
        action = payload.get("action")
        if action in ("create", "start_swarm", "approve_finding") and not operator:
            raise Conflict("This action requires approval from the board operator")
        if payload.get("request_id") is not None:
            payload = {**payload, "request_id": identifier(payload["request_id"], "request ID")}
        with self.connect(True) as db:
            if action == "start_swarm":
                return {"swarm": self._start_swarm(db, owner, scope, actor, payload)}
            if action == "approve_finding":
                task_id = self._approve_finding(db, owner, scope, actor, payload)
            elif action == "create":
                task_id = self._create(db, owner, scope, actor, payload)
            elif action in ("reply", "claim", "heartbeat", "release", "handoff"):
                task_id = identifier(payload.get("task_id"), "task ID")
                row = self._task(db, owner, scope, task_id)
                if row["managed"] and action != "reply":
                    raise Conflict("This task gets claim and handoff updates from its Factory run")
                if action == "reply":
                    self._reply(db, task_id, actor, payload)
                elif action == "claim":
                    self._claim(db, owner, scope, actor, row, payload, self.clock())
                else:
                    self._settle(db, actor, row, payload, self.clock())
                    if row["role"] == "builder" and action in ("release", "handoff"):
                        self.controller.wakeup.set()
            else:
                raise ValueError("Unknown board action")
            rows = self._tasks(db, owner, scope)
            roles = {row["id"]: row["role"] for row in rows}
            task = self._task(db, owner, scope, task_id)
            return {"task": self._project_task(task, roles, self.clock())}

    def step_swarm(self):
        """Claim one job and publish its findings only if this attempt still owns it."""
        with self.connect(True) as db:
            now = self.clock()
            row = db.execute(
                """SELECT * FROM collaboration_swarms WHERE state='queued'
                   OR (state='running' AND expires<=?) ORDER BY rowid LIMIT 1""", (now,),
            ).fetchone()
            if row is None:
                return False
            generation = row["generation"] + 1
            db.execute(
                """UPDATE collaboration_swarms SET state='running',generation=?,expires=?,
                   updated_at=? WHERE id=?""", (generation, now + SWEEP_SECONDS + 15, iso(), row["id"]),
            )
        try:
            result = investigate(self.controller.repo, row["commit_sha"], json.loads(row["scopes"]))
        except SnapshotError as error:
            result = {"state": "failed", "note": str(error)}
        with self.connect(True) as db:
            db.execute(
                """UPDATE collaboration_swarms SET state=?,report=?,expires=NULL,updated_at=?
                   WHERE id=? AND generation=? AND state='running'""",
                (result["state"], json_dump(result), iso(), row["id"], generation),
            )
        return True
