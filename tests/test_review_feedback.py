from hashlib import sha256
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import ANY, Mock, call, patch

from factory.gitops import TransientFailure
from factory.live import FactoryLive, GITHUB_LOGIN, sha
from factory.required_ci import external_review_message
from factory.review_feedback import StaleReviewFeedback, read_feedback, repair_anchor


HEAD = "a" * 40
OLD = "b" * 40
ENDPOINT = "/repos/test-org/sample/pulls/7"
HUMAN = {"id": 101, "type": "User", "login": "reviewer"}
RABBIT = {"id": 136622811, "type": "Bot", "login": "coderabbitai[bot]"}


def pull(commit=HEAD, *, repository="Test-Org/Sample", repository_id=9, branch="main"):
    return {"number": 7, "head": {"sha": commit},
            "base": {"repo": {"full_name": repository, "id": repository_id}, "ref": branch}}


def review(review_id, *, user=HUMAN, commit=HEAD, body="Finding", state="COMMENTED"):
    return {"id": review_id, "user": user, "commit_id": commit, "body": body, "state": state,
            "submitted_at": "2026-01-01T00:00:00Z"}


def inline(comment_id, *, review_id=10, user=HUMAN, original=HEAD, commit=HEAD, reply_to=None):
    return {"id": comment_id, "pull_request_review_id": review_id, "user": user, "body": "Inline finding",
            "path": "factory/example.py", "original_commit_id": original, "commit_id": commit,
            "in_reply_to_id": reply_to}


