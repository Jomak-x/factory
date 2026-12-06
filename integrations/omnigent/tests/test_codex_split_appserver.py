"""Exercise the split worker's trusted client over real process pipes."""

import subprocess
import sys
import time
import unittest

from omnigent_factory_extension import codex_split_appserver
from unittest.mock import patch

from omnigent_factory_extension.codex_split_appserver import (
    CodexAccountExpectation,
    CodexAccountPreflightFailed,
    CodexCancelled,
    CodexProtocolError,
    CodexSplitAppServer,
    CodexToolEvent,
    CodexTurnFailed,
)

# This fixture is a subprocess, so it also exercises bounded reads, writes, EOF
# and cancellation without a Codex account or any network access.
SERVER = r"""
import json
import sys
import time

scenario = sys.argv[1]
thread_id = "factory-thread"
environment = {"environmentId": "fixture-worker", "cwd": "/workspace", "runtimeWorkspaceRoots": ["/workspace"]}
scope = {
    "cwd": "/workspace", "environments": [environment], "runtimeWorkspaceRoots": ["/workspace"],
    "approvalPolicy": "never",
}
restricted = {"type": "externalSandbox", "networkAccess": "restricted"}


def read(method):
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    message = json.loads(line)
    assert message["method"] == method, message
    return message


def write(message):
    print(json.dumps(message, separators=(",", ":")), flush=True)


def result(request, value):
    write({"id": request["id"], "result": value})


def event(method, **params):
    write({"method": method, "params": {"threadId": thread_id, **params}})


def rolling_limit(**bucket):
    write({"method": "account/rateLimits/updated", "params": {"rateLimits": bucket}})


initialize = read("initialize")
assert initialize["params"]["capabilities"] == {"experimentalApi": True}
if scenario == "stall":
    time.sleep(30)
if scenario == "oversize":
    sys.stdout.write("x" * (1024 * 1024 + 1))
    sys.stdout.flush()
    time.sleep(30)
if scenario == "bad_reply_id":
    write({"id": 999, "result": {}})
result(initialize, {})
assert read("initialized") == {"method": "initialized"}
if scenario.startswith("account_"):
    account = read("account/read")
    assert account["params"] == {"refreshToken": False}
    account_response = {
        "account": {"type": "chatgpt", "email": "fixture-private-marker"},
        "userId": "fixture-user",
        "workspaceRouting": {"chatgptAccountId": "fixture-workspace"},
    }
    if scenario == "account_wrong_user":
        account_response["userId"] = "fixture-other-user"
    if scenario == "account_wrong_workspace":
        account_response["workspaceRouting"]["chatgptAccountId"] = "fixture-other-workspace"
    if scenario == "account_no_workspace":
        account_response.pop("workspaceRouting")
    if scenario == "account_api_key":
        account_response["account"]["type"] = "apiKey"
    if scenario == "account_read_error":
        write({"id": account["id"], "error": {"code": 1, "message": "fixture-private-marker"}})
    else:
        result(account, account_response)
    limits = read("account/rateLimits/read")
    assert limits["params"] == {"excludeResetCreditDetails": True, "supportsLunaReserve": False}
    bucket = {
        "limitId": "codex", "primary": {"usedPercent": 20}, "secondary": {"usedPercent": 68},
    }
    report = {
        "accountId": "fixture-workspace", "ordinaryUsageAllowed": True,
        "rateLimits": bucket, "rateLimitsByLimitId": {"codex": bucket},
    }
    if scenario == "account_legacy":
        report.pop("rateLimitsByLimitId")
    if scenario == "account_limits_wrong_workspace":
        report["accountId"] = "fixture-other-workspace"
    if scenario == "account_limits_no_workspace":
        report.pop("accountId")
    if scenario == "account_limit_blocked":
        report["ordinaryUsageAllowed"] = False
    if scenario == "account_limit_unknown":
        report.pop("ordinaryUsageAllowed")
        rolling_limit(primary={"usedPercent": 1})
    if scenario == "account_limit_reached":
        bucket["rateLimitReachedType"] = "workspace_member_usage_limit_reached"
    if scenario == "account_limit_no_windows":
        bucket["primary"] = None
        bucket["secondary"] = None
    if scenario == "account_limit_malformed_window":
        bucket["secondary"] = {"usedPercent": True}
    if scenario == "account_limit_malformed_spend_control":
        bucket["spendControlReached"] = "true"
    if scenario == "account_limit_no_bucket":
        report["rateLimitsByLimitId"] = {"other": {"limitId": "other"}}
    if scenario == "account_limit_error":
        write({"id": limits["id"], "error": {"code": 1, "message": "fixture-private-marker"}})
    else:
        result(limits, report)
pin = {}
if scenario.startswith("account_model_"):
    listing = read("model/list")
    assert listing["params"] == {"includeHidden": False, "limit": 100}
    result(listing, {"data": [], "nextCursor": "second"})
    listing = read("model/list")
    assert listing["params"]["cursor"] == "second"
    result(listing, {"data": [{"model": "fixture-repair", "hidden": scenario == "account_model_hidden"}],
                     "nextCursor": None})
    pin = {"model": "fixture-repair", "modelProvider": "openai"}
resuming = scenario.startswith("resume")
start = read("thread/resume" if resuming else "thread/start")
resume = {"threadId": thread_id, "excludeTurns": True} if resuming else {"ephemeral": True}
assert start["params"] == {**scope, **pin, **resume, "sandbox": "read-only", "allowProviderModelFallback": False}
thread_scope = [environment, {"environmentId": "local", "cwd": "/workspace"}] if scenario == "fallback" else [environment]
if scenario == "account_model_mismatch":
    pin["model"] = "other"
if scenario == "account_model_provider":
    pin["modelProvider"] = "other"
result(start, {
    **pin, "cwd": "/workspace", "approvalPolicy": "never",
    "sandbox": {"type": "readOnly", "networkAccess": False},
    "thread": {"id": "other-thread" if scenario == "resume_mismatch" else thread_id,
               "cwd": "/workspace", "environments": thread_scope},
})
turns = 0
while True:
    turn = read("turn/start")
    turns += 1
    turn_id = f"turn-{turns}"
    assert turn["params"] == {
        **scope, "threadId": thread_id, "sandboxPolicy": restricted,
        "input": [{"type": "text", "text": f"prompt {turns}", "text_elements": []}],
    }
    if scenario == "requests_auth":
        write({
            "id": "auth-request", "method": "account/chatgptAuthTokens/refresh",
            "params": {"reason": "unauthorized", "private": "fixture-private-marker"},
        })
    if turns == 1 and scenario != "no_policy":
        settings = {**scope, "sandboxPolicy": restricted}
        if scenario == "unrestricted":
            settings["sandboxPolicy"] = {"type": "externalSandbox", "networkAccess": "enabled"}
        event("thread/settings/updated", threadSettings=settings)
    if scenario == "account_rolling_before_ack":
        rolling_limit(limitId="codex", primary={"usedPercent": 69})
    result(turn, {"turn": {"id": turn_id}})
    if scenario in ("long_turn", "long_turn_no_terminal"):
        for number in range(129):
            for phase, status in (("started", "inProgress"), ("completed", "completed")):
                event("item/" + phase, turnId=turn_id, item={
                    "type": "commandExecution", "id": f"command-{number}", "status": status,
                })
        event("item/completed", turnId=turn_id, item={"type": "webSearch", "id": "search"})
        event("item/completed", turnId=turn_id, item={
            "type": "agentMessage", "id": "message", "phase": "final_answer", "text": "Final result",
        })
        if scenario == "long_turn_no_terminal":
            sys.exit(0)
        event("turn/completed", turn={"id": turn_id, "status": "completed"})
        continue
    if scenario == "cancel_turn":
        time.sleep(30)
    if scenario == "disconnect":
        event("thread/environment/disconnected", environmentId="fixture-worker")
    if scenario == "quota":
        event("turn/completed", turn={"id": turn_id, "status": "failed", "error": {
            "codexErrorInfo": "usageLimitExceeded", "message": "fixture-private-marker",
        }})
    write({"method": "account/rateLimits/updated", "params": {"secret": "fixture-private-marker"}})
    event("item/started", turnId=turn_id, item={
        "type": "commandExecution", "id": f"command-{turns}", "status": "inProgress",
        "command": "fixture-private-marker",
    })
    if scenario in ("account_rolling_secondary", "fixture_rolling_high"):
        rolling_limit(secondary={"usedPercent": 69})
    if scenario == "account_rolling_reached":
        rolling_limit(rateLimitReachedType="workspace_member_usage_limit_reached")
    if scenario == "account_rolling_spend_control":
        rolling_limit(spendControlReached=True, primary=None)
    if scenario == "account_rolling_noise":
        rolling_limit()
        rolling_limit(primary={"usedPercent": 2})
        rolling_limit(primary={"usedPercent": "99"}, secondary={"usedPercent": 99.5})
        rolling_limit(rateLimitReachedType="unexpected", spendControlReached="true")
    event("item/completed", turnId=turn_id, item={
        "type": "commandExecution", "id": f"command-{turns}", "status": "completed", "exitCode": 0,
        "aggregatedOutput": "fixture-private-marker",
    })
    event("item/completed", turnId=turn_id, item={
        "type": "fileChange", "id": f"patch-{turns}", "status": "completed",
        "changes": [{"path": "fixture-private-marker", "diff": "fixture-private-marker"}],
    })
    event("item/completed", turnId=turn_id, item={
        "type": "agentMessage", "id": f"message-{turns}", "text": f"Result {turns}", "phase": "final_answer",
    })
    event("item/completed", turnId=turn_id, item={
        "type": "agentMessage", "id": f"comment-{turns}", "text": "not final", "phase": "commentary",
    })
    if scenario == "usage_samples":
        def usage(total, incoming, outgoing, last, window, **details):
            event("thread/tokenUsage/updated", turnId=turn_id, tokenUsage={
                "total": {"totalTokens": total, "inputTokens": incoming, "outputTokens": outgoing, **details},
                "last": {"totalTokens": last},
                "modelContextWindow": window,
            })

        usage(False, 0, 0, 500, 1000)
        usage(0, 0, 0, 0, 1000)
        usage(40, 30, 10, 40, 64, cachedInputTokens=20, reasoningOutputTokens=4)
        usage(40, 30, 10, 900, 1000)
        usage(25, 20, 5, 25, 1000)
        usage(50, 29, 21, 10, 1000)
        usage(75, 50, 25, 35, 128, cachedInputTokens=35, reasoningOutputTokens=8)
        usage(100, -1, 40, 25, 1000)
        usage(111, 78, 33, True, 2**53, cachedInputTokens=100, reasoningOutputTokens=34)
        usage(150, 0, 0, 150, 150)
        usage(2**53, 100, 50, 10, 1000)
        usage(130, 95, 35, 100, 128, cachedInputTokens=60, reasoningOutputTokens=9)
    elif scenario != "no_usage":
        if resuming:
            event("thread/tokenUsage/updated", turnId=turn_id, tokenUsage={"total": {
                "inputTokens": 30, "outputTokens": 10, "totalTokens": 40,
            }})
        observed_turns = turns + int(resuming)
        event("thread/tokenUsage/updated", turnId=turn_id, tokenUsage={"total": {
            "inputTokens": observed_turns * 30,
            "outputTokens": observed_turns * 10,
            "totalTokens": observed_turns * 40,
            "hidden": "fixture-private-marker",
        }})
    if scenario == "child_usage":
        def usage(incoming, outgoing, **extra):
            return {"inputTokens": incoming, "outputTokens": outgoing,
                    "totalTokens": incoming + outgoing, **extra}

        def child_started(thread):
            write({"method": "turn/started", "params": {"threadId": thread, "turn": {"id": "active"}}})

        def child_usage(thread, total, *, last=None, turn="active"):
            write({"method": "thread/tokenUsage/updated", "params": {
                "threadId": thread, "turnId": turn, "tokenUsage": {"total": total, "last": last},
            }})

        child_started("unrelated")
        child_usage("unrelated", usage(900, 100), last=usage(900, 100))
        child_usage("known-before-spawn", usage(900, 100), last=usage(900, 100), turn="old")
        child_started("known-before-spawn")
        child_usage("known-before-spawn", usage(906, 102, cachedInputTokens=704),
                    last=usage(6, 2, cachedInputTokens=4))
        event("item/completed", turnId=turn_id, item={
            "type": "subAgentActivity", "id": "native-start", "kind": "started",
            "agentThreadId": "known-before-spawn",
        })
        event("item/completed", turnId=turn_id, item={
            "type": "collabAgentToolCall", "id": "native-spawn", "tool": "spawnAgent", "status": "completed",
            "receiverThreadIds": ["known-later", "known-with-no-usage"],
        })
        child_usage("known-before-spawn", usage(905, 101))
        child_usage("known-before-spawn", usage(909, 103, cachedInputTokens=705))
        child_started("known-later")
        child_usage("known-later", usage(10, 6), last=usage(10, 6))
        child_usage("known-with-no-usage", usage(900, 100), last=usage(10, 6))
    event("turn/completed", turn={"id": turn_id, "status": "completed", "error": None})
"""


