"""Codex quota policy, recovery, and retained workspace regressions."""
import asyncio
import os
from pathlib import Path
import tempfile
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import call, Mock, patch

from factory.accounts import AccountPause, AccountRoutes
from factory.codex_broker_probe import BrokerAccountProbe
from factory.engine import Conflict, Controller
from factory.gitops import git
from factory.omnigent_runner import OmnigentRunner


PRIMARY = "/tmp/factory-primary.sock"
SECONDARY = "/tmp/factory-secondary.sock"


def configuration():
    return {
        "default": "codex",
        "routes": [
            {"id": "codex", "label": "Codex primary", "kind": "subscription",
             "agent_id": "ag_primary", "codex_socket": PRIMARY},
            {"id": "codex-backup", "label": "Codex backup", "kind": "subscription",
             "agent_id": "ag_backup", "codex_socket": SECONDARY},
            {"id": "billed", "label": "Billed gateway", "kind": "paid", "agent_id": "ag_paid"},
        ],
    }


def account_report(used=32, allowed=True, kind="chatgpt"):
    return {"account": {"type": kind, "email": "private@example.test", "planType": "plus"}}, {
        "ordinaryUsageAllowed": allowed,
        "rateLimits": {"limitId": "codex", "primary": {
            "usedPercent": used, "resetsAt": 2500000000, "windowDurationMins": 300,
        }},
    }