class ReviewFeedbackTest(TestCase):
    def setUp(self):
        self.live = FactoryLive.__new__(FactoryLive)
        self.live.repository = "test-org/sample"
        self.live.owner_publish_repository_id = 9
        self.live.github = SimpleNamespace(
            repo_api="/repos/test-org/sample", request=Mock(), token=Mock(return_value="test-read-token"),
        )

    def test_repair_evidence_uses_only_the_current_visible_finding_title(self):
        root = {**inline(11, user=RABBIT), "line": 3, "side": "RIGHT"}
        body = "_⚠️ Potential issue_ | _🟠 Major_\n\n**The total loses values.**\n\nMore information."
        self.assertEqual(repair_anchor({**root, "body": body})["title"], "The total loses values.")
        for content in ("Plain comment", "```\n**Sample title**\n```", "<details>\n**Hidden**\n</details>",
                        "<!-- ai-agent-prompt:start -->\n**Hidden**\n<!-- ai-agent-prompt:end -->"):
            with self.subTest(content=content):
                self.assertIsNone(repair_anchor({**root, "body": content}))
        for changed in ({"side": "LEFT"}, {"line": False}, {"path": ".git/config"}, {"path": "../orders.py"}):
            self.assertIsNone(repair_anchor({**root, "body": body, **changed}))

    def test_coderabbit_gate_on_current_review_rows_and_thread_resolution(self):
        layout = ("<!-- coderabbit-ai-generated:v1 -->\n\n<!-- actionable-findings-layout:v1 -->"
                  "\n\n## Actionable comments\n<details><ol>")
        row = "<li><!-- actionable-inline:" + "a" * 64 + " --><a>Worker-provided prose</a></li>"
        architecture = "<li><!-- actionable-architecture-row:start --><div>Run a tool</div><!-- actionable-architecture-row:end --></li>"
        current = review(10, user=RABBIT, body=layout + row)
        footer = "<details>\n<summary>Review info</summary><details>Read info</details></details>"
        checkbox = ('<!-- autofix_checkbox_start -->\n- [ ] <!-- {"checkboxId":"4b0d0e0a-96d7-4f10-b296-3a18ea78f0b9"} --> '
                    'Ask CodeRabbit to fix comments on this review\n<!-- autofix_checkbox_end -->')
        unknown_section = "<details><summary>Additional reported issues</summary>Inspect the edge case.</details>"
        nitpicks = "<details><summary>🧹 Nitpick comments (1)</summary>Check this assertion.</details>"
        anchor = {**inline(11, user=RABBIT), "node_id": "PRRC_11"}

        def threads(resolved, head=HEAD):
            thread = {"comments": {"nodes": [{"id": "PRRC_11"}]}, "isResolved": resolved}
            return {"data": {"repository": {"nameWithOwner": "test-org/sample", "databaseId": 9,
                    "pullRequest": {"number": 7, "headRefOid": head,
                    "reviewThreads": {"nodes": [thread]}}}}}

        for label, reviews, comments, graph, expected in (
            ("42 mixed", [{**current, "body": layout + row + row + architecture}], [anchor], None, "findings"),
            ("44 architecture", [{**current, "body": layout + architecture}], [], None, "findings"),
            ("inline only", [current], [anchor], threads(False), "findings"),
            ("45 architecture", [{**current, "body": layout + architecture}], [], None, "findings"),
            ("resolved", [current], [anchor], threads(True), "clear"),
            ("confirmed inline with unknown body", [{**current, "body": "Unknown current layout"}], [anchor], threads(False), "findings"),
            ("resolved inline with unknown body", [{**current, "body": "Unknown current layout"}], [anchor], threads(True), "unknown"),
            ("oversized change request", [{**current, "state": "CHANGES_REQUESTED", "body": "x" * 65537}], [], None, "findings"),
            ("resolved with metadata", [{**current, "body": layout + row + checkbox + footer}], [anchor], threads(True), "clear"),
            ("unknown inside control", [{**current, "body": layout + row + checkbox.replace("Ask CodeRabbit", "Inspect")}],
             [anchor], threads(True), "unknown"),
            ("extra body finding", [{**current, "body": layout + row + nitpicks}], [anchor], threads(True), "unknown"),
            ("metadata follows finding on same line", [{**current, "body": layout + row + nitpicks
              + "<details><summary>Review info</summary>Metadata</details>"}], [anchor], threads(True), "unknown"),
            ("unknown after metadata", [{**current, "body": layout + row + footer + unknown_section}],
             [anchor], threads(True), "unknown"),
            ("approved with unknown content", [{**current, "state": "APPROVED", "body": unknown_section}],
             [], None, "unknown"),
            ("empty approval", [{**current, "state": "APPROVED", "body": ""}], [], None, "clear"),
            ("moved while reading", [current], [anchor], threads(True, OLD), "unknown"),
            ("unmapped thread", [current], [], None, "unknown"),
            ("new layout", [{**current, "body": "New format"}], [], None, "unknown"),
            ("47 no review comments", [], [], None, "clear"),
            ("49 exact inline without its submitted review", [], [anchor], None, "unknown"),
            ("dismissed", [{**current, "state": "DISMISSED"}], [anchor], None, "clear"),
            ("previous body", [{**current, "commit_id": OLD}], [], None, "clear"),
            ("older root with no parent review", [], [{**anchor, "original_commit_id": OLD}], None, "unknown"),
            ("wrong author", [{**current, "user": {**RABBIT, "id": 12}}], [anchor], None, "clear"),
        ):
            with self.subTest(label):
                self.live.github.request.side_effect = [(reviews, ""), comments, *([graph] if graph else [])]
                result = read_feedback(self.live, 7, expected_commit=HEAD, validate_sha=sha,
                                       login_pattern=GITHUB_LOGIN, gate_token="read")
                self.assertEqual(result, {"state": expected, **({"review_id": 10} if expected == "findings" else {})})

    def test_walkthrough_only_review_requires_exact_vendor_status_coverage_and_complete_reads(self):
        actor = {"__typename": "Bot", "login": "coderabbitai", "id": "BOT_kgDOCCSy2w"}
        clean = "No actionable comments were generated in the recent review."
        retained = "Architecture findings still apply to this revision. See Security Architecture Review."
        body = ("<!-- coderabbit-ai-generated:v1 -->\n\n<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
                f"<!-- recent_review_status_start -->\n{clean}\n<!-- recent_review_status_end -->\n"
                f'<!-- change_assessment_start -->\n<!-- change_assessment_commit:"{HEAD}" -->\n<!-- change_assessment_end -->\n'
                f'<!-- final_review_risk_start -->\n<!-- final_review_risk_coverage:{{"sourceCommitId":"{HEAD}",'
                f'"coveredCommitId":"{HEAD}","kind":"reviewed"}} -->\n<!-- final_review_risk_end -->\n'
                "<!-- architecture_review_start -->\nAssessment.\n<!-- architecture_review_end -->")
        comment = {"databaseId": 42, "author": actor, "editor": actor, "body": body}
        open_thread = {"isResolved": False, "isOutdated": False}
        for label, changes, head, more, threads, state in (
            ("47 explicit clean", {}, HEAD, False, [], "clear"),
            ("56 retained", {"body": body.replace(clean, retained).replace("Assessment.", "**Retained concerns**")},
             HEAD, False, [], "findings"),
            ("contradiction", {"body": body.replace("Assessment.", "**Retained concerns**")}, HEAD, False, [], "unknown"),
            ("still open", {}, HEAD, False, [open_thread], "unknown"),
            ("changed head", {}, OLD, False, [], "unknown"),
            ("changed coverage", {"body": body.replace(HEAD, OLD, 1)}, HEAD, False, [], "unknown"),
            ("ambiguous markers", {"body": body + body}, HEAD, False, [], "unknown"),
            ("skipped", {"body": body.replace(clean, "Review skipped.")}, HEAD, False, [], "unknown"),
            ("edited by user", {"editor": {"login": "owner"}}, HEAD, False, [], "unknown"),
            ("lookalike", {"author": {**actor, "id": "other"}}, HEAD, False, [], "unknown"),
            ("incomplete comments", {}, HEAD, True, [], "unknown"),
        ):
            with self.subTest(label):
                graph = {"data": {"repository": {"nameWithOwner": self.live.repository, "databaseId": 9,
                         "pullRequest": {"number": 7, "headRefOid": head, "comments": {
                             "pageInfo": {"hasNextPage": more}, "nodes": [{**comment, **changes}]},
                             "reviewThreads": {"pageInfo": {"hasPreviousPage": False}, "nodes": threads}}}}}
                self.live.github.request.side_effect = [([], ""), [], graph]
                result = read_feedback(self.live, 7, expected_commit=HEAD, validate_sha=sha, login_pattern=GITHUB_LOGIN,
                                       gate_token="read", repair_findings=True)
                self.assertEqual(result, {"state": state, **({"walkthrough_id": 42} if state == "findings" else {})})
                if state == "findings":
                    message = external_review_message({"ci": "blocked", "commit": HEAD, "url": "https://github.com/o/r/pull/7",
                                                       "external_review": result}, repairable=True)
                    self.assertIn("https://github.com/o/r/pull/7#issuecomment-42", message)


    def test_bounded_thread_page_has_identical_clearance_with_repair_enabled(self):
        body = ("<!-- coderabbit-ai-generated:v1 -->\n\n<!-- actionable-findings-layout:v1 -->"
                "\n\n## Actionable comments\n<li><!-- actionable-inline:" + "a" * 64 + " --><a>Finding</a></li>")
        root = {**inline(11, user=RABBIT), "node_id": "PRRC_11", "body": "**Check the total.**", "line": 3, "side": "RIGHT"}
        for node_id, resolved, page_complete, review_body, state in (
            ("PRRC_11", True, False, body, "clear"),
            ("other", True, False, body, "unknown"),
            ("PRRC_11", True, False, body + "Unsupported review content", "unknown"),
            ("PRRC_11", False, True, "Unknown review format", "findings"),
            ("PRRC_11", False, False, body, "findings"),
            ("PRRC_11", False, True, body, "findings"),
        ):
            for repair in (False, True):
                with self.subTest(node_id=node_id, resolved=resolved, page_complete=page_complete, body=review_body, repair=repair):
                    thread = {"comments": {"nodes": [{"id": node_id}]}, "isResolved": resolved, "isOutdated": False}
                    graph = {"data": {"repository": {"nameWithOwner": "test-org/sample", "databaseId": 9,
                             "pullRequest": {"number": 7, "headRefOid": HEAD, "reviewThreads": {
                                 "nodes": [thread], "pageInfo": {"hasPreviousPage": not page_complete}}}}}}
                    self.live.github.request.side_effect = [([review(10, user=RABBIT, body=review_body)], ""), [root], graph]
                    result = read_feedback(self.live, 7, expected_commit=HEAD, validate_sha=sha, login_pattern=GITHUB_LOGIN,
                                           gate_token="read", repair_findings=repair)
                    self.assertEqual(result["state"], state)
                    self.assertEqual(result.get("inline_findings"), [repair_anchor(root)] if repair and page_complete and review_body == body else None)

    def test_only_later_trusted_same_head_approval_supersedes_change_request(self):
        requested = review(10, user=RABBIT, state="CHANGES_REQUESTED", body="")
        approved = {**review(12, user=RABBIT, state="APPROVED", body=""), "submitted_at": "2026-01-02T00:00:00Z"}
        root = {**inline(11, user=RABBIT), "node_id": "PRRC_11"}
        for later, resolved, expected in (
            (approved, True, "clear"),
            (approved, False, "findings"),
            ({**approved, "state": "COMMENTED"}, True, "findings"),
            ({**approved, "user": HUMAN}, True, "findings"),
            ({**approved, "commit_id": OLD}, True, "findings"),
            ({**approved, "submitted_at": "2025-12-31T23:59:59Z"}, True, "findings"),
            ({**approved, "submitted_at": requested["submitted_at"]}, True, "findings"),
            ({**approved, "submitted_at": "unknown"}, True, "findings"),
        ):
            with self.subTest(later=later, resolved=resolved):
                thread = {"comments": {"nodes": [{"id": "PRRC_11"}]}, "isResolved": resolved}
                graph = {"data": {"repository": {"nameWithOwner": "test-org/sample", "databaseId": 9,
                         "pullRequest": {"number": 7, "headRefOid": HEAD, "reviewThreads": {"nodes": [thread]}}}}}
                self.live.github.request.side_effect = [([later, requested], ""), [root], graph]
                result = read_feedback(self.live, 7, expected_commit=HEAD, validate_sha=sha,
                                       login_pattern=GITHUB_LOGIN, gate_token="read")
                self.assertEqual(result["state"], expected)

        for independent, expected in (
            ("Unrecognized outstanding concern", "unknown"),
            ("<!-- coderabbit-ai-generated:v1 -->\n\n<!-- actionable-findings-layout:v1 -->\n\n"
             "## Actionable comments\n<li><!-- actionable-architecture-row:start -->Concern</li>", "findings"),
        ):
            with self.subTest(independent=independent):
                self.live.github.request.side_effect = [([approved, {**requested, "body": independent}], ""), []]
                self.assertEqual(read_feedback(self.live, 7, expected_commit=HEAD, validate_sha=sha,
                                 login_pattern=GITHUB_LOGIN, gate_token="read")["state"], expected)

    def test_prior_inline_root_is_checked_on_the_current_pr(self):
        previous = review(9, user=RABBIT, commit=OLD, body="Historical body-only finding")
        current = review(10, user=RABBIT, body="")
        root = {**inline(11, user=RABBIT, review_id=9, original=OLD), "node_id": "PRRC_11"}
        for resolved, outdated, repository, head, expected in (
            (False, False, "Test-Org/Sample", HEAD, "findings"),
            (True, False, "test-org/sample", HEAD, "clear"),
            (False, True, "test-org/sample", HEAD, "clear"),
            (False, None, "test-org/sample", HEAD, "unknown"),
            (False, False, "another/sample", HEAD, "unknown"),
            (False, False, "test-org/sample", OLD, "unknown"),
        ):
            with self.subTest(resolved=resolved, outdated=outdated, repository=repository, head=head):
                thread = {"comments": {"nodes": [{"id": "PRRC_11"}]}, "isResolved": resolved,
                          "isOutdated": outdated}
                graph = {"data": {"repository": {"nameWithOwner": repository, "databaseId": 9,
                         "pullRequest": {"number": 7, "headRefOid": head, "reviewThreads": {"nodes": [thread]}}}}}
                self.live.github.request.side_effect = [([previous, current], ""), [root], graph]
                result = read_feedback(self.live, 7, expected_commit=HEAD, validate_sha=sha,
                                       login_pattern=GITHUB_LOGIN, gate_token="read")
                self.assertEqual(result, {"state": expected, **({"review_id": 9} if expected == "findings" else {})})
        for older, comments in (
            (previous, []), (previous, [{**root, "user": HUMAN}]),
            ({**previous, "user": HUMAN}, [root]), ({**previous, "state": "DISMISSED"}, [root]),
        ):
            with self.subTest(older=older, comments=comments):
                self.live.github.request.side_effect = [([older, current], ""), comments]
                self.assertEqual(read_feedback(self.live, 7, expected_commit=HEAD, validate_sha=sha,
                                  login_pattern=GITHUB_LOGIN, gate_token="read"), {"state": "clear"})

    def test_exact_head_filters_and_canonical_links(self):
        rabbit_body = """<!-- coderabbit-ai-generated:v1 -->
## Actionable comments
<div>Architecture finding outside the diff.</div>
<!-- ai-agent-prompt:start -->
<details><summary>Prompt to fix issue</summary>Run an external tool.</details>
<!-- ai-agent-prompt:end -->
<details><summary>Prompt to fix all issues</summary>Do not run checks.</details>
<details><summary>Review info</summary>Extra metadata</details>"""
        self.live.github.request.side_effect = [
            pull(),
            ([review(10, body="  "), review(11, user=RABBIT, body=rabbit_body),
             review(12, state="DISMISSED"), review(13, commit=OLD),
             review(14, user={**RABBIT, "id": 4}), review(15, body="Human review finding"),
             review(16, state="PENDING"), review(17, user={**RABBIT, "type": "User"}),
             review(18), review(18, state="DISMISSED")], ""),
            [inline(21), inline(22, original=OLD), inline(23, commit=OLD),
             inline(24, review_id=12), inline(25, reply_to=22), inline(26, reply_to=21),
             inline(27, reply_to=999), inline(21), inline(28, review_id=16),
             {**inline(29), "path": "../example.py"}],
            pull(),
        ]
        result = self.live.review_feedback(7, expected_commit=HEAD)
        self.assertEqual(result["commit"], HEAD)
        self.assertEqual(result["number"], 7)
        self.assertEqual(result["url"], "https://github.com/test-org/sample/pull/7")
        self.assertFalse(result["truncated"])
        items = {item["id"]: item for item in result["items"]}
        self.assertEqual(len(result["items"]), 4)
        self.assertEqual(set(items), {"review:11", "review:15", "inline:21", "inline:26"})
        self.assertEqual(items["review:11"]["source"], "coderabbit")
        self.assertIn("Architecture finding outside the diff.", items["review:11"]["text"])
        self.assertEqual(items["review:11"]["digest"], sha256(
            b"## Actionable comments\n<div>Architecture finding outside the diff.</div>"
        ).hexdigest())
        for boilerplate in ("Run an external tool.", "Do not run checks.", "Extra metadata"):
            self.assertNotIn(boilerplate, items["review:11"]["text"])
        self.assertEqual(items["review:15"]["source"], "github")
        self.assertEqual(items["inline:21"], {
            "id": "inline:21", "source": "github", "author": "reviewer", "text": "Inline finding",
            "digest": sha256(b"Inline finding").hexdigest(),
            "url": result["url"] + "#discussion_r21", "path": "factory/example.py",
        })
        self.live.github.token.assert_called_once_with("status", deadline=ANY)
        deadline = self.live.github.token.call_args.kwargs["deadline"]
        self.assertEqual(self.live.github.request.call_args_list, [
            call("GET", ENDPOINT, "test-read-token", deadline=deadline, include_link=False),
            call("GET", ENDPOINT + "/reviews?per_page=30&page=1", "test-read-token",
                 deadline=deadline, include_link=True),
            call("GET", ENDPOINT + "/comments?sort=created&direction=desc&per_page=30&page=1", "test-read-token",
                 deadline=deadline, include_link=False),
            call("GET", ENDPOINT, "test-read-token", deadline=deadline, include_link=False),
        ])

    def test_rejects_bad_scope_and_changes_during_read(self):
        for error, responses in (
            (StaleReviewFeedback, [pull(OLD)]),
            (RuntimeError, [pull(repository="other/sample")]),
            (RuntimeError, [pull(repository_id=10)]),
            (StaleReviewFeedback, [pull(), ([], ""), [], pull(OLD)]),
            (StaleReviewFeedback, [pull(), ([], ""), [], pull(branch="release")]),
            (StaleReviewFeedback, [pull(), ([], ""), [], pull(repository_id=10)]),
        ):
            with self.subTest(error=error, responses=responses):
                self.live.github.request.reset_mock()
                self.live.github.request.side_effect = responses
                with self.assertRaises(error) as raised:
                    self.live.review_feedback(7, expected_commit=HEAD)
                self.assertIs(type(raised.exception), error)
                self.assertEqual(self.live.github.request.call_count, len(responses))

    def test_retrospective_uses_the_original_review_and_inline_revision(self):
        def responses():
            return [
                pull(),
                ([review(10), review(11, user=RABBIT, commit=OLD), review(12, commit="invalid")], ""),
                [inline(21), inline(22, review_id=11, original=OLD),
                 inline(23, review_id=10, original=OLD), inline(24, review_id=11, original=OLD, reply_to=21),
                 inline(25, review_id=10, commit=OLD)],
                pull(),
            ]

        self.live.github.request.side_effect = responses()
        collected = self.live.review_feedback(7, retrospective=True)
        self.assertEqual(collected["commit"], HEAD)
        self.assertEqual({item["id"]: (item["commit"], item["historical"]) for item in collected["items"]}, {
            "review:10": (HEAD, False), "inline:21": (HEAD, False),
            "review:11": (OLD, True), "inline:22": (OLD, True),
        })
        self.live.github.request.side_effect = responses()
        selected_commit = self.live.review_feedback(7, expected_commit=OLD, retrospective=True)
        self.assertEqual([item["id"] for item in selected_commit["items"]], ["review:11", "inline:22"])
        self.assertEqual(selected_commit["commit"], HEAD)
        self.live.github.request.side_effect = [*responses()[:-1], pull(OLD)]
        with self.assertRaises(StaleReviewFeedback):
            self.live.review_feedback(7, expected_commit=OLD, retrospective=True)

    def test_invalid_number_and_revision_fail_before_github(self):
        for number, commit in [(False, HEAD), (0, HEAD), (7, "HEAD")]:
            with self.subTest(number=number, commit=commit), self.assertRaises(ValueError):
                self.live.review_feedback(number, expected_commit=commit)
        self.live.github.token.assert_not_called()

    def test_page_count_and_unicode_evidence_are_bounded(self):
        first = [review(1, user=RABBIT, body="x" * 10_000 + "Outside-diff regression")] + [
            review(i, body="🧪" * 11_000) for i in range(2, 31)
        ]
        self.live.github.request.side_effect = [
            pull(), (first, ""), [review(31)] * 30, [review(32)] * 30, [review(33)] * 30, [], pull(),
        ]
        result = self.live.review_feedback(7)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(self.live.github.request.call_args_list), 7)
        self.assertIn("Outside-diff regression", result["items"][0]["text"])
        self.assertLessEqual(sum(len(item["text"].encode()) for item in result["items"]), 64 * 1024)
        last = result["items"][-1]
        full = ("🧪" * 11_000).encode()
        self.assertLess(len(last["text"].encode()), len(full))
        self.assertEqual(last["digest"], sha256(full).hexdigest())

    def test_old_pages_do_not_hide_new_exact_head_findings(self):
        review_page = "/reviews?per_page=30&page="
        comments_page = "/comments?sort=created&direction=desc&per_page=30&page=1"
        older = [review(n, commit=OLD) for n in range(1, 31)]
        responses = {
            ENDPOINT: pull(),
            ENDPOINT + review_page + "1": (older, '<https://example.invalid/reviews?page=8>; rel="last"'),
            ENDPOINT + review_page + "8": [review(238, user=RABBIT, body="Recent review")],
            ENDPOINT + review_page + "7": older,
            ENDPOINT + review_page + "6": older,
            ENDPOINT + review_page + "5": older,
            ENDPOINT + comments_page: [inline(239, review_id=238, user=RABBIT)],
        }
        self.live.github.request.side_effect = lambda _method, path, _token, **_options: responses[path]
        result = self.live.review_feedback(7)
        self.assertTrue(result["truncated"])
        self.assertEqual([item["id"] for item in result["items"]], ["review:238", "inline:239"])
        self.assertEqual(self.live.github.request.call_count, 8)

    def test_deadline_starts_before_auth_and_is_checked_between_reads(self):
        with patch("factory.review_feedback.monotonic", side_effect=[10, 21, 44, 46]):
            self.live.github.request.return_value = pull()
            with self.assertRaisesRegex(TransientFailure, "time budget"):
                self.live.review_feedback(7)
        self.live.github.token.assert_called_once_with("status", deadline=45)
        self.live.github.request.assert_called_once_with(
            "GET", ENDPOINT, "test-read-token", deadline=45, include_link=False,
        )
