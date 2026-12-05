"""Compare recorded Send off runs without writing to their Factory ledgers."""

import argparse
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

from factory.accounts import reported_usage


SCOPE = ("attempt", "round", "stage")
WORKER = (*SCOPE, "role", "model", "route_id", "provider")
TERMINAL_EVENTS = {
    "builder": {"candidate", "rebuttal", "question", "helper_requested", "repository_narrowed",
                "repository_expanded", "repository_released", "budget_checkpoint"},
    "reviewer": {"review", "challenge", "check_reproduction_started"},
    "researcher": {"research"},
    "helper": {"helper_result"},
}
STOP_EVENTS = {"account_pause", "budget", "cancelled", "error", "infra_retry", "taken_over"}
CHECK = ("name", "code", "worker", "duration_ms")


class RunNotFound(LookupError):
    pass


def fields(row, keys):
    return {key: row[key] for key in keys if row.get(key) is not None}


def elapsed(start, finish):
    if not start or not finish:
        return None
    delta = datetime.fromisoformat(finish) - datetime.fromisoformat(start)
    return round(delta.total_seconds() * 1000)


def same(left, right):
    return None if left is None or right is None else left == right


def usage_totals(value):
    usage = reported_usage(value)
    cached, incoming = usage.get("cached_input_tokens"), usage.get("input_tokens")
    if cached is not None and incoming is not None and cached <= incoming:
        usage["uncached_input_tokens"] = incoming - cached
    return usage


def complete_usage(worker):
    if worker.get("timing_end") != "model_usage":
        return False
    requests = worker.get("model_requests")
    if requests is None:
        return worker.get("provider") != "neon"
    return requests > 0 and worker.get("usage_reports") == requests


def workers_for(events):
    workers, active, choice, route_at = [], None, {}, None
    for kind, at, data in events:
        if kind == "account_route":
            choice = fields(data, WORKER)
            route_at = at
        elif kind in {"session", "helper_session"}:
            details = fields(data, WORKER)
            role = details.get("role")
            routed = all(details.get(key) == choice[key] for key in ("attempt", "round") if key in choice)
            expected_role = choice.get("role")
            if expected_role:
                routed = routed and (role == expected_role or (expected_role == "repair" and role == "builder"))
            else:
                routed = routed and kind == "session" and role in {None, "builder", "repair", "reviewer"}
            route_to_session_ms = None
            if routed and route_at:
                details = {**choice, **details}
                if choice.get("role") == "repair" and details.get("role") == "builder":
                    details["role"] = "repair"
                route_to_session_ms = elapsed(route_at, at)
                route_at = None
            activity = data.get("activity") or {}
            active = {**details, "opened_at": at, "elapsed_ms": None,
                      "usage": reported_usage(activity), "route_to_session_ms": route_to_session_ms}
            if isinstance(skills := data.get("skills"), list):
                active["instructions_supplied"] = [fields(skill, ("name", "digest")) for skill in skills
                                                   if isinstance(skill, dict)]
            coverage = ("commands", "patches", "tool_calls", "subagents_started", "subagents_completed",
                        "subagent_input_tokens", "subagent_cached_input_tokens", "subagent_output_tokens",
                        "subagent_total_tokens", "subagents_usage_reported", "subagents_cache_reported",
                        "model_requests", "usage_reports",
                        "usage_samples", "last_request_tokens", "peak_request_tokens", "context_window")
            active.update(fields(activity, coverage))
            workers.append(active)
        elif kind == "model_usage":
            if active is None or any(key in active and data.get(key) != active[key] for key in SCOPE if key in data):
                details = fields(data, WORKER)
                if all(data.get(key) == choice[key] for key in ("attempt", "round", "model") if key in choice):
                    details = {**choice, **details}
                details.setdefault("role", {"build": "builder", "review": "reviewer"}.get(data.get("stage")))
                active = {**details, "opened_at": None, "elapsed_ms": None, "usage": {}}
                workers.append(active)
            if "model_requests" in active:
                # A later request without a usage report leaves token totals unchanged.
                active.setdefault("provider", "neon")
                active.pop("model_requests")
                active.pop("usage_reports", None)
            active.update(fields(data, ("model", "route_id", "provider", "model_requests", "usage_reports")))
            if isinstance(model := active.get("model"), str) and model.startswith("neon/"):
                active.setdefault("provider", "neon")
            active["usage"] = reported_usage(data.get("usage"))
            active["elapsed_ms"] = elapsed(active["opened_at"], at)
            active["completed_at"] = at
            active["timing_end"] = "model_usage"
            active = None
        elif active is not None:
            role = active.get("role") or ("reviewer" if active.get("stage") == "review" else "builder")
            end_events = TERMINAL_EVENTS.get("builder" if role == "repair" else role, set())
            if kind in end_events or kind in STOP_EVENTS:
                active["elapsed_ms"] = elapsed(active["opened_at"], at)
                active["completed_at"] = at
                active["timing_end"] = kind
                active = None
    return workers


