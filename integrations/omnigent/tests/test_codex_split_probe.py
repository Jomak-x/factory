"""Focused tests for the isolated, redacted Codex status entry point."""

from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from omnigent_factory_extension import codex_split_probe as probe
from omnigent_factory_extension.codex_credentials import (
    CodexCredentialsBusy, CodexCredentialsMissing, CodexCredentialsUnavailable,
)
from omnigent_factory_extension.codex_split_appserver import (
    CodexAccountExpectation, CodexProtocolError, CodexSplitAppServer, account_probe_status,
)


EXPECTATION = CodexAccountExpectation("fixture-workspace", "fixture-user", 80)
PROXY = "http://172.24.0.20:9080"
IDENTITY = {
    "account": {
        "type": "chatgpt", "email": "private-fixture@example.test",
        "name": "private fixture name", "planType": "pro",
    },
    "workspaceRouting": {"chatgptAccountId": EXPECTATION.workspace_id},
    "userId": EXPECTATION.user_id,
}
QUOTA = {
    "accountId": EXPECTATION.workspace_id, "ordinaryUsageAllowed": True,
    "rateLimitsByLimitId": {
        "codex": {
            "limitId": "codex",
            "primary": {"usedPercent": 29, "resetsAt": 2_000_000_000, "windowDurationMins": 60},
            "secondary": {"usedPercent": 10, "resetsAt": None, "windowDurationMins": None},
        },
        "private other bucket": {"primary": {"usedPercent": 98}},
    },
    "rateLimitUpsell": {"title": "private fixture billing banner"},
}


def client_with(account, limits):
    client = object.__new__(CodexSplitAppServer)
    client._thread_id = None
    client._account_expectation = EXPECTATION
    client.timeout = 4
    client._operation = nullcontext
    responses = {"initialize": {}, "account/read": account, "account/rateLimits/read": limits}

    def request(method, *_):
        result = responses[method]
        if isinstance(result, Exception):
            raise result
        return result

    client._request = Mock(side_effect=request)
    client._write = Mock()
    return client


def methods(client):
    return [call.args[0] for call in client._request.call_args_list]


