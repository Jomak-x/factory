"""Operator-owned GitHub check identities and exact-commit receipt classification."""
import re


CODERABBIT_RULE = {"name": "CodeRabbit", "app_id": 347564}


class PendingReviewEvidence(RuntimeError):
    """The fresh pre-write review check did not authorize a merge."""

    def __init__(self, message, receipt):
        super().__init__(message)
        self.receipt = receipt


def required_checks(config):
    checks = config.get("required_ci_checks", [])
    if not isinstance(checks, list) or len(checks) > 12:
        raise ValueError("Configure up to twelve required GitHub checks")
    result = []
    for check in checks:
        if not isinstance(check, dict):
            raise ValueError("Each required GitHub check needs a name and an app_id")
        if "repair_findings" in check:
            if check != {**CODERABBIT_RULE, "repair_findings": True} or check["repair_findings"] is not True:
                raise ValueError("Inline finding repair requires the exact CodeRabbit check and an explicit true opt-in")
        elif set(check) != {"name", "app_id"}:
            raise ValueError("Each required GitHub check needs a name and an app_id")
        name, app_id = check["name"], check["app_id"]
        if (not isinstance(name, str) or not re.fullmatch(r"[^\x00-\x1f\x7f]{1,200}", name)
                or not name.strip() or type(app_id) is not int or app_id <= 0
                or any((name, app_id) == (r["name"], r["app_id"]) for r in result)):
            raise ValueError("Required GitHub check identities must be valid and unique")
        result.append(dict(check))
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


def coderabbit_result(receipt, page, pr):
    """A successful check reports completion even when the review itself has findings."""
    if receipt["state"] not in {"passed", "blocked"}:
        return None
    run = next(r for r in page["check_runs"] if r["id"] == receipt["run_id"]
               and r["name"] == receipt["name"] and r["app"]["id"] == receipt["app_id"])
    linked = run.get("pull_requests")
    if not isinstance(linked, list) or not any(
        isinstance(item, dict) and type(item.get("number")) is int and item["number"] == pr["number"]
        and isinstance(item.get("head"), dict) and item["head"].get("sha") == pr["commit"]
        and isinstance(item.get("base"), dict) and item["base"].get("sha") == pr["base_sha"]
        for item in linked
    ):
        return "unknown"
    output = run.get("output")
    if not isinstance(output, dict):
        output = {}
    title, summary = output.get("title"), output.get("summary")
    if receipt.get("conclusion") == "skipped" or title in (
        "Review skipped", "Review paused", "No files to review", "Too many files to review", "Incremental review skipped",
    ):
        return "skipped"
    if (receipt["state"] == "passed" and title == "Finished" and isinstance(summary, str)
            and summary.partition("\n")[0].rstrip() == "Result: Success - Review completed"):
        return "completed"
    return "unknown"


def repair_source(pr):
    if pr.get("ci") == "failed":
        return "check"
    review = pr.get("external_review") or {}
    if pr.get("ci") == "blocked" and review.get("state") == "findings" and review.get("inline_findings"):
        return "review"
    return None


def awaiting_review_read(pr):
    checks = pr.get("ci_checks") or []
    review = (pr.get("external_review") or {}).get("state")
    if pr.get("ci") == "blocked" and review in {"skipped", "unknown"}:
        return bool(checks) and all(check["state"] == "passed" or (
            check["name"] == CODERABBIT_RULE["name"] and check["app_id"] == CODERABBIT_RULE["app_id"]
            and check.get("conclusion") == "skipped") for check in checks)
    pending = [check for check in checks if check["state"] != "passed"]
    return (pr.get("ci") == "pending" and len(pending) == 1 and pending[0]["state"] == "pending"
            and all(pending[0].get(key) == value for key, value in CODERABBIT_RULE.items()))


def external_review_message(pr, *, repairable=False):
    review = pr.get("external_review") or {}
    if pr.get("ci") != "blocked":
        return None
    state = review.get("state")
    if state == "findings":
        if review.get("walkthrough_id"):
            return (f"CodeRabbit retained architecture findings for {pr['commit'][:12]}. "
                    f"Inspect {pr['url']}#issuecomment-{review['walkthrough_id']}, then rerun the review and sync.")
        action = "Resolve addressed inline threads on GitHub and sync. A body-only finding holds this head."
        if repairable and pr.get("is_draft") is False:
            action = ("Resolve addressed threads on GitHub and sync. To request a scoped repair, "
                      "return this PR to draft on GitHub and sync.")
        return (f"CodeRabbit has unresolved findings for {pr['commit'][:12]}. "
                f"Inspect {pr['url']}#pullrequestreview-{review['review_id']}. "
                f"{action}")
    if state in {"skipped", "unknown"}:
        status = "skipped its review" if state == "skipped" else "has no confirmed review result"
        return f"CodeRabbit {status} for {pr['commit'][:12]}. Check or rerun its review, then sync {pr['url']}."
    return None
