"""Verify isolated fixture and subscription routing in the split Codex provider."""

import hashlib
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import time
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pydantic import ValidationError

HOST = "a" * 32
PROMPT_DIGEST = "b" * 64
CATALOG = b'{"models": []}\n'
SUBSCRIPTION = {"workspace_id": "fixture-workspace", "user_id": "fixture-user", "pause_at_used_percent": 90}
ACCOUNT_NETWORK = {
    "Driver": "bridge", "Internal": True, "EnableIPv6": False,
    "Options": {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"},
    "IPAM": {"Config": [{"Subnet": "10.213.77.0/24", "Gateway": "10.213.77.1"}]},
}


class FactoryCodexProviderTests(unittest.TestCase):
    def setUp(self):
        try:
            from omnigent.community.sandbox.factorycodex import FactoryCodexLauncher, FactoryCodexProviderConfig
            from omnigent.onboarding.acp_auth import acp_agents
        except ImportError:
            self.skipTest("Matching Omnigent provider API is unavailable")
        self.acp_agents = acp_agents
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        spool = root / "spool"
        spool.mkdir(mode=0o700)
        self.credentials = root / "credentials"
        self.credentials.mkdir(mode=0o700)
        catalog = root / "catalog.json"
        catalog.write_bytes(CATALOG)
        self.catalog = catalog
        self.config = FactoryCodexProviderConfig(
            spool=spool, worker_image="sha256:" + "0" * 64,
            worker_network="factory-fixture", account_network="factory-account", worker_user="1000:1000",
            owner="test-owner", worker_server_url="http://omnigent:6767",
            accounts={"test-route": {
                "fixture_model_url": "http://mock:18747/v1", "model_catalog": catalog,
                "model_catalog_sha256": hashlib.sha256(CATALOG).hexdigest(),
            }},
        )
        self.launcher = FactoryCodexLauncher(config=self.config)
        self.launcher.bind_owner("test-owner")

    def live_settings(self, **overrides):
        return {"credential_directory": self.credentials, **SUBSCRIPTION, "overage_disabled": True,
                "egress_proxy": "http://10.213.77.2:3128", **overrides}

    def configure_live(self, **overrides):
        self.config = self.config.model_validate({**self.config.model_dump(), "accounts": {},
                                                 "subscriptions": {"live-codex": self.live_settings(**overrides)}})
        self.launcher = type(self.launcher)(config=self.config)
        self.launcher.bind_owner(self.config.owner)

    def create_job(self, route="test-route", subscription=None, host_id=HOST):
        job = self.launcher.control.create(
            host_id, time.time() + 60, read_only=True, split_route=route, prompt_sha256=PROMPT_DIGEST,
            split_subscription=subscription,
        )
        (job / "snapshot").mkdir()
        return job

    def start(self, host_id=HOST):
        return self.launcher.start_host(
            "unused-reservation", token="fresh-fixture-host-token", host_id=host_id,
            host_name="managed-aaaaaaaa", server_url="https://ignored.example",
            host_config={"host": {"slice_key_enabled": True}},
        )

    def test_split_mounts_and_pinned_account_configuration(self):
        job = self.create_job()
        calls = []
        with socket.socket(socket.AF_UNIX) as executor_socket, socket.socket(socket.AF_UNIX) as acp_socket:
            def docker(*args, extra_env=None, timeout=15):
                calls.append((args, extra_env))
                if len(calls) == 1:
                    executor_socket.bind(str(job / "exec" / "executor.sock"))
                elif len(calls) == 2:
                    acp_socket.bind(str(job / "acp" / "acp.sock"))
                return SimpleNamespace(returncode=0)

            with patch.object(self.launcher.control, "call", side_effect=docker):
                self.assertEqual(self.start(), "/workspace")

        self.assertEqual(len(calls), 3)
        (executor, executor_env), (account, account_env), (chat_host, chat_env) = calls
        for args in (executor, account, chat_host):
            self.assertEqual(args[args.index("--cpus") + 1], "1")
            self.assertEqual(args[args.index("--memory") + 1], "1536m")
            self.assertEqual(args[args.index("--pids-limit") + 1], "128")
        self.assertEqual(executor[executor.index("--network") + 1], "none")
        self.assertEqual(account[account.index("--network") + 1], "factory-account")
        self.assertEqual(chat_host[chat_host.index("--network") + 1], "factory-fixture")
        self.assertIn(f"type=bind,src={job / 'snapshot'},dst=/workspace,readonly", executor)
        self.assertIn(f"type=bind,src={job / 'exec'},dst=/run/factory-exec", executor)
        self.assertIn(f"type=bind,src={job / 'account'},dst=/run/factory-account", account)
        self.assertIn(f"type=bind,src={job / 'exec'},dst=/run/factory-exec,readonly", account)
        self.assertIn(f"type=bind,src={job / 'acp'},dst=/run/factory-acp", account)
        self.assertIn(f"type=bind,src={job / 'acp'},dst=/run/factory-acp,readonly", chat_host)
        self.assertIn(f"type=bind,src={job / 'omni'},dst=/run/factory-omni,readonly", chat_host)
        self.assertFalse(any("/run/factory-account" in arg for arg in executor))
        self.assertFalse(any(str(job / "snapshot") in arg for arg in account))
        self.assertFalse(any("/run/factory-account" in arg or "/run/factory-exec" in arg for arg in chat_host))
        self.assertIn("/workspace:rw,nosuid,nodev,size=8m,mode=1777", account)
        self.assertIsNone(executor_env)
        self.assertIsNone(account_env)
        self.assertNotIn("fresh-fixture-host-token", chat_host)
        self.assertEqual(chat_env, {"OMNIGENT_HOST_TOKEN": "fresh-fixture-host-token"})
        self.assertIn("OMNIGENT_HOST_SLICE_KEY_ENABLED=1", chat_host)

        account_dir = job / "account"
        self.assertEqual(json.loads((account_dir / "factory-job.json").read_text()), {
            "job_id": HOST, "prompt_sha256": PROMPT_DIGEST, "timeout_seconds": 180,
        })
        [agent] = self.acp_agents(json.loads((job / "omni" / "config.yaml").read_text()))
        self.assertEqual(agent.slug, "factory-codex-split")
        self.assertFalse(agent.omnigent_mcp)
        self.assertFalse(agent.inject_system_prompt)
        self.assertIn(f"connect --directory /run/factory-acp --job-id {HOST}", agent.command)
        home = account_dir / "codex"
        env = tomllib.loads((home / "environments.toml").read_text())
        self.assertIs(env["include_local"], False)
        self.assertEqual(env["default"], f"factory-{HOST}")
        self.assertEqual(env["environments"][0]["id"], env["default"])
        self.assertEqual(env["environments"][0]["args"][-2:], ["--job-id", HOST])
        settings = tomllib.loads((home / "config.toml").read_text())
        self.assertNotIn("tool_output_token_limit", settings)
        self.assertFalse(settings["model_providers"]["local-fixture"]["requires_openai_auth"])
        self.assertEqual((account_dir / "models.json").read_bytes(), CATALOG)
        self.assertEqual(self.launcher.control.state(job)["state"], "running")

    def test_tool_output_limit_reaches_native_codex_config(self):
        for value in (False, 0, -1, "1024", 1.5, 2**63):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                self.config.model_validate({**self.config.model_dump(), "tool_output_token_limit": value})
        config = self.config.model_validate({**self.config.model_dump(), "tool_output_token_limit": 1024})
        self.launcher = type(self.launcher)(config=config)
        self.launcher.bind_owner(config.owner)
        job = self.create_job()
        self.launcher._prepare_job(job, self.launcher.control.state(job))
        settings = tomllib.loads((job / "account/codex/config.toml").read_text())
        self.assertEqual(settings["tool_output_token_limit"], 1024)

    def test_resource_overrides_are_independent_for_each_role(self):
        config = self.config.model_validate({
            **self.config.model_dump(), "worker_cpus": 2, "worker_memory_mb": 2048,
            "resources": {
                "executor": {"cpus": 3, "memory_mb": 4096, "pids_limit": 192},
                "broker": {"cpus": 0.5, "memory_mb": 768, "pids_limit": 96},
                "chat": {"pids_limit": 64},
            },
        })
        self.launcher = type(self.launcher)(config=config)
        self.launcher.bind_owner(config.owner)
        with patch.object(self.launcher.control, "launch_split") as launch:
            self.start()

        for role, expected in (
            ("exec_args", ("3.0", "4096m", "192")),
            ("broker_args", ("0.5", "768m", "96")),
            ("host_args", ("2", "2048m", "64")),
        ):
            with self.subTest(role=role):
                args = launch.call_args.kwargs[role]
                self.assertEqual(tuple(args[args.index(flag) + 1] for flag in
                                       ("--cpus", "--memory", "--pids-limit")), expected)

    def test_rejects_invalid_resource_overrides(self):
        for resources in (
            {"unknown": {}}, {"chat": {"memory_mib": 768}},
            *({"broker": {"cpus": value}} for value in (False, "0.5", 0, 9, float("inf"), float("nan"))),
            *({"executor": {"memory_mb": value}} for value in (True, 0, 16385, 4096.5)),
            *({"chat": {"pids_limit": value}} for value in (True, -1, 0, 4097, 128.5)),
        ):
            with self.subTest(resources=resources), self.assertRaises(ValidationError):
                self.config.model_validate({**self.config.model_dump(), "resources": resources})

    def test_unapproved_route_fails_before_launch(self):
        job = self.create_job("other-route")
        with patch.object(self.launcher.control, "call") as docker:
            with self.assertRaisesRegex(PermissionError, "No approved Codex fixture account"):
                self.start()
        docker.assert_not_called()
        self.assertFalse((job / "account").exists())

    def test_fixture_rejects_external_url_and_catalog_changes(self):
        account = self.config.accounts["test-route"]
        with self.assertRaises(ValidationError):
            account.model_validate({**account.model_dump(), "fixture_model_url": "https://example.com/v1"})
        job = self.create_job()
        self.catalog.write_bytes(b"changed fixture catalog\n")
        with patch.object(self.launcher.control, "call") as docker:
            with self.assertRaisesRegex(ValueError, "does not match its approved digest"):
                self.start()
        docker.assert_not_called()
        self.assertFalse((job / "account").exists())

    def test_subscription_credentials_and_proxy_are_broker_only(self):
        self.configure_live()
        job = self.create_job("live-codex", SUBSCRIPTION)
        calls = []
        with socket.socket(socket.AF_UNIX) as executor_socket, socket.socket(socket.AF_UNIX) as acp_socket:
            def docker(*args, extra_env=None, timeout=15):
                if args[0] == "network":
                    self.assertEqual(args[-1], self.config.account_network)
                    return SimpleNamespace(returncode=0, stdout=json.dumps(ACCOUNT_NETWORK))
                calls.append((args, extra_env))
                if len(calls) == 1:
                    executor_socket.bind(str(job / "exec" / "executor.sock"))
                elif len(calls) == 2:
                    acp_socket.bind(str(job / "acp" / "acp.sock"))
                return SimpleNamespace(returncode=0)

            with patch.object(self.launcher.control, "call", side_effect=docker):
                self.assertEqual(self.start(), "/workspace")

        (executor, _), (broker, broker_env), (chat, _) = calls
        self.assertIn(f"type=bind,src={self.credentials},dst=/run/factory-credentials", broker)
        self.assertEqual(broker[broker.index("--dns") + 1], "127.0.0.1")
        self.assertIn(f"type=bind,src={job / 'account-resolv.conf'},dst=/etc/resolv.conf,readonly", broker)
        self.assertEqual((job / "account-resolv.conf").read_text().splitlines()[0], "nameserver 127.0.0.1")
        self.assertIsNone(broker_env)
        for arguments in (executor, chat):
            self.assertFalse(any("/run/factory-credentials" in arg for arg in arguments))
            self.assertFalse(any("/etc/resolv.conf" in arg for arg in arguments))
            self.assertNotIn("--dns", arguments)

        state = self.launcher.control.state(job)
        self.assertEqual(state["subscription"], SUBSCRIPTION)
        self.assertEqual(state["state"], "running")
        binding = json.loads((job / "account/factory-job.json").read_text())
        self.assertEqual(binding, {"job_id": HOST, "prompt_sha256": PROMPT_DIGEST, "timeout_seconds": 180,
                                   "subscription": SUBSCRIPTION, "egress_proxy": "http://10.213.77.2:3128"})
        settings = tomllib.loads((job / "account/codex/config.toml").read_text())
        self.assertEqual(settings["model_provider"], "openai")
        self.assertEqual(settings["forced_login_method"], "chatgpt")
        self.assertEqual(settings["forced_chatgpt_workspace_id"], SUBSCRIPTION["workspace_id"])
        self.assertEqual(settings["chatgpt_base_url"], "https://chatgpt.com/backend-api/")
        self.assertEqual(settings["cli_auth_credentials_store"], "file")
        self.assertEqual(settings["web_search"], "disabled")
        self.assertIs(settings["features"]["respect_system_proxy"], True)
        self.assertIs(settings["skills"]["bundled"]["enabled"], False)
        environments = tomllib.loads((job / "account/codex/environments.toml").read_text())
        self.assertIs(environments["include_local"], False)
        self.assertEqual(list(self.credentials.iterdir()), [])
        self.assertFalse((job / "account/codex/auth.json").exists())
        self.assertFalse((job / "account/models.json").exists())

    def test_fixture_does_not_accept_the_live_binding(self):
        self.create_job(subscription=SUBSCRIPTION)
        with patch.object(self.launcher.control, "call") as docker:
            with self.assertRaisesRegex(PermissionError, "No approved Codex subscription"):
                self.start()
        docker.assert_not_called()

    def test_read_only_helper_disables_native_delegation_in_broker_binding(self):
        for options in ({}, {"read_only": True}, {"split_route": "test-route", "prompt_sha256": PROMPT_DIGEST}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "read-only split Codex"):
                self.launcher.control.create(HOST, expires=time.time() + 60, no_delegation=True, **options)
        job = self.launcher.control.create(HOST, expires=time.time() + 60, read_only=True, split_route="test-route",
                                           prompt_sha256=PROMPT_DIGEST, no_delegation=True)
        self.launcher._prepare_job(job, self.launcher.control.state(job))
        binding = json.loads((job / "account/factory-job.json").read_text())
        self.assertIs(binding["no_delegation"], True)

    def test_public_search_is_bound_to_a_read_only_subscription_job(self):
        self.configure_live()
        for options in ({"split_subscription": SUBSCRIPTION}, {"read_only": True}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "read-only subscription"):
                self.launcher.control.create(HOST, expires=time.time() + 90, split_route="live-codex",
                                             prompt_sha256=PROMPT_DIGEST, public_research=True, **options)
        job = self.launcher.control.create(HOST, expires=time.time() + 90, split_route="live-codex",
                                           prompt_sha256=PROMPT_DIGEST, read_only=True, public_research=True,
                                           split_subscription=SUBSCRIPTION)
        with patch.object(self.launcher.control, "check_account_network"):
            self.launcher._prepare_job(job, self.launcher.control.state(job))
        config = tomllib.loads((job / "account/codex/config.toml").read_text())
        self.assertEqual(config["web_search"], "live")
        binding = json.loads((job / "account/factory-job.json").read_text())
        self.assertEqual(binding, {"job_id": HOST, "prompt_sha256": PROMPT_DIGEST, "timeout_seconds": 180,
                                   "subscription": SUBSCRIPTION, "egress_proxy": "http://10.213.77.2:3128"})
        deadline = job / "account/job-deadline.json"
        self.assertEqual(deadline.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(deadline.read_text()), {
            "job_id": HOST, "expires": self.launcher.control.state(job)["expires"],
        })

    def test_subscription_model_allowlist_reaches_per_job_config_and_account_binding(self):
        self.configure_live(allowed_models=["fixture-repair"])
        state = {**SUBSCRIPTION, "model": "fixture-repair"}
        job = self.create_job("live-codex", state)
        with patch.object(self.launcher.control, "check_account_network"):
            self.launcher._prepare_job(job, self.launcher.control.state(job))
        config = tomllib.loads((job / "account/codex/config.toml").read_text())
        self.assertEqual((config["model"], config["model_provider"]), ("fixture-repair", "openai"))
        self.assertEqual(json.loads((job / "account/factory-job.json").read_text())["subscription"], state)
        other = self.create_job("live-codex", {**state, "model": "unapproved"}, host_id="c" * 32)
        with self.assertRaisesRegex(PermissionError, "model"):
            self.launcher._prepare_job(other, self.launcher.control.state(other))
        self.assertFalse((other / "account").exists())

    def test_job_may_decline_prepaid_credits_but_cannot_enable_them_for_an_included_only_route(self):
        self.configure_live(allow_prepaid_credits=True)
        job = self.create_job("live-codex", SUBSCRIPTION)
        with patch.object(self.launcher.control, "check_account_network"):
            self.launcher._prepare_job(job, self.launcher.control.state(job))
        self.assertEqual(json.loads((job / "account/factory-job.json").read_text())["subscription"], SUBSCRIPTION)

        self.configure_live()
        explicit = {**SUBSCRIPTION, "allow_prepaid_credits": True}
        other = self.create_job("live-codex", explicit, host_id="c" * 32)
        with self.assertRaisesRegex(PermissionError, "No approved Codex subscription"):
            self.launcher._prepare_job(other, self.launcher.control.state(other))

    def test_subscription_route_requires_exact_live_binding(self):
        self.configure_live()
        bindings = [None, *({**SUBSCRIPTION, field: changed} for field, changed in (
            ("workspace_id", "different-workspace"), ("user_id", "different-user"), ("pause_at_used_percent", 91),
        ))]
        for index, binding in enumerate(bindings):
            with self.subTest(binding=binding):
                host_id = f"{index:032x}"
                job = self.create_job("live-codex", binding, host_id)
                with patch.object(self.launcher.control, "call") as docker:
                    with self.assertRaisesRegex(PermissionError, "No approved Codex"):
                        self.start(host_id)
                docker.assert_not_called()
                self.assertFalse((job / "account").exists())

    def test_rejects_invalid_subscription_state_and_attestation(self):
        for bad_marker in ([], {}, {**SUBSCRIPTION, "pause_at_used_percent": True},
                           {**SUBSCRIPTION, "user_id": "contains spaces"}, {**SUBSCRIPTION, "extra": "name"}):
            with self.subTest(binding=bad_marker), self.assertRaises(ValueError):
                self.create_job(subscription=bad_marker)
        self.assertFalse(self.launcher.control.job(HOST).exists())
        invalid_settings = [{"overage_disabled": value} for value in (False, 1, "true")]
        invalid_settings += [{"egress_proxy": value} for value in (
            "http://proxy:3128", "https://10.213.77.2:3128", "http://10.213.77.2:65536", "http://127.0.0.1:3128",
            "http://10.213.77.2:3128/", "http://name@10.213.77.2:3128", "http://[::1]:3128",
        )]
        for overrides in invalid_settings:
            with self.subTest(overrides=overrides), self.assertRaises(ValidationError):
                self.configure_live(**overrides)

    def test_rejects_overlap_in_approved_routes_or_directories(self):
        config = self.config.model_dump()
        for subscriptions in (
            {"test-route": self.live_settings()},
            {"live-a": self.live_settings(), "live-b": self.live_settings()},
            {"live-a": self.live_settings(),
             "live-b": self.live_settings(credential_directory=self.credentials / "nested")},
        ):
            with self.subTest(subscriptions=subscriptions), self.assertRaises(ValidationError):
                self.config.model_validate({**config, "subscriptions": subscriptions})

    def test_rejects_unconfined_subscription_bridge_or_proxy_address(self):
        control = self.launcher.control
        for changes in ({"Internal": False}, {"Driver": "macvlan"}, {"Options": {}}, {"EnableIPv6": True}):
            with self.subTest(changes=changes), patch.object(control, "call", return_value=SimpleNamespace(
                returncode=0, stdout=json.dumps({**ACCOUNT_NETWORK, **changes}),
            )):
                with self.assertRaisesRegex(RuntimeError, "isolated IPv4 account bridge"):
                    control.check_account_network(self.config.account_network, "http://10.213.77.2:3128")
        with patch.object(control, "call", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(ACCOUNT_NETWORK))):
            for address in ("10.213.78.2", "10.213.77.0", "10.213.77.1", "10.213.77.255"):
                with self.subTest(address=address), self.assertRaises(RuntimeError):
                    control.check_account_network(self.config.account_network, f"http://{address}:3128")

    def test_rejects_public_symlinked_or_spooled_credentials(self):
        control = self.launcher.control
        self.assertEqual(control.check_credential_directory(self.credentials), self.credentials)
        link = self.credentials.parent / "linked-credentials"
        link.symlink_to(self.credentials, target_is_directory=True)
        child = self.credentials / "child"
        child.mkdir(mode=0o700)
        nested = control.spool / "nested"
        nested.mkdir(mode=0o700)
        public = self.credentials.parent / "public-directory"
        public.mkdir()
        public.chmod(0o755)
        for bad in (link, link / child.name, nested, control.spool.parent, public, Path("relative")):
            with self.subTest(directory=bad), self.assertRaises(ValueError):
                control.check_credential_directory(bad)


if __name__ == "__main__":
    unittest.main()