class AppServerProbeTests(unittest.TestCase):
    def test_prepaid_credits_can_extend_the_pinned_account_but_cannot_override_spend_controls(self):
        bucket = {**QUOTA["rateLimitsByLimitId"]["codex"], "primary": {"usedPercent": 100},
                  "rateLimitReachedType": "rate_limit_reached",
                  "credits": {"hasCredits": True, "unlimited": False, "balance": "2500.0123456789",
                              "private": "omit"}}
        limits = {**QUOTA, "ordinaryUsageAllowed": False, "rateLimitsByLimitId": {"codex": bucket}}
        client = client_with(IDENTITY, limits)
        self.assertEqual(client.probe_account()["limit_status"], "low")
        client._account_expectation = CodexAccountExpectation(
            EXPECTATION.workspace_id, EXPECTATION.user_id, 98, allow_prepaid_credits=True,
        )
        snapshot = client.probe_account()
        self.assertEqual(snapshot["limit_status"], "reported")
        self.assertEqual(snapshot["credit_balance"], "2500.0123456789")
        self.assertIs(snapshot["credit_usage_allowed"], True)
        self.assertNotIn("private", json.dumps(snapshot))
        bucket["spendControlReached"] = True
        self.assertEqual(client.probe_account()["limit_status"], "low")
        self.assertNotIn("credit_usage_allowed", client.probe_account())

    def test_observation_reports_only_bounded_included_quota(self):
        client = client_with(IDENTITY, QUOTA)
        snapshot = client.probe_account()
        self.assertEqual(methods(client), ["initialize", "account/read", "account/rateLimits/read"])
        self.assertEqual(client._request.call_args.args[1], {
            "excludeResetCreditDetails": True, "supportsLunaReserve": False,
        })
        observed = snapshot["observed_at"]
        self.assertIsInstance(observed, int)
        self.assertEqual(snapshot, account_probe_status(
            "connected", plan="pro", limit_status="reported", ordinary_usage_allowed=True, observed_at=observed,
            limits=[
                {"name": "primary", "used_percent": 29, "resets_at": 2_000_000_000, "window_minutes": 60},
                {"name": "secondary", "used_percent": 10, "resets_at": None, "window_minutes": None},
            ],
        ))
        self.assertNotIn("private", json.dumps(snapshot))
        self.assertNotIn(EXPECTATION.workspace_id, json.dumps(snapshot))
        self.assertNotIn(EXPECTATION.user_id, json.dumps(snapshot))

    def test_account_mismatch_and_signed_out_skip_quota(self):
        for account, status in (
            ({**IDENTITY, "userId": "fixture-other-user"}, "unexpected_account"),
            ({**IDENTITY, "userId": None}, "unknown"),
            ({**IDENTITY, "account": {"type": "apiKey"}}, "unexpected_account"),
            ({"account": None}, "signed_out"),
        ):
            with self.subTest(status=status):
                client = client_with(account, QUOTA)
                snapshot = client.probe_account()
                self.assertEqual((snapshot["status"], snapshot["limit_status"]),
                                 (status, "unknown"))
                self.assertEqual(snapshot["limits"], [])
                self.assertIsNone(snapshot["plan"])
                self.assertEqual(methods(client), ["initialize", "account/read"])

    def test_observation_preserves_a_weekly_only_account_in_either_slot(self):
        weekly = {"usedPercent": 38, "resetsAt": 2_000_000_000, "windowDurationMins": 10080}
        for slot, other in (("primary", "secondary"), ("secondary", "primary")):
            with self.subTest(slot=slot):
                limits = {**QUOTA, "rateLimitsByLimitId": {
                    "codex": {"limitId": "codex", slot: weekly, other: None},
                }}
                snapshot = client_with(IDENTITY, limits).probe_account()
                self.assertEqual(snapshot["limit_status"], "reported")
                self.assertEqual(snapshot["limits"], [{
                    "name": slot, "used_percent": 38, "resets_at": 2_000_000_000, "window_minutes": 10080,
                }])

    def test_quota_requires_matching_workspace_and_confirmed_ordinary_usage(self):
        high = {
            **QUOTA,
            "rateLimitsByLimitId": {"codex": {"primary": {"usedPercent": 80}}},
        }
        for report, status, limit in (
            (high, "connected", "low"),
            ({**QUOTA, "ordinaryUsageAllowed": False}, "connected", "low"),
            ({**QUOTA, "ordinaryUsageAllowed": None}, "connected", "unknown"),
            ({**QUOTA, "accountId": None}, "connected", "unknown"),
            ({**QUOTA, "accountId": "fixture-other-workspace"}, "unexpected_account", "unknown"),
            (CodexProtocolError("private failure"), "connected", "unknown"),
        ):
            with self.subTest(limit=limit, status=status):
                client = client_with(IDENTITY, report)
                snapshot = client.probe_account()
                self.assertEqual((snapshot["status"], snapshot["limit_status"]), (status, limit))
                self.assertEqual(methods(client), ["initialize", "account/read", "account/rateLimits/read"])
                if status != "connected" or not isinstance(report, dict) or report.get("accountId") is None:
                    self.assertEqual(snapshot["limits"], [])
                    self.assertIsNone(snapshot["ordinary_usage_allowed"])

    def test_identify_reads_only_exact_stable_ids(self):
        client = client_with(IDENTITY, QUOTA)
        self.assertEqual(client.identify_account(), {
            "workspace_id": EXPECTATION.workspace_id, "user_id": EXPECTATION.user_id,
        })
        self.assertEqual(methods(client), ["initialize", "account/read"])
        unknown = client_with({"account": None}, QUOTA)
        self.assertEqual(unknown.identify_account(), {"status": "unknown"})
        self.assertEqual(methods(unknown), ["initialize", "account/read"])