class AccountPolicyTests(unittest.TestCase):
    def test_codex_first_usage_is_private_and_other_routes_never_selected_automatically(self):
        def probe(socket):
            return account_report(98 if socket == PRIMARY else 32)

        routes = AccountRoutes(configuration(), probe=probe)
        status = routes.catalog()
        self.assertEqual(status["selected_route"], "codex")
        self.assertEqual(status["neon"], {"status": "unknown", "reported_credits": None})
        primary = status["accounts"][0]
        self.assertEqual(primary["limits"][0]["used_percent"], 98)
        self.assertEqual(primary["resets_at"], 2500000000)
        self.assertNotIn("email", primary)
        with self.assertRaises(AccountPause) as paused:
            routes.select()
        self.assertEqual(paused.exception.reason, "quota")
        self.assertEqual(routes.select("codex-backup")[0].id, "codex-backup")

    def test_reset_time_never_counts_as_confirmed_recovery_and_key_auth_is_rejected(self):
        routes = AccountRoutes(configuration(), probe=lambda _: account_report(32, None))
        self.assertEqual(routes.select()[1]["limit_status"], "reported")
        with self.assertRaises(AccountPause) as paused:
            routes.select(require_recovered=True)
        self.assertEqual(paused.exception.reason, "quota_unknown")
        routes.probe = lambda _: account_report(kind="apiKey")
        with self.assertRaises(AccountPause) as paused:
            routes.select()
        self.assertEqual(paused.exception.reason, "authorization")

    def test_paid_requires_a_user_cap_and_an_enforced_runtime_permit(self):
        routes = AccountRoutes(configuration(), probe=lambda _: account_report())
        with self.assertRaisesRegex(AccountPause, "enforced spend cap"):
            routes.select("billed", run_id="run", approved_cap_cents=100)
        approvals = []

        def enforced(route, run_id, limit):
            approvals.append((route.id, run_id, limit))
            return limit == 80

        routes.paid_permit = enforced
        with self.assertRaises(AccountPause):
            routes.select("billed", run_id="run")
        with self.assertRaises(AccountPause):
            routes.select("billed", run_id="run", approved_cap_cents=100)
        self.assertEqual(routes.select("billed", run_id="run", approved_cap_cents=80)[0].id, "billed")
        self.assertEqual(approvals, [("billed", "run", 100), ("billed", "run", 80)])

    def test_named_route_with_mismatched_workspace_fails_closed(self):
        config = configuration()
        config["routes"][0]["workspace_id"] = "primary_workspace"
        good_account, report = account_report()
        good_account["workspaceRouting"] = {"chatgptAccountId": "primary_workspace"}
        report["accountId"] = "other_workspace"
        routes = AccountRoutes(config, probe=lambda _: (good_account, report))
        with self.assertRaises(AccountPause) as paused:
            routes.select()
        self.assertEqual(paused.exception.snapshot["status"], "unexpected_account")

    def test_pinned_users_in_the_same_workspace_are_distinct(self):
        config = configuration()
        config["routes"][0].update(workspace_id="shared_workspace", user_id="approved_user")
        account, report = account_report()
        account["workspaceRouting"] = {"chatgptAccountId": "shared_workspace"}
        routes = AccountRoutes(config, probe=lambda _: (account, report))
        for identity in (None, "another_user"):
            with self.subTest(identity=identity):
                account["userId"] = identity
                with self.assertRaises(AccountPause) as paused:
                    routes.select()
                self.assertEqual(paused.exception.snapshot["status"], "unexpected_account")
        account["userId"] = "approved_user"
        _, snapshot = routes.select()
        self.assertEqual(snapshot["status"], "connected")
        self.assertNotIn("user_id", snapshot)

    @staticmethod
    def broker_configuration(directory):
        return {"routes": [{"id": "codex", "label": "Codex primary", "kind": "subscription",
                            "agent_id": "ag_primary", "workspace_id": "approved_workspace", "user_id": "approved_user",
                            "codex_broker": {"credential_directory": str(directory), "image": "sha256:" + "a" * 64,
                                             "network": "factory-codex-account", "egress_proxy": "http://10.213.77.2:3128",
                                             "overage_disabled": True}}]}

    def test_broker_admission_requires_recent_included_allowance_and_limits(self):
        config = self.broker_configuration("/private/codex")
        now = 2000000000
        report = {"status": "connected", "observed_at": now, "limit_status": "reported",
                  "limits": [{"name": "primary", "used_percent": 29, "resets_at": now + 300}],
                  "ordinary_usage_allowed": True, "plan": "plus", "email": "secret@example.test"}
        calls = []

        def probe(route, threshold):
            calls.append((route.id, threshold))
            return report

        with self.assertRaisesRegex(ValueError, "managed split Codex"):
            AccountRoutes(config)
        routes = AccountRoutes(config, broker_probe=probe, now=lambda: now)
        account = routes.bind()
        self.assertNotIn("email", account.snapshot)
        with account.broker_turn_lock():
            with self.assertRaises(AccountPause) as busy:
                routes.select()
            self.assertEqual(busy.exception.reason, "account_busy")
            self.assertEqual(busy.exception.snapshot["observed_at"], now)
        self.assertEqual(calls, [("codex", 98)])
        for changes, reason in (({"ordinary_usage_allowed": None}, "quota_unknown"),
                                ({"observed_at": now - 120}, "quota_unknown"),
                                ({"limits": []}, "quota_unknown"),
                                ({"limit_status": "low"}, "quota")):
            with self.subTest(changes=changes):
                original = report.copy()
                report.update(changes)
                with self.assertRaises(AccountPause) as blocked:
                    routes.select()
                self.assertEqual(blocked.exception.reason, reason)
                report = original

    def test_prepaid_credit_admission_is_opt_in_and_rechecks_staleness(self):
        config = self.broker_configuration("/private/codex")
        now = 2_000_000_000
        report = {
            "status": "connected", "observed_at": now, "limit_status": "reported",
            "ordinary_usage_allowed": False, "limits": [{"name": "primary", "used_percent": 100}],
            "credit_usage_allowed": True, "credit_balance": "2500.0123456789",
        }
        with self.assertRaises(AccountPause):
            AccountRoutes(config, broker_probe=lambda *_: report, now=lambda: now).select()
        config["routes"][0]["codex_broker"]["allow_prepaid_credits"] = True
        routes = AccountRoutes(config, broker_probe=lambda *_: report, now=lambda: now)
        snapshot = routes.select(require_recovered=True)[1]
        self.assertEqual(snapshot["credit_balance"], "2500.0123456789")
        self.assertIs(snapshot["ordinary_usage_allowed"], False)
        self.assertIs(snapshot["credit_usage_allowed"], True)
        report["observed_at"] -= 61
        with self.assertRaises(AccountPause):
            routes.select(require_recovered=True)

    def test_owner_credit_preference_survives_restart_and_changes_next_binding(self):
        config = self.broker_configuration("/private/codex")
        config["routes"][0]["codex_broker"]["allow_prepaid_credits"] = True
        used = 98
        now = 2_000_000_000

        def probe(route, cutoff):
            permitted = route.broker.allow_prepaid_credits
            return {"status": "connected", "observed_at": now, "ordinary_usage_allowed": True,
                    "limit_status": "reported" if permitted or used < cutoff else "low",
                    "limits": [{"name": "primary", "used_percent": used, "window_minutes": 10080,
                                "resets_at": now + 300}],
                    "credit_usage_allowed": permitted, "credit_balance": "2500"}

        with tempfile.TemporaryDirectory() as root:
            controller = Controller(root)
            controller.accounts = AccountRoutes(config, broker_probe=probe, now=lambda: now,
                                                credit_preference=controller.codex_credits_enabled)
            existing = controller.accounts.bind()
            self.assertIs(existing.route.broker.allow_prepaid_credits, True)
            setting = controller.codex_credit_setting()
            self.assertTrue(setting["available"])
            self.assertTrue(setting["enabled"])
            self.assertEqual(setting["remaining_percent"], 2)
            account, = setting["accounts"]
            self.assertEqual(account["label"], "Codex primary")
            self.assertEqual(account["credit_balance"], "2500")
            self.assertEqual(account["limits"], [
                {"name": "primary", "used_percent": 98, "window_minutes": 10080, "resets_at": now + 300},
            ])
            controller.codex_credit_setting(enabled=False)
            with self.assertRaises(AccountPause) as stopped:
                controller.accounts.bind()
            self.assertEqual(stopped.exception.reason, "quota")
            self.assertIs(existing.route.broker.allow_prepaid_credits, True)
            self.assertIs(controller.accounts.routes["codex"].broker.allow_prepaid_credits, True)

            restarted = Controller(root)
            restarted.accounts = AccountRoutes(config, broker_probe=probe, now=lambda: now,
                                               credit_preference=restarted.codex_credits_enabled)
            self.assertFalse(restarted.codex_credit_setting()["enabled"])
            used = 97
            self.assertFalse(restarted.accounts.bind().route.broker.allow_prepaid_credits)
            restarted.codex_credit_setting(enabled=True)
            used = 98
            self.assertTrue(restarted.accounts.bind().snapshot["credit_usage_allowed"])

    def test_account_probe_mounts_only_the_registered_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "operator" / "codex"
            root = Path(temporary) / "data"
            events = []

            def call(*args, **kwargs):
                events.append((args, kwargs))
                return SimpleNamespace(returncode=0, stdout='{"status":"signed_out"}')

            control = SimpleNamespace(check_credential_directory=lambda path: path,
                                      check_account_network=lambda net, proxy: events.append((net, proxy)),
                                      spool=Path(temporary), call=call,
                                      prepare_account_resolver=lambda scratch: ["--mount", f"type=bind,src={scratch}/account-resolv.conf,dst=/etc/resolv.conf,readonly"])
            probe = BrokerAccountProbe(control, "1000:1000", root)
            config = self.broker_configuration(directory)
            routes = AccountRoutes(config, broker_probe=probe)
            with self.assertRaises(AccountPause) as paused:
                routes.select()
            self.assertEqual(paused.exception.snapshot["status"], "signed_out")
            options, _ = events[-1]
            self.assertEqual(options[0], "run")
            self.assertNotIn("--label", options)
            mounts = [options[index + 1] for index, token in enumerate(options) if token == "--mount"]
            self.assertEqual(len(mounts), 2)
            self.assertTrue(mounts[0].endswith("/account-resolv.conf,dst=/etc/resolv.conf,readonly"))
            self.assertEqual(mounts[1], f"type=bind,src={directory},dst=/run/factory-credentials")
            self.assertIn("omnigent_factory_extension.codex_split_probe", options)

    def test_split_startup_sweeps_the_label_used_by_controller_probes(self):
        from fastapi.testclient import TestClient

        from factory.app import make_app
        from factory.live import FactoryLive

        with tempfile.TemporaryDirectory() as temporary:
            private = Path(temporary)
            root = private / "data"
            directory = private / "operator" / "codex"
            control = SimpleNamespace(
                check_credential_directory=lambda path: path,
                check_account_network=Mock(), spool=private, prepare_account_resolver=lambda _: [],
                call=Mock(return_value=SimpleNamespace(returncode=0, stdout='{"status":"signed_out"}')),
            )
            live = object.__new__(FactoryLive)
            live.docker = ["docker"]
            live.container_user = "1000:1000"
            live.container_label = "private-factory=" + "a" * 32
            live.omnigent = SimpleNamespace(subscription_split=True, control=control, clean_orphans=Mock(),
                                            spool=private, url="http://127.0.0.1:3010")
            orphan = "b" * 12
            daemon = "docker-engine-fixture"
            with (
                patch.dict(os.environ, {"FACTORY_PASSWORD": "fixture-password-for-test", "FACTORY_STAGE_TOKEN": ""}),
                patch("factory.live.FactoryLive", return_value=live),
                patch("factory.live.execute", side_effect=[
                    (0, daemon), (0, orphan), (0, orphan), (0, daemon), (0, ""),
                ]) as execute,
            ):
                config = {"live": {"fixture": True}, "accounts": self.broker_configuration(directory)}
                app = make_app(root, config, worker=False)
                with TestClient(app):
                    self.assertEqual(execute.call_args_list, [
                        call(["docker", "info", "--format", "{{.ID}}"], timeout=15),
                        call(["docker", "ps", "-aq", "--filter", "label=" + live.container_label], timeout=15),
                        call(["docker", "rm", "--force", orphan], timeout=20),
                    ])
                    live.omnigent.clean_orphans.assert_called_once_with()
                    accounts = app.state.service.accounts
                    self.assertEqual(accounts.broker_probe(accounts.routes["codex"], 90)["status"], "signed_out")
                    command = control.call.call_args.args
                    self.assertEqual(command[command.index("--label") + 1], live.container_label)
                    self.assertIn(f"type=bind,src={directory},dst=/run/factory-credentials", command)

    def test_broker_catalog_returns_while_a_single_probe_is_running(self):
        started, release = Event(), Event()
        calls = []

        def probe(route, threshold):
            calls.append((route.id, threshold))
            started.set()
            release.wait(3)
            return {"status": "connected", "limit_status": "reported", "observed_at": int(time.time()),
                    "ordinary_usage_allowed": True, "limits": [{"name": "primary", "used_percent": 10}]}

        routes = AccountRoutes(self.broker_configuration("/private/codex"), broker_probe=probe)
        try:
            self.assertEqual(routes.catalog()["accounts"][0]["status"], "unknown")
            self.assertTrue(started.wait(1))
            self.assertEqual(routes.catalog()["accounts"][0]["status"], "unknown")
        finally:
            release.set()
            routes.close()
        self.assertEqual(routes.catalog()["accounts"][0]["status"], "connected")
        self.assertEqual(calls, [("codex", 98)])

    def test_distinct_broker_accounts_can_share_the_registered_split_profile(self):
        config = self.broker_configuration("/private/primary")
        backup = self.broker_configuration("/private/backup")["routes"][0]
        backup.update(id="codex-backup", workspace_id="workspace:backup", user_id="user.backup")
        config["routes"].append(backup)
        routes = AccountRoutes(config, broker_probe=lambda *_: {})
        self.assertEqual(routes.routes["codex-backup"].agent_id, routes.routes["codex"].agent_id)
        self.assertEqual(routes.routes["codex-backup"].workspace_id, "workspace:backup")
        backup["codex_broker"]["credential_directory"] = "/private/primary/child"
        with self.assertRaisesRegex(ValueError, "separate credential directories"):
            AccountRoutes(config, broker_probe=lambda *_: {})

    def test_broker_aliases_share_the_account_turn_lease(self):
        config = self.broker_configuration("/private/primary")
        alias = self.broker_configuration("/private/alias")["routes"][0]
        alias.update(id="alias")
        alternate = self.broker_configuration("/private/alternate")["routes"][0]
        alternate.update(id="alternate", workspace_id="other_workspace", user_id="other_user")
        config["routes"].extend([alias, alternate])
        probe = Mock(return_value={"status": "connected", "ordinary_usage_allowed": True,
                                   "observed_at": int(time.time()), "limit_status": "reported",
                                   "limits": [{"name": "primary", "used_percent": 30}]})
        routes = AccountRoutes(config, broker_probe=probe)
        self.addCleanup(routes.close)
        account = routes.bind()
        with account.broker_turn_lock():
            self.assertEqual(routes.broker_catalog_snapshot(routes.routes["alias"])["status"], "busy")
            with self.assertRaises(AccountPause) as blocked:
                routes.bind("alias")
            self.assertEqual(blocked.exception.reason, "account_busy")
            self.assertEqual(probe.call_count, 1)
            self.assertEqual(routes.bind("alternate").route.id, "alternate")
        self.assertEqual(routes.bind("alias").route.id, "alias")
        self.assertEqual(probe.call_count, 3)