def delivery_for(run, events):
    """Measure the final candidate, including waits between controller stages."""
    candidate = run.get("candidate_sha")
    delivery = {}
    if not candidate:
        return delivery
    for kind, at, data in events:
        if kind == "candidate" and data.get("candidate_sha") == candidate:
            delivery = {"candidate_at": at}
        elif kind == "verification_started" and data.get("candidate_sha") == candidate:
            delivery.setdefault("verification_started_at", at)
        elif kind == "verification" and data.get("candidate_sha") == candidate and data.get("passed") is True:
            delivery["verified_at"] = at
        elif kind == "review" and data.get("candidate_sha") == candidate and data.get("verdict") == "accept":
            delivery["accepted_at"] = at
        elif kind == "draft" and data.get("commit") == candidate:
            delivery.setdefault("draft_at", at)
            if not data.get("ci_required"):
                delivery.setdefault("ready_at", at)
        elif kind == "ci_ready" and data.get("candidate_sha") == candidate and data.get("commit") == candidate:
            delivery.setdefault("ready_at", at)
    for key, start, end in (
        ("candidate_to_verifier_ms", "candidate_at", "verification_started_at"),
        ("verification_to_review_acceptance_ms", "verified_at", "accepted_at"),
        ("draft_to_ready_ms", "draft_at", "ready_at"),
    ):
        duration = elapsed(delivery.get(start), delivery.get(end))
        if duration is not None and duration >= 0:
            delivery[key] = duration
    if ready := delivery.get("ready_at"):
        delivery["time_to_ready_ms"] = elapsed(run.get("created_at"), ready)
    return delivery


def verification_for(events, samples):
    receipts = []
    started = None
    for kind, at, data in events:
        if kind == "verification_started":
            started = at
        elif kind == "verification":
            receipt = fields(data, (*SCOPE, "base_sha", "candidate_sha", "passed", "duration_ms",
                                    "missing_regressions", "base_controls_deferred"))
            receipt["recorded_at"] = at
            if "duration_ms" in receipt:
                receipt["timing_source"] = "verification_receipt"
            elif started:
                receipt.update(duration_ms=elapsed(started, at), timing_source="verification_event_interval")
            started = None
            for key in ("base", "candidate"):
                receipt[key] = [fields(check, CHECK) for check in data.get(key, [])]
            receipts.append(receipt)
    durations = [duration for stage, duration in samples if stage == "verify"]
    if len(receipts) == len(durations) == 1 and "duration_ms" not in receipts[0]:
        receipts[0].update(duration_ms=durations[0], timing_source="stage_sample")
    return receipts


