"""Read-only GitHub review evidence pinned to the reviewed revision."""

from datetime import datetime
from hashlib import sha256
import re
from time import monotonic
from urllib.parse import parse_qs

from .gitops import TransientFailure


PAGE_SIZE = 30
MAX_PAGES = 4
MAX_ITEMS = 40
MAX_TEXT_BYTES = 64 * 1024
REVIEW_TIMEOUT = 35  # Leave time for the native chat bridge to return its 45-second response.
CODERABBIT_ID = 136622811
REVIEW_STATES = ("APPROVED", "CHANGES_REQUESTED", "COMMENTED")
RABBIT_PROMPT = re.compile(r"<!-- ai-agent-prompt:start -->.*?<!-- ai-agent-prompt:end -->", re.DOTALL)
RABBIT_FOOTER = re.compile(r"<details>\s*<summary>[^<>\r\n]*?(?:Prompt to fix all issues|Review info)</summary>")
HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


class StaleReviewFeedback(RuntimeError):
    """The selected pull request revision changed before the evidence could be read."""


def github_timeout(deadline, maximum=20):
    if deadline is None:
        return maximum
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TransientFailure("The GitHub review feedback request exceeded its time budget")
    return min(maximum, remaining)


def last_page(link):
    match = re.search(r'<([^>]+)>;\s*rel="last"', link)
    if match:
        # Use only the page number. Requests always target the configured repository.
        pages = parse_qs(match[1].partition("?")[2]).get("page", [])
        if len(pages) == 1 and re.fullmatch(r"[1-9][0-9]{0,8}", pages[0]):
            return int(pages[0])
    return None


def valid_id(value):
    return type(value) is int and 0 < value < 2**63


def object_field(data, key):
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, dict) else {}


def identity(user, login_pattern):
    login = user.get("login")
    actor_id = user.get("id")
    if not valid_id(actor_id) or not isinstance(login, str):
        return None
    if (actor_id == CODERABBIT_ID and user.get("type") == "Bot"
            and login.casefold() == "coderabbitai[bot]"):
        return "coderabbit", login
    if user.get("type") == "User" and login_pattern.fullmatch(login):
        return "github", login
    return None


def review_text(body, source):
    if not isinstance(body, str):
        return ""
    if source == "coderabbit":
        # Keep visible findings outside the diff, including architecture findings.
        body = RABBIT_PROMPT.sub("", body)
        match = RABBIT_FOOTER.search(body)
        if match:
            body = body[:match.start()]
        body = HTML_COMMENT.sub("", body)
    return body.strip()


def inline_path(value):
    return (isinstance(value, str) and len(value) <= 4096
            and all(part not in ("", ".", "..") for part in value.split("/"))
            and not any(ord(char) < 32 or char == "\\" for char in value))


# REST review comments have no resolution flag. Match GitHub's thread roots to the
# exact review/comment IDs already checked by the REST reader.
THREADS = """query($owner:String!, $repo:String!, $number:Int!) {
  repository(owner:$owner, name:$repo) { nameWithOwner databaseId pullRequest(number:$number) {
    number headRefOid reviewThreads(last:100) { pageInfo { hasPreviousPage } nodes {
      isResolved isOutdated comments(first:1) { nodes { id } }
    } }
  } }
}"""
INLINE_ROW = re.compile(r"<li><!-- actionable-inline:[0-9a-f]{64} -->")
ARCHITECTURE_ROW = "<li><!-- actionable-architecture-row:start -->"
LAYOUT = "<!-- coderabbit-ai-generated:v1 -->\n\n<!-- actionable-findings-layout:v1 -->\n\n## Actionable comments"

# An inline-only review can clear after thread resolution only if its entire
# findings section is understood. Other sections may contain body-only findings.
INLINE_ITEM = re.compile(INLINE_ROW.pattern + r'<a(?: href="[^"<>]*")?>[^<>]+</a></li>')
SEVERITY = re.compile(r'<summary><sub><picture>(?:<source [^<>]+/>)*<img [^<>]+/></picture></sub> [1-9][0-9]*</summary>')
LAYOUT_TAG = re.compile(r'</?(?:details|ol|dl|dd|h6)>|<br>|---')

DETAILS_TAG = re.compile(r"</?details>")
AUTOFIX_CONTROL = re.compile(r'<!-- autofix_checkbox_start -->\s*- \[([ xX])\] <!-- \{"checkboxId":"[a-f0-9-]{36}"\} --> '
                             r"Ask CodeRabbit to fix comments on this review\s*<!-- autofix_checkbox_end -->")