class CheckpointTests(unittest.TestCase):
    def test_low_quota_retains_the_worker_snapshot_and_switches_routes_on_same_run_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = Controller(directory)
            project_id = engine.create({"title": "Fix orders", "goal": "Support empty orders", "mode": "pr"})["id"]
            engine.project_action(project_id, "approve", 1)
            run_id = engine.state()["projects"][0]["tasks"][0]["run"]["id"]
            self.assertTrue(engine.step())
            original = engine.detail(run_id)["run"]

            class Live:
                config = {}

                def build(self, workspace, task, prompt, interrupted, *, on_session, account):
                    path = workspace / "orders.py"
                    if account.route.id == "codex":
                        path.write_text(path.read_text() + "\n# Work saved before quota pause\n")
                        on_session("https://omnigent.example/c/conv_worker")
                        raise AccountPause("quota", {**account.snapshot, "limit_status": "low"})
                    if "# Work saved" not in path.read_text() or "resume_from" not in prompt:
                        raise RuntimeError("The retained workspace was lost")
                    on_session("https://omnigent.example/c/conv_resumed")
                    path.write_text(path.read_text().replace("return sum(items)", "return sum(items or [])"))
                    return {"session_url": "https://omnigent.example/c/conv_resumed",
                            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}

            engine.live = Live()
            engine.accounts = AccountRoutes(configuration(), probe=lambda _: account_report())
            self.assertTrue(engine.step())
            paused = engine.detail(run_id)
            self.assertEqual(paused["run"]["state"], "needs_you")
            self.assertIsNone(paused["run"]["candidate_sha"])
            self.assertEqual(engine.state()["projects"][0]["status"], "paused")
            checkpoint = next(event["data"] for event in paused["events"] if event["kind"] == "account_pause")
            self.assertEqual(checkpoint["base_sha"], original["base_sha"])
            self.assertEqual(checkpoint["worker_session_url"], "https://omnigent.example/c/conv_worker")
            self.assertIn("# Work saved", git(engine.repo, "show", f"{checkpoint['workspace_sha']}:orders.py"))
            self.assertFalse(engine.step())
            with self.assertRaisesRegex(Conflict, "checkpoint"):
                engine.run_action(run_id, "retry")

            engine = Controller(directory, Live())
            engine.accounts = AccountRoutes(configuration(), probe=lambda socket: account_report(
                98 if socket == PRIMARY else 32,
            ))
            with self.assertRaisesRegex(Conflict, "usage limit"):
                engine.resume_account(run_id)
            self.assertEqual(engine.resume_account(run_id, "codex-backup"),
                             {"id": run_id, "route_id": "codex-backup"})
            self.assertTrue(engine.step())
            finished = engine.detail(run_id)
            candidate = finished["run"]
            self.assertEqual(candidate["state"], "verify")
            self.assertEqual(candidate["attempt"], original["attempt"])
            self.assertEqual(candidate["base_sha"], original["base_sha"])
            self.assertEqual(engine.account_catalog(run_id)["selected_route"], "codex-backup")
            body = git(Path(directory) / "repository", "show", f"{candidate['candidate_sha']}:orders.py")
            self.assertIn("return sum(items or [])", body)
            self.assertIn("# Work saved", body)
            usage = next(event["data"] for event in finished["events"] if event["kind"] == "model_usage")
            self.assertEqual(usage["route_id"], "codex-backup")
            self.assertEqual(usage["usage"]["total_tokens"], 15)


