"""Operator-owned GitHub check identities and exact-commit receipt classification."""
import re


def required_checks(config):
    checks = config.get("required_ci_checks", [])
    if not isinstance(checks, list) or len(checks) > 12:
        raise ValueError("Configure up to twelve required GitHub checks")
    result = []
    for check in checks:
        if not isinstance(check, dict) or set(check) != {"name", "app_id"}:
            raise ValueError("Each required GitHub check needs a name and an app_id")
        name, app_id = check["name"], check["app_id"]
        if (not isinstance(name, str) or not re.fullmatch(r"[^\x00-\x1f\x7f]{1,200}", name)
                or not name.strip() or type(app_id) is not int or app_id <= 0 or check in result):
            raise ValueError("Required GitHub check identities must be valid and unique")
        result.append({"name": name, "app_id": app_id})
    return result


def check_receipt(rule, page, commit):
    receipt = {**rule, "state": "infra"}
    if not isinstance(page, dict):
        return receipt
    runs = page.get("check_runs")
    if (not isinstance(runs, list) or type(page.get("total_count")) is not int
            or len(runs) != page["total_count"] or not all(isinstance(run, dict) for run in runs)):
        return receipt
    matching = [run for run in runs if run.get("name") == rule["name"]
                and isinstance(run.get("app"), dict) and type(run["app"].get("id")) is int
                and run["app"]["id"] == rule["app_id"]]
    if not matching:
        return {**receipt, "state": "missing"}
    if len(matching) != 1:
        return receipt
    run, = matching
    if run.get("head_sha") != commit or type(run.get("id")) is not int or run["id"] < 1:
        return receipt
    receipt["run_id"] = run["id"]
    status, conclusion = run.get("status"), run.get("conclusion")
    if status in ("queued", "in_progress", "waiting", "pending", "requested") and conclusion is None:
        receipt["state"] = "pending"
    elif status == "completed":
        if conclusion == "success":
            receipt["state"] = "passed"
        elif conclusion == "failure":
            receipt["state"] = "failed"
        elif conclusion in ("neutral", "skipped", "cancelled", "timed_out", "action_required", "stale", "startup_failure"):
            receipt.update(state="blocked", conclusion=conclusion)
    return receipt


def combined_state(checks):
    states = {check["state"] for check in checks}
    return next(state for state in ("infra", "blocked", "missing", "pending", "failed", "passed") if state in states)


def repeated_failed_check(previous, current):
    """Return evidence only for a distinct failed execution on the same pinned draft."""
    if (previous.get("ci") != "failed" or current.get("ci") != "failed"
            or {k: v for k, v in previous.items() if k != "ci_checks"}
            != {k: v for k, v in current.items() if k != "ci_checks"}):
        return None
    before, after = previous["ci_checks"], current["ci_checks"]
    if len(before) != len(after):
        return None
    proof = None
    for old, new in zip(before, after):
        if old == new:
            continue
        if (old["state"] != "failed" or new["state"] != "failed"
                or (old["name"], old["app_id"]) != (new["name"], new["app_id"])
                or type(old.get("run_id")) is not int or type(new.get("run_id")) is not int
                or old["run_id"] == new["run_id"]):
            return None
        proof = {"name": new["name"], "app_id": new["app_id"], "run_ids": [old["run_id"], new["run_id"]]}
    return proof
