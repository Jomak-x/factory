"""Check production preflight without starting a worker or contacting a provider."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from deploy.manage import main, preflight

VERIFIER = "sha256:" + "1" * 64
BROKER = "sha256:" + "2" * 64
BACKUP = "sha256:" + "3" * 64
GOOSE = "sha256:" + "4" * 64
DOCKER = ["docker", "--host", "unix:///tmp/factory-fixture-docker.sock"]


class DeploymentPreflightTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir(mode=0o700)
        self.path = self.root / "live.json"
        self.key = self.root / "app.pem"
        self.key.write_text("synthetic key for static checks only\n")
        self.key.chmod(0o600)
        self.live = {
            "repository": "fixture/repository", "github_app_id": "1", "github_installation_id": "2",
            "github_private_key_file": str(self.key), "verifier_image": VERIFIER,
            "checks": [{"name": "fixture", "command": ["true"]}], "docker_host": DOCKER[-1],
            "docker_user": "1000:1000",
        }
        self.output = StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.execute = self.enterContext(patch("deploy.manage.execute", return_value=(0, "true\n")))
        self.jwt = self.enterContext(patch("factory.live.GitHubApp.jwt", return_value="fixture-jwt"))
        self.request = self.enterContext(patch("factory.live.GitHubApp.request"))
        self.token = self.enterContext(patch("factory.live.GitHubApp.token"))
        self.probe = self.enterContext(patch("factory.codex_broker_probe.BrokerAccountProbe.__call__"))

    def write(self, config):
        self.path.write_text(json.dumps(config))
        return self.path

    def split(self):
        spool = self.root / "spool"
        spool.mkdir(mode=0o700)
        self.control = Mock()
        self.control.check_credential_directory.side_effect = lambda path: path
        self.enterContext(patch("factory.omnigent_runner.OmnigentRunner", return_value=SimpleNamespace(
            subscription_split=True, control=self.control,
        )))
        routes = []
        for route, image, network, proxy in (
            ("codex", BROKER, "codex-primary", "http://10.213.77.2:3128"),
            ("second", BACKUP, "codex-secondary", "http://10.213.78.2:3128"),
        ):
            directory = self.root / route
            directory.mkdir(mode=0o700)
            routes.append({
                "id": route, "label": "Private subscription label", "kind": "subscription", "agent_id": "factory-acp",
                "workspace_id": f"synthetic-workspace-{route}", "user_id": f"synthetic-user-{route}",
                "codex_broker": {"credential_directory": str(directory), "image": image, "network": network,
                                 "egress_proxy": proxy, "overage_disabled": True},
            })
        return {
            "live": {**self.live, "omnigent": {"split_codex": "subscription", "spool": str(spool),
                                                   "url": "http://127.0.0.1:3010", "ui_url": "https://fixture.invalid",
                                                   "agent_id": "factory-acp"}},
            "accounts": {"default": "codex", "routes": routes},
        }

    def test_split_static_preflight_needs_no_goose_github_or_account_calls(self):
        config = self.split()
        preflight(self.write(config), self.data)
        self.assertEqual(self.execute.call_args_list, [
            call([*DOCKER, "image", "inspect", image], timeout=15) for image in (VERIFIER, BROKER, BACKUP)
        ])
        self.assertEqual(self.control.check_credential_directory.call_args_list, [
            call(Path(route["codex_broker"]["credential_directory"])) for route in config["accounts"]["routes"]
        ])
        self.assertEqual(self.control.check_account_network.call_args_list, [
            call("codex-primary", "http://10.213.77.2:3128"), call("codex-secondary", "http://10.213.78.2:3128"),
        ])
        self.assertIn("Split Codex configuration", self.output.getvalue())
        self.control.call.assert_not_called()
        self.token.assert_not_called()
        self.request.assert_not_called()
        self.probe.assert_not_called()

    def test_owner_publisher_preflight_checks_auth_and_base_without_writes(self):
        config = self.split()
        for key in ("github_app_id", "github_installation_id", "github_private_key_file"):
            del config["live"][key]
        login = self.root / "github-user"
        login.mkdir(mode=0o700)
        executable = self.root / "gh"
        executable.touch(mode=0o700)
        config["live"]["github_user"] = {"login": "fixture-user", "id": 8, "repository_id": 9,
                                        "gh_binary": str(executable.resolve()), "config_dir": str(login.resolve())}
        with (patch("factory.live.GitHubUser.token", return_value="user-token") as token,
              patch("factory.live.GitHubUser.request", return_value={"object": {"sha": "d" * 40}}) as request,
              patch("factory.omnigent_runner.OmnigentRunner", return_value=SimpleNamespace(
                  subscription_split=True, control=self.control, spool=(self.root / "spool").resolve()))):
            preflight(self.write(config), self.data, check_github=True)
        token.assert_called_once_with("publish")
        request.assert_called_once_with("GET", "/repos/fixture/repository/git/ref/heads/main", "user-token")
        self.jwt.assert_not_called()
        self.token.assert_not_called()
        self.assertIn("GitHub CLI login as fixture-user", self.output.getvalue())

    def test_split_preflight_rejects_unavailable_broker_image(self):
        self.execute.side_effect = [(0, ""), (0, ""), (1, "private daemon detail")]
        with self.assertRaisesRegex(RuntimeError, f"Preload this pinned image.*{BACKUP}"):
            preflight(self.write(self.split()), self.data)
        self.probe.assert_not_called()

    def test_preflight_validates_profile_checks_before_resource_probes(self):
        config = self.split()
        profile = {"checks": ["missing local check"]}
        config["profiles"] = {"release": profile}
        with self.assertRaisesRegex(ValueError, "Profile check must name one operator-owned live check"):
            preflight(self.write(config), self.data)
        self.execute.assert_not_called()

        profile["checks"] = ["fixture"]
        preflight(self.write(config), self.data)
        self.assertIn("Split Codex configuration", self.output.getvalue())

    def test_split_preflight_rejects_credentials_in_factory_data(self):
        config = self.split()
        config["accounts"]["routes"][0]["codex_broker"]["credential_directory"] = str(self.data / "credentials")
        with self.assertRaisesRegex(ValueError, "outside Factory controller data"):
            preflight(self.write(config), self.data)
        self.control.check_account_network.assert_not_called()
        self.probe.assert_not_called()

    def test_split_preflight_checks_declared_account_and_github_key(self):
        config = self.split()
        config["accounts"]["routes"][0].pop("workspace_id")
        with self.assertRaisesRegex(ValueError, "Pin both"):
            preflight(self.write(config), self.data)
        self.control.check_credential_directory.assert_not_called()
        self.key.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "GitHub App key must be a private file"):
            preflight(self.path, self.data)
        self.token.assert_not_called()

    def test_split_preflight_requires_the_rootless_daemon_when_running_uid_zero(self):
        config = self.split()
        config["live"]["docker_user"] = "0:0"
        self.control.call.return_value = SimpleNamespace(returncode=0, stdout='["name=seccomp"]')
        with self.assertRaisesRegex(RuntimeError, "dedicated rootless Docker daemon"):
            preflight(self.write(config), self.data)
        self.control.call.assert_called_once_with("info", "--format", "{{json .SecurityOptions}}")
        self.probe.assert_not_called()

    def test_opt_in_account_check_uses_only_the_selected_route_and_prints_no_identity(self):
        self.probe.return_value = {
            "status": "connected", "limit_status": "reported", "observed_at": int(time.time()),
            "ordinary_usage_allowed": True, "limits": [{"name": "primary", "used_percent": 31}],
        }
        self.write(self.split())
        argv = ["manage", "preflight", "--config", str(self.path), "--data", str(self.data), "--check-account"]
        for arguments, route_id in ((argv, "codex"), ([*argv, "second"], "second")):
            with patch("sys.argv", arguments):
                main()
            self.assertEqual(self.probe.call_args.args[0].id, route_id)
            self.assertEqual(self.probe.call_args.args[1], 98)
        self.assertEqual(self.probe.call_count, 2)
        output = self.output.getvalue()
        self.assertIn("reported included usage passed", output)
        self.assertNotIn("synthetic-workspace", output)
        self.assertNotIn("synthetic-user", output)
        self.assertNotIn("Private subscription label", output)
        self.token.assert_not_called()
        self.probe.return_value = {"status": "signed_out"}
        with self.assertRaisesRegex(RuntimeError, "Connect the approved ChatGPT account"):
            preflight(self.path, self.data, check_account="second")

    def goose_config(self):
        return {"live": {**self.live, "goose_image": GOOSE, "goose_model": "fixture-model",
                         "goose_network": "goose-model", "goose_gateway": "http://mock:9080",
                         "base_branch": "release/main"}}

    @staticmethod
    def github_installation():
        return {"id": 2, "app_id": 1, "account": {"login": "fixture"}, "repository_selection": "selected",
                "suspended_at": None, "permissions": {"metadata": "read", "contents": "write",
                                                        "pull_requests": "write", "checks": "read"}}

    def run_installation_lookup(self, live):
        self.write({"live": live})
        argv = ["manage", "github-installation", "--config", str(self.path)]
        with patch("sys.argv", argv):
            main()

    def test_installation_lookup_prints_only_verified_id_without_docker_or_config_changes(self):
        live = {field: self.live[field] for field in ("repository", "github_app_id", "github_private_key_file")}
        for configured in ({}, {"github_installation_id": 0}, {"github_installation_id": "0"},
                           {"github_installation_id": 2}, {"github_installation_id": "2"},
                           {"github_issue_label": "factory-ready"}):
            with self.subTest(configured=configured):
                installation = self.github_installation()
                if "github_issue_label" in configured:
                    installation["permissions"]["issues"] = "read"
                self.request.reset_mock()
                self.request.side_effect = [installation, {"token": "inventory-token"},
                    {"total_count": 1, "repositories": [{"full_name": "Fixture/Repository"}]}]
                self.output.seek(0)
                self.output.truncate()
                fields = {**live, **configured}
                self.run_installation_lookup(fields)
                self.assertEqual(self.output.getvalue(), "2\n")
                self.assertEqual(self.path.read_text(), json.dumps({"live": fields}))
                self.assertEqual(self.request.call_args_list, [
                    call("GET", "/repos/fixture/repository/installation", "fixture-jwt"),
                    call("POST", "/app/installations/2/access_tokens", "fixture-jwt",
                         {"permissions": {"contents": "read"}}),
                    call("GET", "/installation/repositories?per_page=2", "inventory-token"),
                ])
        self.execute.assert_not_called()
        self.token.assert_not_called()

    def test_installation_lookup_rejects_malformed_ids_and_configured_mismatch(self):
        installation = self.github_installation()
        for fields, reply, expected in (
            ({"github_installation_id": 7}, installation, "must match"),
            ({"github_installation_id": 0}, {**installation, "id": "2"}, "must match"),
            ({"github_installation_id": "0"}, {**installation, "id": True}, "must match"),
            ({"github_installation_id": 0}, {**installation, "app_id": "1"}, "must match"),
            ({"github_installation_id": None}, None, "positive integer"),
            ({"github_installation_id": False}, None, "positive integer"),
            ({"github_installation_id": 0.0}, None, "positive integer"),
            ({"github_installation_id": -5}, None, "positive integer"),
            ({"github_installation_id": "０"}, None, "positive integer"),
            ({"github_app_id": 0}, None, "positive integer"),
            ({"repository": "fixture/repository?anything"}, None, "allowlisted GitHub"),
            ({"github_private_key_file": None}, None, "private key file"),
        ):
            with self.subTest(fields=fields, reply=reply):
                self.request.reset_mock()
                self.request.side_effect = [reply] if reply is not None else AssertionError("Invalid config reached GitHub")
                errors = StringIO()
                with redirect_stderr(errors), self.assertRaises(SystemExit) as failure:
                    self.run_installation_lookup({**self.live, **fields})
                self.assertEqual(failure.exception.code, 1)
                self.assertIn(expected, errors.getvalue())
                if reply is not None:
                    self.request.assert_called_once_with("GET", "/repos/fixture/repository/installation", "fixture-jwt")
                else:
                    self.request.assert_not_called()
        self.assertEqual(self.output.getvalue(), "")
        self.execute.assert_not_called()

    def test_installation_lookup_withholds_id_when_inventory_is_incomplete(self):
        self.request.side_effect = [self.github_installation(), {"token": "inventory-token"},
            {"total_count": 2, "repositories": [{"full_name": "fixture/repository"}]}]
        errors = StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit) as failure:
            self.run_installation_lookup({**self.live, "github_installation_id": 0})
        self.assertEqual(failure.exception.code, 1)
        self.assertIn("exactly the configured repository", errors.getvalue())
        self.assertNotIn("inventory-token", errors.getvalue())
        self.assertEqual(self.output.getvalue(), "")
        self.execute.assert_not_called()

    def test_ordinary_preflight_requires_an_explicit_positive_installation_id(self):
        for fields in ({}, {"github_installation_id": 0}, {"github_installation_id": "0"}):
            with self.subTest(fields=fields):
                config = self.goose_config()
                del config["live"]["github_installation_id"]
                config["live"].update(fields)
                with self.assertRaisesRegex(ValueError, "installation ID must be a positive integer"):
                    preflight(self.write(config), self.data)
        self.execute.assert_not_called()
        self.request.assert_not_called()

    def test_legacy_goose_and_opt_in_read_only_github_use_existing_checks(self):
        self.token.return_value = "synthetic-token"
        self.request.side_effect = [self.github_installation(), {"token": "inventory-token"}, {
            "total_count": 1, "repositories": [{"full_name": "Fixture/Repository"}],
        }, {"object": {"sha": "a" * 40}}]
        preflight(self.write(self.goose_config()), self.data, check_github=True)
        self.assertEqual(self.execute.call_args_list, [
            call([*DOCKER, "image", "inspect", GOOSE], timeout=15),
            call([*DOCKER, "image", "inspect", VERIFIER], timeout=15),
            call([*DOCKER, "network", "inspect", "--format", "{{.Internal}}", "goose-model"], timeout=15),
        ])
        self.token.assert_called_once_with("checkout")
        self.assertEqual(self.request.call_args_list, [
            call("GET", "/repos/fixture/repository/installation", "fixture-jwt"),
            call("POST", "/app/installations/2/access_tokens", "fixture-jwt", {"permissions": {"contents": "read"}}),
            call("GET", "/installation/repositories?per_page=2", "inventory-token"),
            call("GET", "/repos/fixture/repository/git/ref/heads/release/main", "synthetic-token"),
        ])
        self.assertNotIn("inventory-token", self.output.getvalue())
        self.probe.assert_not_called()

    def test_github_preflight_rejects_invalid_installation_or_repository_inventory(self):
        installation = self.github_installation()
        target = {"full_name": "fixture/repository"}
        config = self.write(self.goose_config())
        for changes in ({"id": 7}, {"app_id": 7}, {"account": {"login": "other"}},
                        {"repository_selection": "all"}, {"suspended_at": "2026-12-03T00:00:00Z"},
                        {"permissions": {**installation["permissions"], "workflows": "write"}}):
            with self.subTest(changes=changes):
                self.request.reset_mock()
                self.request.side_effect = [{**installation, **changes}]
                with self.assertRaisesRegex(RuntimeError, "GitHub App installation"):
                    preflight(config, self.data, check_github=True)
                self.request.assert_called_once_with("GET", "/repos/fixture/repository/installation", "fixture-jwt")
        for inventory in ({"total_count": 2, "repositories": [target]},
                          {"total_count": 1, "repositories": [{"full_name": "another/repository"}]},
                          {"total_count": True, "repositories": [target]}):
            with self.subTest(inventory=inventory):
                self.request.side_effect = [installation, {"token": "inventory-token"}, inventory]
                with self.assertRaisesRegex(RuntimeError, "exactly the configured repository"):
                    preflight(config, self.data, check_github=True)
        self.token.assert_not_called()


if __name__ == "__main__":
    unittest.main()
