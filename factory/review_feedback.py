"""Read-only GitHub review evidence pinned to the reviewed revision."""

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
RABBIT_FOOTER = re.compile(r"<details>\s*<summary>[^\r\n]*?(?:Prompt to fix all issues|Review info)</summary>")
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


def read_feedback(live, number, *, expected_commit, validate_sha, login_pattern, retrospective=False):
    if not valid_id(number):
        raise ValueError("Invalid pull request number")
    if expected_commit is not None:
        validate_sha(expected_commit)
    github = live.github
    deadline = monotonic() + REVIEW_TIMEOUT
    token = github.token("status", deadline=deadline)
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

    pinned = observe()
    commit = pinned[0]
    if not retrospective and expected_commit is not None and commit != expected_commit:
        raise StaleReviewFeedback("The pull request head no longer matches the selected commit")

    reviews = {}
    for raw in list_endpoint("reviews"):
        author = identity(object_field(raw, "user"), login_pattern)
        review_commit = raw.get("commit_id")
        if retrospective:
            try:
                review_commit = validate_sha(review_commit)
            except ValueError:
                continue
            if expected_commit is not None and review_commit != expected_commit:
                continue
        elif review_commit != commit:
            continue
        if (author and raw.get("state") in REVIEW_STATES
                and isinstance(raw.get("submitted_at"), str) and raw["submitted_at"]):
            reviews[raw["id"]] = (raw, author, review_commit)

    comments = {}
    for raw in list_endpoint("comments"):
        author = identity(object_field(raw, "user"), login_pattern)
        review_id = raw.get("pull_request_review_id")
        parent = reviews.get(review_id) if valid_id(review_id) else None
        if not (author and parent and inline_path(raw.get("path"))):
            continue
        review_commit = parent[2]
        if raw.get("original_commit_id") != review_commit or (review_commit == commit and raw.get("commit_id") != commit):
            continue
        comments[raw["id"]] = (raw, author, review_commit)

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