def read_run(path, run_id):
    uri = path.expanduser().resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as ledger:
        ledger.row_factory = sqlite3.Row
        ledger.execute("BEGIN")
        row = ledger.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise RunNotFound(run_id)
        run = dict(row)
        project = dict(ledger.execute("SELECT * FROM projects WHERE id=?", (run["project_id"],)).fetchone())
        events = [(kind, at, json.loads(data)) for kind, at, data in ledger.execute(
            "SELECT kind,created_at,data FROM events WHERE run_id=? ORDER BY idx", (run_id,))]
        samples = []
        if "run_id" in {row["name"] for row in ledger.execute("PRAGMA table_info(stage_samples)")}:
            samples = ledger.execute("SELECT stage,elapsed_ms FROM stage_samples WHERE run_id=? ORDER BY id",
                                     (run_id,)).fetchall()

    stages = defaultdict(lambda: {"samples": 0, "elapsed_ms": 0})
    for stage, duration in samples:
        stages[stage]["samples"] += 1
        stages[stage]["elapsed_ms"] += duration
    workers = workers_for(events)
    totals, coverage, complete_coverage = defaultdict(int), defaultdict(int), defaultdict(int)
    for worker in workers:
        worker["usage"] = usage_totals(worker["usage"])
        completed = complete_usage(worker)
        for token, count in worker["usage"].items():
            totals[token] += count
            coverage[token] += 1
            complete_coverage[token] += completed

    verification = verification_for(events, samples)
    reviews = []
    for kind, at, data in events:
        if kind in {"review", "challenge"}:
            receipt = {"event": kind, "recorded_at": at,
                       **fields(data, (*SCOPE, "base_sha", "candidate_sha", "verdict"))}
            if data.get("reproduction"):
                receipt["reproduction"] = fields(data["reproduction"], CHECK)
            reviews.append(receipt)
    draft = json.loads(run.get("pr") or "null")
    if draft:
        checks = [fields(check, ("name", "app_id", "run_id", "state", "conclusion", "head_sha"))
                  for check in draft.get("ci_checks") or []]
        draft = {**fields(draft, ("number", "state", "is_draft", "base_sha", "commit", "ci", "ci_required")),
                 "head_matches_candidate": same(draft.get("commit"), run.get("candidate_sha")),
                 "base_matches_run": same(draft.get("base_sha"), run.get("base_sha")),
                 "ci_checks": checks}
        verified = next((entry for entry in reversed(verification)
                         if same(entry.get("candidate_sha"), draft.get("commit")) is True), None)
        draft["head_has_passing_verification"] = verified.get("passed") if verified else None
        draft["base_matches_verification"] = same(draft.get("base_sha"), (verified or {}).get("base_sha"))
        ci_head = draft.get("commit") if draft.get("ci") != "stale" and any(
            type(check.get("run_id")) is int and check["run_id"] > 0 for check in checks
        ) else None
        draft["recorded_ci_head_sha"] = ci_head
        draft["ci_head_matches_candidate"] = same(ci_head, run.get("candidate_sha"))

    pinned = next((data for kind, _, data in reversed(events) if kind == "pinned"), {})
    plan = {**fields(project, ("id", "mode", "status", "approved_revision", "profile", "profile_signature",
                              "approved_checks_sha256")), **fields(pinned, ("plan_revision",))}
    tasks = json.loads(project.get("tasks") or "[]")
    task = next((task for task in tasks if task["key"] == run["task_key"]), None)
    if tasks:
        content = {**fields(project, ("mode", "stack", "goal", "title")), "tasks": tasks}
        plan["content_sha256"] = sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
    if task is not None:
        plan["task_sha256"] = sha256(json.dumps(task, sort_keys=True).encode()).hexdigest()
    last_event_at = events[-1][1] if events else None
    return {
        **fields(run, ("id", "task_key", "state", "attempt", "round", "base_sha", "candidate_sha", "budget_stage",
                       "created_at")),
        "plan": plan, "workers": workers, "usage_tokens": dict(totals), "workers_reporting_tokens": dict(coverage),
        "workers_with_complete_usage": dict(complete_coverage),
        "verification": verification, "reviews": reviews, "draft": draft, "stage_processing": dict(stages),
        "delivery": delivery_for(run, events),
        "recorded_wall_ms": elapsed(run.get("created_at"), last_event_at),
        "timeline": [{"event": kind, "at": at, **fields(data, (*SCOPE, "role", "base_sha", "candidate_sha", "verdict"))}
                     for kind, at, data in events],
    }


def comparison(before, after):
    old_wall, new_wall = before["recorded_wall_ms"], after["recorded_wall_ms"]
    old_stages, new_stages = before["stage_processing"], after["stage_processing"]
    counts = {}
    for key, new_count in after["usage_tokens"].items():
        if all(run["workers_with_complete_usage"].get(key) == len(run["workers"]) for run in (before, after)):
            counts[key] = new_count - before["usage_tokens"][key]
    return {
        "same_plan_content": same(before["plan"].get("content_sha256"), after["plan"].get("content_sha256")),
        "same_task": same(before["plan"].get("task_sha256"), after["plan"].get("task_sha256")),
        "same_approved_checks": same(before["plan"].get("approved_checks_sha256"),
                                     after["plan"].get("approved_checks_sha256")),
        "same_base": same(before.get("base_sha"), after.get("base_sha")),
        "same_candidate": same(before.get("candidate_sha"), after.get("candidate_sha")),
        "recorded_wall_delta_ms": new_wall - old_wall if old_wall is not None and new_wall is not None else None,
        "stage_processing_delta_ms": {stage: new_stages[stage]["elapsed_ms"] - old_stages[stage]["elapsed_ms"]
                                      for stage in sorted(old_stages.keys() & new_stages.keys())},
        "reported_token_delta": counts,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pairs", nargs="+", metavar="DB RUN_ID", help="one or two database and run ID pairs")
    args = parser.parse_args()
    if len(args.pairs) not in (2, 4) or not all(re.fullmatch(r"[0-9a-f]{12}", run_id) for run_id in args.pairs[1::2]):
        parser.error("Provide one or two database paths, each followed by a 12-character lowercase hexadecimal run ID")
    try:
        runs = [read_run(Path(db), run_id) for db, run_id in zip(args.pairs[::2], args.pairs[1::2])]
    except RunNotFound as error:
        parser.error(f"Run {error.args[0]} was not found")
    except (OSError, sqlite3.Error, ValueError, TypeError):
        parser.error("Cannot read a compatible Factory SQLite ledger")
    result = {"runs": runs}
    if len(runs) == 2:
        result["comparison"] = comparison(*runs)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