class NativeCodexTurnTests(unittest.TestCase):
    def test_native_turn_matches_committed_assistant_message_and_usage(self):
        route = AccountRoutes(configuration(), probe=lambda _: account_report()).bind()
        dispatched = []

        class Sessions:
            async def stream(self, session_id):
                yield SimpleNamespace(type="session.status", status="idle", response_id=None)
                yield SimpleNamespace(type="session.status", status="running", response_id="codex_turn_active")
                yield SimpleNamespace(type="session.status", status="idle", response_id="codex_turn_other")
                yield SimpleNamespace(type="session.usage", usage_by_model={"model": {
                    "input_tokens": 7, "output_tokens": 2, "total_tokens": 9,
                }})
                yield SimpleNamespace(type="session.status", status="idle", response_id="codex_turn_active")

            async def post_event(self, session_id, event):
                dispatched.append((session_id, event))

            async def list_items(self, session_id, *, order, limit):
                return SimpleNamespace(data=[
                    {"role": "assistant", "type": "message", "response_id": "codex_turn_other",
                     "content": [{"type": "output_text", "text": '{"verdict":"wrong turn"}'}]},
                    {"role": "assistant", "type": "message", "response_id": "codex_turn_active",
                     "content": [{"type": "output_text", "text": '{"verdict":"accept"}'}]},
                ])

        result = asyncio.run(OmnigentRunner.complete_turn(
            SimpleNamespace(sessions=Sessions()), "conv_codex", "Review the change", route,
        ))
        self.assertEqual(result["reply"], {"verdict": "accept"})
        self.assertEqual(result["usage"], {"input_tokens": 7, "output_tokens": 2, "total_tokens": 9})
        self.assertEqual(dispatched[0][1]["data"]["content"][0]["text"], "Review the change")


if __name__ == "__main__":
    unittest.main()