class EntrypointTests(unittest.TestCase):
    def test_proxy_requires_canonical_credential_free_ipv4(self):
        self.assertEqual(probe.ipv4_proxy(PROXY), PROXY)
        for malformed in (
            "http://localhost:9080", "http://[::1]:9080", PROXY + "/", PROXY + "\n",
            "https://172.24.0.20:9080", "http://name:secret@172.24.0.20:9080",
            "http://172.24.0.20:0", "http://172.24.0.20:66000", None,
        ):
            with self.subTest(malformed=malformed):
                with self.assertRaises(ValueError):
                    probe.ipv4_proxy(malformed)

    def test_probe_holds_the_lease_only_for_the_pinned_process(self):
        events = []
        lease = Mock(descriptor=37, snapshot=None)
        lease.link_into.side_effect = lambda path: events.append(("linked", path))
        app_server = Mock()
        app_server.probe_account.return_value = account_probe_status("connected", plan="pro")

        @contextmanager
        def lease_context(**_):
            events.append(("lease", None))
            try:
                yield lease
            finally:
                events.append(("lease_exited", None))

        @contextmanager
        def start_process(command, **options):
            self.assertEqual(command, [probe.CODEX, "app-server", "--listen", "stdio://"])
            self.assertEqual(options["pass_fds"], (37,))
            self.assertEqual(options["stderr"], subprocess.DEVNULL)
            env = options["env"]
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotIn("ALL_PROXY", env)
            self.assertEqual(env["HTTPS_PROXY"], PROXY)
            home = Path(env["CODEX_HOME"])
            self.assertEqual(home.parent, options["cwd"])
            self.assertEqual((home / "config.toml").read_text(), probe.PROBE_CONFIG)
            yield object()
            events.append(("process_exited", None))

        with (
            patch.dict(os.environ, {"OPENAI_API_KEY": "private ambient key", "ALL_PROXY": "ambient proxy"}),
            patch.object(probe, "codex_turn_lease", side_effect=lease_context),
            patch.object(probe.subprocess, "Popen", side_effect=start_process),
            patch.object(probe, "CodexSplitAppServer", return_value=nullcontext(app_server)),
        ):
            self.assertEqual(probe.probe_status(EXPECTATION, PROXY), app_server.probe_account.return_value)
        self.assertEqual([event for event, _ in events], ["lease", "linked", "process_exited", "lease_exited"])
        self.assertFalse(events[1][1].exists())

    def test_missing_busy_and_unsafe_credentials_do_not_launch_codex(self):
        for error, status in (
            (CodexCredentialsMissing(), "signed_out"),
            (CodexCredentialsBusy(), "busy"),
            (CodexCredentialsUnavailable(), "unknown"),
        ):
            with self.subTest(status=status):
                with patch.object(probe, "codex_turn_lease", side_effect=error):
                    with patch.object(probe.subprocess, "Popen") as start:
                        result = probe.probe_status(EXPECTATION, PROXY)
                        self.assertEqual(result["status"], status)
                        self.assertEqual(result["limits"], [])
                        self.assertNotIn("private", json.dumps(result))
                        self.assertEqual(probe.identify_status(PROXY), {"status": "unknown"})
                        start.assert_not_called()

    def test_failed_isolated_probe_rechecks_the_same_login_with_refresh_enabled(self):
        denied = Mock()
        denied.probe_account.return_value = account_probe_status("connected")
        recovered = Mock()
        recovered.probe_account.return_value = account_probe_status("connected", limit_status="reported")
        with patch.object(probe, "_leased_app_server", side_effect=[
            nullcontext((denied, True)), nullcontext((recovered, False)),
        ]) as start:
            self.assertEqual(probe.probe_status(EXPECTATION, PROXY), recovered.probe_account.return_value)
        self.assertEqual(start.call_args.kwargs, {"expectation": EXPECTATION, "snapshot": False})

    def test_identify_is_explicit_and_excludes_normal_probe_arguments(self):
        redacted = StringIO()
        conflicting = ["probe", "--identify", "--egress-proxy", PROXY, "--user-id", "private-fixture-user"]
        with patch.object(sys, "argv", conflicting), redirect_stderr(redacted):
            with self.assertRaises(SystemExit) as error:
                probe.main()
        self.assertEqual(error.exception.code, 2)
        self.assertNotIn("private-fixture-user", redacted.getvalue())
        output = StringIO()
        argv = ["probe", "--identify", "--egress-proxy", PROXY]
        identities = {"workspace_id": EXPECTATION.workspace_id, "user_id": EXPECTATION.user_id}
        with patch.object(sys, "argv", argv), redirect_stdout(output):
            with patch.object(probe, "identify_status", return_value=identities):
                probe.main()
        self.assertEqual(json.loads(output.getvalue()), identities)


if __name__ == "__main__":
    unittest.main()