PUBLICATION_FOOTER = re.compile(r"<!-- This is an auto-generated comment by CodeRabbit for review status -->"
                                r"|<!-- coderabbit-review-publication v1 [^<>\n]* -->")


def without_review_details(body):
    """Discard only complete controller-irrelevant vendor sections, keeping later siblings."""
    while match := RABBIT_FOOTER.search(body):
        depth = 1
        for tag in DETAILS_TAG.finditer(body, match.end()):
            depth += 1 if tag[0] == "<details>" else -1
            if depth == 0:
                body = body[:match.start()] + body[tag.end():]
                break
        else:
            break
    return AUTOFIX_CONTROL.sub("", PUBLICATION_FOOTER.sub("", body))


def only_inline_items(body):
    remainder = INLINE_ITEM.sub("", body[len(LAYOUT):])
    remainder = SEVERITY.sub("", remainder)
    return not LAYOUT_TAG.sub("", remainder).strip()


def submitted_time(review):
    try:
        return datetime.strptime(review["submitted_at"], "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


# Current inline comments put a vendor icon and human-readable labels before the title.
# Consume that display row only. Its HTML and labels are never sent to a worker.
INLINE_BADGE = re.compile(
    r'^\*\*<picture><img src="https://storage\.googleapis\.com/coderabbit_public_assets/'
    r'review-comment-icons-v1/[a-z0-9-]{1,40}\.svg" width="16" height="16" align="absmiddle" alt="">'
    r'</picture> [A-Za-z ]{1,24}\*\*(?: · \*\*[^*<>\r\n]{1,60}\*\*){1,3}[ \t]*\n\s*'
)


def repair_anchor(item):
    """Only a bounded visible title and GitHub coordinates reach the independent repair worker."""
    body, line, path = item.get("body"), item.get("line"), item.get("path")
    if (not isinstance(body, str) or len(body.encode("utf-8")) > MAX_TEXT_BYTES or not inline_path(path)
            or len(path) > 400 or ".git" in path.casefold().split("/") or item.get("side") != "RIGHT" or not valid_id(line)):
        return None
    visible = INLINE_BADGE.sub("", review_text(body, "coderabbit"), count=1)
    title = re.match(r"(?:_[^_<>\r\n]{1,60}_ \| _[^_<>\r\n]{1,60}_[ \t]*\n\s*)?"
                     r"\*\*([^*<>\x00-\x1f\x7f]{1,240})\*\*[ \t]*(?:\n|$)", visible)
    if title and title[1].strip() and title[1].isprintable():
        return {"review_id": item["pull_request_review_id"], "comment_id": item["id"],
                "path": path, "line": line, "title": title[1], "body_sha256": sha256(body.encode()).hexdigest()}
    return None


WALKTHROUGH = """query($owner:String!, $repo:String!, $number:Int!) {
  repository(owner:$owner, name:$repo) { nameWithOwner databaseId pullRequest(number:$number) {
    number headRefOid comments(first:20) { pageInfo { hasNextPage } nodes {
      databaseId author { __typename login ... on Bot { id } } editor { __typename login ... on Bot { id } } body
    } }
    reviewThreads(last:100) { pageInfo { hasPreviousPage } nodes { isResolved isOutdated } }
  } }
}"""
RABBIT_ACTOR = {"__typename": "Bot", "id": "BOT_kgDOCCSy2w", "login": "coderabbitai"}
WALKTHROUGH_HEADER = ("<!-- coderabbit-ai-generated:v1 -->\n\n"
                      "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n")


def walkthrough_result(live, number, commit, token, deadline):
    """Read the vendor's current walkthrough when it did not submit a review."""
    unknown = {"state": "unknown"}
    owner, repo = live.repository.split("/")
    result = live.github.request("POST", "/graphql", token, {
        "query": WALKTHROUGH, "variables": {"owner": owner, "repo": repo, "number": number},
    }, deadline=deadline)
    repository = object_field(object_field(result, "data"), "repository")
    pr = object_field(repository, "pullRequest")
    repo_id = repository.get("databaseId")
    page = object_field(pr, "comments")
    nodes = page.get("nodes")
    if (result.get("errors") or str(repository.get("nameWithOwner")).casefold() != live.repository.casefold()
            or not valid_id(repo_id) or live.owner_publish_repository_id not in (None, repo_id)
            or not valid_id(pr.get("number")) or pr["number"] != number or pr.get("headRefOid") != commit
            or object_field(page, "pageInfo").get("hasNextPage") is not False
            or not isinstance(nodes, list) or len(nodes) > 20):
        return unknown
    candidates = []
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("body"), str):
            return unknown
        if node.get("author") == RABBIT_ACTOR and node["body"].startswith(WALKTHROUGH_HEADER):
            candidates.append(node)
    if len(candidates) != 1:
        return unknown
    comment = candidates[0]
    body = comment["body"]
    if (comment.get("editor") != RABBIT_ACTOR or not valid_id(comment.get("databaseId"))
            or len(body.encode()) > MAX_TEXT_BYTES):
        return unknown

    def section(name):
        start, end = (f"<!-- {name}_{suffix} -->" for suffix in ("start", "end"))
        if body.count(start) == body.count(end) == 1:
            before, found, _ = body.partition(start)[2].partition(end)
            if found:
                return before.strip()
        return ""

    assessment = f'<!-- change_assessment_commit:"{commit}" -->'
    coverage = (f'<!-- final_review_risk_coverage:{{"sourceCommitId":"{commit}",'
                f'"coveredCommitId":"{commit}","kind":"reviewed"}} -->')
    if (body.count("<!-- change_assessment_commit:") != 1 or body.count("<!-- final_review_risk_coverage:") != 1
            or assessment not in section("change_assessment").splitlines()
            or coverage not in section("final_review_risk").splitlines()):
        return unknown
    status = section("recent_review_status")
    architecture = section("architecture_review")
    if (status == "Architecture findings still apply to this revision. See Security Architecture Review."
            and "**Retained concerns**" in architecture.splitlines()):
        return {"state": "findings", "walkthrough_id": comment["databaseId"]}
    threads = object_field(pr, "reviewThreads")
    rows = threads.get("nodes")
    if (status == "No actionable comments were generated in the recent review." and architecture
            and "**Retained concerns**" not in body and object_field(threads, "pageInfo").get("hasPreviousPage") is False
            and isinstance(rows, list) and len(rows) <= 100 and all(isinstance(t, dict) and (
                t.get("isResolved") is True or t.get("isOutdated") is True) for t in rows)):
        return {"state": "clear"}
    return unknown