class CodexSplitAppServerTests(unittest.TestCase):
    def test_long_turn_streams_all_tools_and_attests_search_outside_diagnostic_sample(self):
        events = []
        with CodexSplitAppServer(self.start_process("long_turn"), "fixture-worker", timeout=5) as client:
            client.start()
            result = client.turn("prompt 1", on_event=events.append)
        self.assertEqual(len(events), 259)
        self.assertEqual(result.tool_events, tuple(events[:256]))
        self.assertEqual(result.omitted_tool_events, 3)
        self.assertTrue(result.public_search_used)
        self.assertEqual(result.text, "Final result")

    def test_long_turn_still_needs_the_matching_terminal_status(self):
        with CodexSplitAppServer(self.start_process("long_turn_no_terminal"), "fixture-worker", timeout=5) as client:
            client.start()
            with self.assertRaisesRegex(CodexProtocolError, "exited before finishing"):
                client.turn("prompt 1")

    def test_long_turn_stops_at_separate_event_volume_limit(self):
        with patch("omnigent_factory_extension.codex_split_appserver.MAX_TOOL_EVENTS_PER_TURN", 258):
            with CodexSplitAppServer(self.start_process("long_turn"), "fixture-worker", timeout=5) as client:
                client.start()
                with self.assertRaisesRegex(CodexProtocolError, "exceeded 258 tool activity events"):
                    client.turn("prompt 1")

    def start_process(self, scenario):
        process = subprocess.Popen(
            [sys.executable, "-u", "-c", SERVER, scenario],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(self.cleanup_process, process)
        return process

    @staticmethod
    def cleanup_process(process):
        if process.poll() is None:
            process.kill()
            process.wait(timeout=2)
        for pipe in (process.stdin, process.stdout):
            if pipe and not pipe.closed:
                pipe.close()

    def assert_attachment_closed(self, process):
        self.assertIsNotNone(process.poll())
        self.assertTrue(process.stdin.closed)
        self.assertTrue(process.stdout.closed)

    def test_resumed_thread_rechecks_scope_and_only_reports_new_tokens(self):
        context = {"thread": "factory-thread", "usage": {"input_tokens": 30, "output_tokens": 10, "total_tokens": 40}}
        process = self.start_process("resume")
        with CodexSplitAppServer(process, "fixture-worker", timeout=5) as client:
            self.assertEqual(client.start(persistent=True, context=context), "factory-thread")
            usage = client.turn("prompt 1").usage
            self.assertEqual(usage, context["usage"])
            self.assertEqual(client.usage_baseline["total_tokens"], 80)
        process = self.start_process("resume_mismatch")
        with CodexSplitAppServer(process, "fixture-worker", timeout=5) as client:
            with self.assertRaisesRegex(CodexProtocolError, "unexpected thread configuration"):
                client.start(persistent=True, context=context)

    def test_pins_environment_and_returns_final_text_sanitized_events_and_current_usage(self):
        process = self.start_process("ok")
        observed = []
        with CodexSplitAppServer(process, "fixture-worker", timeout=3) as app_server:
            self.assertEqual(app_server.start(), "factory-thread")
            first = app_server.turn("prompt 1", on_event=observed.append)
            samples = []
            second = app_server.turn("prompt 2", on_usage=samples.append)
        self.assert_attachment_closed(process)

        self.assertEqual((first.thread_id, first.turn_id, first.text), ("factory-thread", "turn-1", "Result 1"))
        self.assertEqual((second.turn_id, second.text), ("turn-2", "Result 2"))
        self.assertEqual(first.usage, {"input_tokens": 30, "output_tokens": 10, "total_tokens": 40})
        self.assertEqual(second.usage, first.usage)
        self.assertEqual(samples, [{**second.usage, "usage_samples": 1}])
        self.assertEqual(tuple(observed), first.tool_events)
        self.assertEqual(first.tool_events, (
            CodexToolEvent("started", "commandExecution", "command-1", "inProgress"),
            CodexToolEvent("completed", "commandExecution", "command-1", "completed", exit_code=0),
            CodexToolEvent("completed", "fileChange", "patch-1", "completed", file_count=1),
        ))
        self.assertNotIn("fixture-private-marker", repr(first))

    def test_missing_reported_usage_remains_unknown(self):
        process = self.start_process("no_usage")
        with CodexSplitAppServer(process, "fixture-worker", timeout=3) as app_server:
            app_server.start()
            self.assertEqual(app_server.turn("prompt 1").usage, {})

    def test_reports_observed_child_usage_separately_and_only_for_confirmed_ids(self):
        process = self.start_process("child_usage")
        samples = []
        with CodexSplitAppServer(process, "fixture-worker", timeout=3) as app_server:
            app_server.start()
            result = app_server.turn("prompt 1", on_usage=samples.append)
        self.assertEqual(result.usage, {"input_tokens": 30, "output_tokens": 10, "total_tokens": 40})
        self.assertEqual(samples[-1], {
            **result.usage, "usage_samples": 1,
            "subagent_input_tokens": 19, "subagent_cached_input_tokens": 5, "subagent_output_tokens": 9,
            "subagent_total_tokens": 28, "subagents_usage_reported": 2, "subagents_cache_reported": 1,
        })
        self.assertEqual(samples[1]["subagents_usage_reported"], 1)

    def test_reports_distinct_increasing_usage_samples_and_valid_request_peaks(self):
        process = self.start_process("usage_samples")
        samples = []
        with CodexSplitAppServer(process, "fixture-worker", timeout=3) as app_server:
            app_server.start()
            result = app_server.turn("prompt 1", on_usage=samples.append)

        self.assertEqual([item["usage_samples"] for item in samples], [1, 2, 3, 4])
        self.assertEqual([item["total_tokens"] for item in samples], [40, 75, 111, 130])
        self.assertEqual([item.get("last_request_tokens") for item in samples], [40, 35, None, None])
        self.assertEqual([item["peak_request_tokens"] for item in samples], [40, 40, 40, 40])
        self.assertEqual([item.get("context_window") for item in samples], [64, 128, None, 128])
        self.assertNotIn("cached_input_tokens", samples[2])
        self.assertNotIn("reasoning_output_tokens", samples[2])
        self.assertEqual(result.usage, {
            "input_tokens": 95, "cached_input_tokens": 60, "output_tokens": 35,
            "reasoning_output_tokens": 9, "total_tokens": 130,
        })

    def test_subscription_preflight_confirms_exact_account_and_reported_usage_before_thread(self):
        for scenario in ("account_ok", "account_legacy"):
            with self.subTest(scenario=scenario):
                process = self.start_process(scenario)
                expectation = CodexAccountExpectation("fixture-workspace", "fixture-user", 69)
                self.assertNotIn("fixture-workspace", repr(expectation))
                with CodexSplitAppServer(
                    process, "fixture-worker", timeout=3, account_expectation=expectation,
                ) as app_server:
                    self.assertEqual(app_server.start(), "factory-thread")
                    self.assertEqual(app_server.turn("prompt 1").text, "Result 1")
                self.assert_attachment_closed(process)

    def test_subscription_preflight_denials_do_not_create_a_thread(self):
        for scenario, code in (
            ("account_wrong_user", "authorization"),
            ("account_wrong_workspace", "authorization"),
            ("account_no_workspace", "authorization"),
            ("account_api_key", "authorization"),
            ("account_read_error", "authorization"),
            ("account_limits_wrong_workspace", "authorization"),
            ("account_limits_no_workspace", "quota_unknown"),
            ("account_limit_blocked", "quota"),
            ("account_limit_unknown", "quota_unknown"),
            ("account_limit_reached", "quota"),
            ("account_limit_no_windows", "quota_unknown"),
            ("account_limit_malformed_window", "quota_unknown"),
            ("account_limit_malformed_spend_control", "quota_unknown"),
            ("account_limit_no_bucket", "quota_unknown"),
            ("account_limit_error", "quota_unknown"),
            ("account_ok", "quota"),
        ):
            with self.subTest(scenario=scenario):
                process = self.start_process(scenario)
                expectation = CodexAccountExpectation("fixture-workspace", "fixture-user", 68)
                app_server = CodexSplitAppServer(
                    process, "fixture-worker", timeout=3, account_expectation=expectation,
                )
                with patch.object(app_server, "_request", wraps=app_server._request) as requests:
                    with self.assertRaises(CodexAccountPreflightFailed) as raised:
                        app_server.start()
                    self.assertNotIn("thread/start", [call.args[0] for call in requests.call_args_list])
                self.assertEqual(raised.exception.code, code)
                self.assertNotIn("fixture-", str(raised.exception))
                self.assert_attachment_closed(process)

    def test_approved_model_requires_catalog_and_exact_openai_thread_before_turn(self):
        for scenario in ("account_model_ok", "account_model_hidden", "account_model_mismatch", "account_model_provider"):
            with self.subTest(scenario=scenario):
                process = self.start_process(scenario)
                expectation = CodexAccountExpectation("fixture-workspace", "fixture-user", 90, "fixture-repair")
                server = CodexSplitAppServer(process, "fixture-worker", timeout=3, account_expectation=expectation)
                with patch.object(server, "_request", wraps=server._request) as requests:
                    if scenario == "account_model_ok":
                        self.assertEqual(server.start(), "factory-thread")
                        turn = server.turn("prompt 1")
                        self.assertEqual(turn.text, "Result 1")
                        self.assertEqual(turn.model, "fixture-repair")
                    else:
                        with self.assertRaisesRegex(CodexProtocolError, "model"):
                            server.start()
                        methods = [call.args[0] for call in requests.call_args_list]
                        self.assertNotIn("turn/start", methods)
                        if scenario.endswith("hidden"):
                            self.assertNotIn("thread/start", methods)

    def test_rejects_partial_account_opt_in(self):
        for fields in (("fixture-workspace", "", 90), ("", "fixture-user", 90),
                       ("fixture-workspace", "fixture-user", True)):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                CodexAccountExpectation(*fields)

    def test_subscription_rolling_limit_stops_before_or_during_a_turn(self):
        expectation = CodexAccountExpectation("fixture-workspace", "fixture-user", 69)
        for scenario in (
            "account_rolling_before_ack", "account_rolling_secondary",
            "account_rolling_reached", "account_rolling_spend_control",
        ):
            with self.subTest(scenario=scenario):
                process = self.start_process(scenario)
                app_server = CodexSplitAppServer(
                    process, "fixture-worker", timeout=3, account_expectation=expectation,
                )
                app_server.start()
                observed = []
                with self.assertRaises(CodexAccountPreflightFailed) as raised:
                    app_server.turn("prompt 1", on_event=observed.append)
                self.assertEqual(raised.exception.code, "quota")
                expected_events = [] if scenario.endswith("before_ack") else ["started"]
                self.assertEqual([event.event for event in observed], expected_events)
                self.assert_attachment_closed(process)

    def test_sparse_non_high_updates_and_fixture_updates_leave_turns_unchanged(self):
        for scenario, expectation in (
            ("account_rolling_noise", CodexAccountExpectation("fixture-workspace", "fixture-user", 69)),
            ("fixture_rolling_high", None),
        ):
            with self.subTest(scenario=scenario):
                process = self.start_process(scenario)
                with CodexSplitAppServer(
                    process, "fixture-worker", timeout=3, account_expectation=expectation,
                ) as app_server:
                    app_server.start()
                    self.assertEqual(app_server.turn("prompt 1").text, "Result 1")
                self.assert_attachment_closed(process)

    def test_refuses_a_second_environment_even_if_the_first_matches(self):
        process = self.start_process("fallback")
        app_server = CodexSplitAppServer(process, "fixture-worker", timeout=3)
        with self.assertRaisesRegex(CodexProtocolError, "unexpected thread configuration"):
            app_server.start()
        self.assert_attachment_closed(process)

    def test_requires_the_restricted_turn_policy_and_never_answers_server_requests(self):
        for scenario, failure in (
            ("unrestricted", "restricted execution environment"),
            ("no_policy", "did not confirm the turn"),
            ("requests_auth", "server request"),
            ("disconnect", "execution environment disconnected"),
        ):
            with self.subTest(scenario=scenario):
                process = self.start_process(scenario)
                app_server = CodexSplitAppServer(process, "fixture-worker", timeout=3)
                app_server.start()
                with self.assertRaisesRegex(CodexProtocolError, failure):
                    app_server.turn("prompt 1")
                self.assert_attachment_closed(process)

    def test_allows_a_typed_quota_failure_without_raw_error_text(self):
        process = self.start_process("quota")
        app_server = CodexSplitAppServer(process, "fixture-worker", timeout=3)
        app_server.start()
        with self.assertRaises(CodexTurnFailed) as raised:
            app_server.turn("prompt 1")
        self.assertEqual(raised.exception.code, "usageLimitExceeded")
        self.assertNotIn("fixture-private-marker", str(raised.exception))
        self.assert_attachment_closed(process)

    def test_closes_on_deadline_during_initialization(self):
        process = self.start_process("stall")
        app_server = CodexSplitAppServer(process, "fixture-worker", timeout=0.2)
        with self.assertRaises(TimeoutError):
            app_server.start()
        self.assert_attachment_closed(process)

    def test_closes_on_the_appserver_turn_deadline(self):
        process = self.start_process("cancel_turn")
        app_server = CodexSplitAppServer(process, "fixture-worker", timeout=3)
        app_server.start()
        app_server.timeout = 0.2
        with self.assertRaises(TimeoutError) as raised:
            app_server.turn("prompt 1")
        self.assertIsInstance(raised.exception, codex_split_appserver.CodexAppServerDeadline)
        self.assert_attachment_closed(process)

    def test_closes_when_cancelled_during_a_turn(self):
        process = self.start_process("cancel_turn")
        stop_at = float("inf")
        app_server = CodexSplitAppServer(
            process, "fixture-worker", timeout=3, cancelled=lambda: time.monotonic() >= stop_at,
        )
        app_server.start()
        stop_at = time.monotonic() + 0.15
        with self.assertRaises(CodexCancelled):
            app_server.turn("prompt 1")
        self.assert_attachment_closed(process)

    def test_bounds_lines_and_correlates_response_ids(self):
        for scenario, failure in (("oversize", "size limit"), ("bad_reply_id", "response ID")):
            with self.subTest(scenario=scenario):
                process = self.start_process(scenario)
                app_server = CodexSplitAppServer(process, "fixture-worker", timeout=3)
                with self.assertRaisesRegex(CodexProtocolError, failure):
                    app_server.start()
                self.assert_attachment_closed(process)


if __name__ == "__main__":
    unittest.main()