def external_review(live, number, commit, token, deadline, reviews, comments, truncated, repair_findings=False):
    """Report clearance and optionally attach confirmed current inline evidence."""
    unknown = {"state": "unknown"}
    roots = {}
    findings = []
    first_finding = None
    by_node = {raw.get("node_id"): raw for raw, actor, _ in comments.values()
               if actor[0] == "coderabbit" and isinstance(raw.get("node_id"), str)}
    incomplete = truncated
    latest_approval = max((stamp for raw, author, head in reviews.values()
                           if head == commit and author[0] == "coderabbit" and raw["state"] == "APPROVED"
                           and (stamp := submitted_time(raw)) is not None), default=None)
    for rid, (raw, author, reviewed_head) in reviews.items():
        if author[0] != "coderabbit":
            continue
        thread_ids = [item.get("node_id") for item, actor, _ in comments.values()
                      if actor[0] == "coderabbit" and item.get("pull_request_review_id") == rid
                      and item.get("in_reply_to_id") is None]
        matched = {t for t in thread_ids if isinstance(t, str) and t}
        if reviewed_head != commit:
            # GitHub can keep older inline discussions anchored to the current diff.
            # Only the current thread status carries forward.
            incomplete |= len(matched) != len(thread_ids)
            roots.update((t, rid) for t in matched)
            continue
        requested = raw["state"] == "CHANGES_REQUESTED"
        if requested:
            stamp = submitted_time(raw)
            if stamp is None or latest_approval is None or stamp >= latest_approval:
                return {"state": "findings", "review_id": rid}
        roots.update((t, rid) for t in matched)
        body = raw.get("body")
        if not isinstance(body, str) or len(body) > MAX_TEXT_BYTES:
            incomplete = True
            continue
        # Generated fix prompts and footer examples are outside the actionable layout.
        body = RABBIT_PROMPT.sub("", body).strip()
        body = without_review_details(body).strip()
        marked = body.startswith(LAYOUT)
        if marked and ARCHITECTURE_ROW in body:
            return {"state": "findings", "review_id": rid}
        count = len(INLINE_ROW.findall(body)) if marked else 0
        if count:
            incomplete |= len(matched) != count or len(matched) != len(thread_ids) or not only_inline_items(body)
        elif requested and not body:
            # A later approval supersedes only the decision. Check every inline thread.
            incomplete |= len(matched) != len(thread_ids)
        elif thread_ids or body:
            incomplete = True
    if roots:
        owner, repo = live.repository.split("/")
        data = live.github.request("POST", "/graphql", token, {
            "query": THREADS, "variables": {"owner": owner, "repo": repo, "number": number},
        }, deadline=deadline)
        repository = object_field(object_field(data, "data"), "repository")
        pr = object_field(repository, "pullRequest")
        name, repo_id = repository.get("nameWithOwner"), repository.get("databaseId")
        if (data.get("errors") or not isinstance(name, str) or name.casefold() != live.repository.casefold()
                or not valid_id(repo_id) or not valid_id(pr.get("number")) or pr["number"] != number
                or (live.owner_publish_repository_id is not None and repo_id != live.owner_publish_repository_id)
                or pr.get("headRefOid") != commit):
            return unknown
        for thread in pr["reviewThreads"]["nodes"]:
            nodes = thread["comments"]["nodes"]
            root = nodes[0]["id"] if len(nodes) == 1 else None
            if root in roots and type(thread.get("isResolved")) is bool:
                rid = roots.pop(root)
                if not thread["isResolved"]:
                    if reviews[rid][2] != commit:
                        if type(thread.get("isOutdated")) is not bool:
                            incomplete = True
                            continue
                        if thread["isOutdated"]:
                            continue
                    first_finding = first_finding or {"state": "findings", "review_id": rid}
                    if not repair_findings:
                        return first_finding
                    item = by_node.get(root)
                    current = reviews[rid][2] == commit and thread.get("isOutdated") is False
                    anchor = repair_anchor(item) if item and current else None
                    if anchor and len(findings) < MAX_ITEMS:
                        findings.append(anchor)
                    else:
                        incomplete = True
    if first_finding:
        if (findings and not incomplete and not roots
                and object_field(pr["reviewThreads"], "pageInfo").get("hasPreviousPage") is False):
            first_finding["inline_findings"] = sorted(findings, key=lambda item: item["comment_id"])
        return first_finding
    if incomplete or roots:
        return unknown
    if repair_findings and not any(author[0] == "coderabbit" and head == commit for _, author, head in reviews.values()):
        return walkthrough_result(live, number, commit, token, deadline)
    return {"state": "clear"}


def read_feedback(live, number, *, expected_commit, validate_sha, login_pattern, retrospective=False,
                  gate_token=None, repair_findings=False):
    if not valid_id(number):
        raise ValueError("Invalid pull request number")
    if expected_commit is not None:
        validate_sha(expected_commit)
    github = live.github
    deadline = monotonic() + REVIEW_TIMEOUT
    gate = gate_token is not None
    token = gate_token if gate else github.token("status", deadline=deadline)
    endpoint = f"{github.repo_api}/pulls/{number}"
    url = f"https://github.com/{live.repository}/pull/{number}"
    truncated = False

    def request(path, *, include_link=False):
        github_timeout(deadline)
        response = github.request("GET", path, token, deadline=deadline, include_link=include_link)
        github_timeout(deadline)
        return response

    def observe(*, recheck=False):
        raw = request(endpoint)
        base = object_field(raw, "base")
        repository = object_field(base, "repo")
        name, repo_id = repository.get("full_name"), repository.get("id")
        branch = base.get("ref")
        if (not isinstance(raw, dict) or not valid_id(raw.get("number")) or raw["number"] != number
                or not isinstance(name, str) or name.casefold() != live.repository.casefold()
                or not isinstance(branch, str) or not branch or not valid_id(repo_id)
                or (live.owner_publish_repository_id is not None and repo_id != live.owner_publish_repository_id)):
            if recheck:
                raise StaleReviewFeedback("The pull request changed while reading its reviews")
            raise RuntimeError("GitHub returned a pull request outside the configured repository")
        commit = validate_sha(object_field(raw, "head").get("sha"))
        return commit, branch, repo_id

    def list_endpoint(suffix):
        nonlocal truncated
        entries = {}
        prefix = f"{endpoint}/{suffix}?per_page={PAGE_SIZE}&page="
        if suffix == "reviews":
            first, link = request(prefix + "1", include_link=True)
            total = last_page(link)
            if total:
                pages = range(total, max(0, total - MAX_PAGES), -1)
                truncated |= total > MAX_PAGES
            else:
                pages = range(1, MAX_PAGES + 1)
        else:
            prefix = f"{endpoint}/{suffix}?sort=created&direction=desc&per_page={PAGE_SIZE}&page="
            first, total = None, None
            pages = range(1, MAX_PAGES + 1)
        for page in pages:
            batch = first if page == 1 and first is not None else request(prefix + str(page))
            if not isinstance(batch, list) or len(batch) > PAGE_SIZE:
                raise RuntimeError("GitHub returned an invalid pull request review page")
            ordered = reversed(batch) if total is not None else batch
            for entry in ordered:
                if gate and (not isinstance(entry, dict) or not valid_id(entry.get("id"))):
                    truncated = True
                if isinstance(entry, dict) and valid_id(entry.get("id")):
                    if total is None:
                        entries[entry["id"]] = entry
                    else:
                        entries.setdefault(entry["id"], entry)
            if total is None and len(batch) < PAGE_SIZE:
                break
        else:
            truncated |= total is None
        return entries.values()

    # The gate's caller brackets all checks and review reads with stricter PR/ref observations.
    pinned = None if gate else observe()
    commit = expected_commit if gate else pinned[0]
    if not retrospective and expected_commit is not None and commit != expected_commit:
        raise StaleReviewFeedback("The pull request head no longer matches the selected commit")

    reviews = {}
    listed_review_ids = set()
    for raw in list_endpoint("reviews"):
        listed_review_ids.add(raw["id"])
        author = identity(object_field(raw, "user"), login_pattern)
        review_commit = raw.get("commit_id")
        if gate and author and author[0] == "coderabbit":
            try:
                validate_sha(review_commit)
            except ValueError:
                truncated = True
                continue
            if (review_commit == commit and raw.get("state") != "DISMISSED"
                    and (raw.get("state") not in REVIEW_STATES or not isinstance(raw.get("submitted_at"), str)
                         or not raw["submitted_at"])):
                truncated = True
        if retrospective:
            try:
                review_commit = validate_sha(review_commit)
            except ValueError:
                continue
            if expected_commit is not None and review_commit != expected_commit:
                continue
        elif review_commit != commit and not (gate and author and author[0] == "coderabbit"):
            continue
        if (author and raw.get("state") in REVIEW_STATES
                and isinstance(raw.get("submitted_at"), str) and raw["submitted_at"]):
            reviews[raw["id"]] = (raw, author, review_commit)

    comments = {}
    for raw in list_endpoint("comments"):
        author = identity(object_field(raw, "user"), login_pattern)
        review_id = raw.get("pull_request_review_id")
        parent = reviews.get(review_id) if valid_id(review_id) else None
        if gate and author and author[0] == "coderabbit" and raw.get("in_reply_to_id") is None:
            if not valid_id(review_id) or review_id not in listed_review_ids:
                truncated = True
            elif parent and parent[1][0] == "coderabbit" and (
                not inline_path(raw.get("path")) or
                (parent[2] == commit and (raw.get("commit_id") != commit or raw.get("original_commit_id") != commit))
            ):
                truncated = True
        if not (author and parent and inline_path(raw.get("path"))):
            continue
        review_commit = parent[2]
        if (not gate or review_commit == commit) and (
            raw.get("original_commit_id") != review_commit or (review_commit == commit and raw.get("commit_id") != commit)
        ):
            continue
        comments[raw["id"]] = (raw, author, review_commit)

    if gate:
        return external_review(live, number, commit, token, deadline, reviews, comments, truncated, repair_findings)

    if observe(recheck=True) != pinned:
        raise StaleReviewFeedback("The pull request changed while reading its reviews")

    items = []
    remaining = MAX_TEXT_BYTES
    for kind, entries, fragment in (("review", reviews, "pullrequestreview-"),
                                    ("inline", comments, "discussion_r")):
        for item_id, (raw, (source, author), review_commit) in entries.items():
            path = {}
            if kind == "inline":
                reply = raw.get("in_reply_to_id")
                if reply is not None:
                    anchor = comments.get(reply) if valid_id(reply) else None
                    if (not anchor or anchor[0].get("in_reply_to_id") is not None
                            or anchor[0]["path"] != raw["path"] or anchor[2] != review_commit):
                        continue
                path = {"path": raw["path"]}
            body = review_text(raw.get("body"), source)
            if not body:
                continue
            if len(items) == MAX_ITEMS or not remaining:
                truncated = True
                break
            encoded = body.encode(errors="replace")
            truncated |= len(encoded) > remaining
            content = encoded[:remaining].decode(errors="ignore")
            remaining -= min(remaining, len(encoded))
            if content:
                revision = {"commit": review_commit, "historical": review_commit != commit} if retrospective else {}
                items.append({"id": f"{kind}:{item_id}", "source": source, "author": author,
                              "text": content, "digest": sha256(encoded).hexdigest(),
                              "url": f"{url}#{fragment}{item_id}", **path, **revision})
    return {"number": number, "commit": commit, "url": url, "items": items, "truncated": truncated}
