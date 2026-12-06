import base64
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import errno
from http.client import IncompleteRead
from io import BytesIO
import json
import os
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

from factory.gitops import DraftBaseMoved, Interrupted, PublishedDraftEdited, TransientFailure, git
from factory.live import FactoryLive, GitHubApp, GitHubError, GitHubRateLimited, GitHubUser, copy_tree


class MockGitHub:
    owner = "test-org"
    repo_api = "/repos/test-org/sample"

    def __init__(self, base):
        self.base = base
        self.head = None
        self.entries = []
        self.created = 0
        self.patched = 0
        self.lose_response = False

    @staticmethod
    def token(_purpose):
        return "test-placeholder"

    @staticmethod
    def git_env(_purpose):
        return {}

    @staticmethod
    def pr(raw):
        return GitHubApp.pr(type("Repo", (), {"repository": "test-org/sample"})(), raw)

    def request(self, method, path, _token, data=None):
        if method == "GET" and "/pulls?" in path:
            return self.entries
        if method == "GET" and "/git/ref/heads/" in path:
            value = self.base if path.endswith("/main") or path.endswith("/parent") else self.head
            if value is None:
                raise GitHubError(method, path, 404)
            return {"object": {"sha": value}}
        if method == "GET" and "/pulls/7" in path:
            return self.entries[0]
        if method == "GET" and "check-runs?" in path:
            return {"total_count": 1, "check_runs": [{"status": "completed", "conclusion": "success"}]}
        if method in ("POST", "PATCH"):
            if method == "POST":
                self.created += 1
            else:
                self.patched += 1
            pr = {
                "number": 7, "title": data["title"], "body": data["body"],
                "state": "open", "draft": True,
                "head": {"sha": self.head, "ref": "factory/project/item", "repo": {"full_name": "test-org/sample"}},
                "base": {"ref": data["base"], "repo": {"full_name": "test-org/sample"}},
            }
            self.entries[:] = [pr]
            if self.lose_response:
                raise RuntimeError("Connection dropped after saving")
            return pr
        raise AssertionError((method, path))


class UserPublisherTest(TestCase):
    token = b"gho_fixture_user_token_0123456789"

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        binary = self.root / "gh"
        binary.write_text("fixture binary never executed\n")
        binary.chmod(0o700)
        login = self.root / "private-login"
        login.mkdir(mode=0o700)
        self.config = {"github_user": {"login": "fixture-owner", "id": 8, "repository_id": 9,
                                       "gh_binary": str(binary), "config_dir": str(login)}}
        self.author = {"login": "fixture-owner", "id": 8, "type": "User"}
        self.repository = {"id": 9, "full_name": "test-org/sample", "permissions": {"push": True}}
        self.client = GitHubUser("test-org/sample", self.config)

    def test_login_environment_and_repository_scoped_git_auth(self):
        process = CompletedProcess([], 0, stdout=self.token + b"\n", stderr=b"")
        with (patch("factory.live.subprocess.run", return_value=process) as run,
              patch.object(self.client, "request", side_effect=[self.author, self.repository]) as request,
              patch.dict(os.environ, {"GH_TOKEN": "inherited-token", "GH_DEBUG": "api", "GIT_TRACE": "1"})):
            env = self.client.git_env("publish")
        self.assertEqual(run.call_args.args[0], [str(self.client.gh_binary), "auth", "token", "--hostname",
                                                "github.com", "--user", "fixture-owner"])
        self.assertEqual(run.call_args.kwargs["cwd"], self.client.config_dir)
        cli_env = run.call_args.kwargs["env"]
        self.assertEqual(cli_env["GH_CONFIG_DIR"], str(self.client.config_dir))
        for name in ("GH_TOKEN", "GH_DEBUG", "GIT_TRACE"):
            self.assertNotIn(name, cli_env)
            self.assertNotIn(name, env)
        self.assertEqual([args[:2] for args, _ in request.call_args_list],
                         [("GET", "/user"), ("GET", "/repos/test-org/sample")])
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.https://github.com/test-org/sample.git.extraheader")
        self.assertEqual(base64.b64decode(env["GIT_CONFIG_VALUE_0"].split()[-1]), b"fixture-owner:" + self.token)
        self.assertEqual(env["GIT_CONFIG_VALUE_1"], "false")
        self.assertNotIn("GH_CONFIG_DIR", env)

    def test_publisher_rejects_another_user_repository_or_missing_push_permission(self):
        scenarios = (
            ([{**self.author, "type": "Bot"}], "different user"),
            ([{**self.author, "id": 10}], "different user"),
            ([self.author, {**self.repository, "id": 10}], "different repository"),
            ([self.author, {**self.repository, "permissions": {"push": False}}], "lacks push access"),
        )
        for responses, error in scenarios:
            with (self.subTest(error=error),
                  patch("factory.live.subprocess.run", return_value=CompletedProcess([], 0, stdout=self.token)),
                  patch.object(self.client, "request", side_effect=responses),
                  self.assertRaisesRegex(RuntimeError, error)):
                self.client.token("publish")

    def test_cli_errors_hide_output_and_login_permissions_are_rechecked(self):
        with (patch("factory.live.subprocess.run", return_value=CompletedProcess([], 1, stdout=self.token)) as run,
              patch.object(self.client, "request") as request):
            with self.assertRaisesRegex(RuntimeError, "dedicated GitHub CLI login") as error:
                self.client.token("checkout")
            self.assertNotIn(self.token.decode(), str(error.exception))
            request.assert_not_called()
            self.client.config_dir.chmod(0o750)
            with self.assertRaisesRegex(ValueError, "private and controller-owned"):
                self.client.token("checkout")
            run.assert_called_once()

    def test_login_directory_cannot_overlap_worker_mounts_or_use_app_fallback(self):
        for directory in (self.root, self.client.config_dir / "spool"):
            with self.subTest(directory=directory), self.assertRaisesRegex(ValueError, "separate"):
                self.client.require_separate(directory)
        with self.assertRaisesRegex(ValueError, "either GitHub user authentication or a GitHub App"):
            GitHubUser("test-org/sample", {**self.config, "github_app_id": "1"})


class LivePublishTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "--initial-branch", "main")
        self.source = self.repo / "main.py"
        self.source.write_text("print(1)\n")
        self.base = self.commit("base")
        self.source.write_text("print(2)\n")
        self.candidate = self.commit("candidate")
        key = self.root / "app.pem"
        key.write_text("placeholder used only in mocked transport")
        key.chmod(0o600)
        image = f"local/project@sha256:{'b' * 64}"
        self.live = FactoryLive({
            "repository": "test-org/sample", "github_app_id": "1", "github_installation_id": "2",
            "github_private_key_file": str(key), "goose_image": image, "goose_model": "model",
            "goose_network": "gateway-network", "goose_gateway": "http://gateway:4000",
            "verifier_image": image, "checks": [{"name": "test", "command": ["python", "main.py"]}],
        }, self.root / "mirror")
        self.remote = self.live.github = MockGitHub(self.base)
        real_git = git

        def push_to_mock(path, *args, **kwargs):
            if args[0] != "push":
                return real_git(path, *args, **kwargs)
            self.assertEqual(args[1], f"--force-with-lease=refs/heads/factory/project/item:{self.remote.head or ''}")
            self.remote.head = args[-1].split(":")[0]
            for entry in self.remote.entries:
                entry["head"]["sha"] = self.remote.head

        mocked = patch("factory.live.git", side_effect=push_to_mock)
        self.addCleanup(mocked.stop)
        mocked.start()

    def commit(self, message):
        git(self.repo, "add", "--all")
        git(self.repo, "commit", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    def test_split_subscription_starts_without_a_goose_gateway(self):
        config = {key: value for key, value in self.live.config.items() if not key.startswith("goose_")}
        config["omnigent"] = {"split_codex": "subscription"}
        with patch("factory.omnigent_runner.OmnigentRunner") as managed:
            live = FactoryLive(config, self.root / "split-mirror")
        managed.assert_called_once_with(config["omnigent"], live)
        self.assertIs(live.omnigent, managed.return_value)
        with self.assertRaisesRegex(RuntimeError, "broker subscription"):
            live.goose(self.repo, "test", lambda: False)

    def test_goose_handoff_rolls_back_to_the_linked_worktree_if_install_fails(self):
        workspace = self.root / "workspace"
        git(self.repo, "worktree", "add", "--detach", str(workspace), self.candidate)
        metadata = (workspace / ".git").stat()

        def run_container(snapshot, *args, **kwargs):
            self.assertFalse((snapshot / ".git").exists())
            (snapshot / "main.py").unlink()
            (snapshot / "new.py").write_text("candidate\n")
            return 0, "ok"

        rename = Path.rename

        def fail_install(path, destination):
            if destination == workspace and path.name == "staged":
                raise OSError(errno.ENOSPC, "injected install failure")
            return rename(path, destination)

        with (patch("factory.live.execute", return_value=(0, "true")),
              patch.object(self.live, "run_container", side_effect=run_container)):
            with patch.object(Path, "rename", fail_install):
                with self.assertRaisesRegex(OSError, "injected install failure"):
                    self.live.goose(workspace, "test", lambda: False)
            self.assertEqual(git(workspace, "status", "--porcelain"), "")
            self.assertEqual((workspace / ".git").stat().st_ino, metadata.st_ino)
            self.assertEqual(list(self.root.glob(".handoff-*")), [])
            self.assertEqual(self.live.goose(workspace, "test", lambda: False), "ok")

        self.assertEqual(git(workspace, "rev-parse", "HEAD"), self.candidate)
        self.assertEqual((workspace / ".git").stat().st_ino, metadata.st_ino)
        self.assertFalse((workspace / "main.py").exists())
        self.assertEqual((workspace / "new.py").read_text(), "candidate\n")

    def test_verifier_pids_limit_reaches_the_offline_runner(self):
        for config, expected in (({}, "128"), ({"verifier_pids_limit": 256}, "256")):
            live = FactoryLive({**self.live.config, **config}, self.root / "verifier-mirror")
            with (patch("factory.live.bounded_runner", return_value=(0, "ok")) as run,
                  patch.object(live, "stop_container") as stop):
                self.assertEqual(live.verify(self.repo, {"key": "test"}, lambda: False)[0]["code"], 0)
            args = run.call_args.args[0]
            self.assertEqual(args[args.index("--pids-limit") + 1], expected)
            self.assertEqual(args[args.index("--network") + 1], "none")
            self.assertIn("--read-only", args)
            stop.assert_called_once()

    def test_rejects_invalid_verifier_pids_limit(self):
        for value in (False, "256", 0, -1, 4097):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "verifier_pids_limit"):
                FactoryLive({**self.live.config, "verifier_pids_limit": value}, self.root / "verifier-mirror")

    def test_rejects_malformed_task_scope_on_a_verifier_check(self):
        check = {"name": "Native browser acceptance", "command": ["/opt/verifier/check-native-browser"]}
        for keys in ("orbit-mayhem", [], [1], ["Orbit-Mayhem"]):
            checks = [{**check, "task_keys": keys}, *self.live.config["checks"]]
            with self.subTest(task_keys=keys), self.assertRaisesRegex(ValueError, "Check task_keys"):
                FactoryLive({**self.live.config, "checks": checks}, self.root / "verifier-mirror")

    def test_parallel_stages_require_explicit_boolean_opt_in(self):
        for option in ("parallel_verification", "parallel_builds", "parallel_ci_observations"):
            self.assertFalse(getattr(self.live, option))
            config = {**self.live.config, option: True}
            self.assertTrue(getattr(FactoryLive(config, self.root / "parallel-mirror"), option))
            for value in (None, 1, "true"):
                with self.subTest(option=option, value=value), self.assertRaisesRegex(ValueError, option):
                    FactoryLive({**config, option: value}, self.root / "parallel-mirror")

    def test_managed_parallel_workers_default_to_configured_capacity(self):
        config = {**self.live.config, "omnigent": {"fixture": True}, "capacity": {
            "headroom_mib": 4096, "pool_mib": 16384, "model_mib": 4096, "verifier_mib": 2048,
        }}
        with patch("factory.omnigent_runner.OmnigentRunner"):
            live = FactoryLive(config, self.root / "parallel-mirror")
            self.assertTrue(live.parallel_builds)
            self.assertTrue(live.parallel_verification)
            self.assertEqual(live.parallel_workers, 8)
            serial = FactoryLive({**config, "parallel_builds": False, "parallel_verification": True},
                                 self.root / "serial-mirror")
            self.assertFalse(serial.parallel_builds)
            self.assertTrue(serial.parallel_verification)
            with self.assertRaisesRegex(ValueError, "parallel_workers requires parallel_builds"):
                FactoryLive({**config, "parallel_builds": False, "parallel_verification": True,
                             "parallel_workers": 5}, self.root / "serial-mirror")
            for limit in (True, 1, 0, "4"):
                with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, "parallel_workers"):
                    FactoryLive({**config, "parallel_workers": limit}, self.root / "parallel-mirror")

    def publish(self, candidate=None, base="main", previous_sha=None, body="Demo body", **options):
        return self.live.publish(
            self.repo, "factory/project/item", base, candidate or self.candidate,
            "Sample draft", body, "run-1", base_sha=self.base, previous_sha=previous_sha, **options,
        )

    def use_owner_publisher(self):
        binary = self.root / "gh"
        binary.write_text("fixture binary never executed\n")
        binary.chmod(0o700)
        login = self.root / "private-login"
        login.mkdir(mode=0o700)
        config = {key: value for key, value in self.live.config.items()
                  if key not in ("github_app_id", "github_installation_id", "github_private_key_file")}
        config["github_user"] = {"login": "fixture-owner", "id": 8, "repository_id": 9,
                                 "gh_binary": str(binary.resolve()), "config_dir": str(login.resolve())}
        self.live = FactoryLive(config, self.root / "factory-data" / "repository")
        publisher = self.live.github
        author = {"login": publisher.login, "id": publisher.user_id, "type": "User"}

        def request(method, path, token, data=None):
            if path == "/user":
                return author
            if path == publisher.repo_api:
                return {"id": publisher.repository_id, "full_name": publisher.repository, "permissions": {"push": True}}
            try:
                return self.remote.request(method, path, token, data)
            finally:
                if method in ("POST", "PATCH"):
                    for entry in self.remote.entries:
                        entry["user"] = dict(author)
                        for side in ("base", "head"):
                            entry[side]["repo"]["id"] = publisher.repository_id

        self.enterContext(patch.object(publisher, "request", side_effect=request))
        self.enterContext(patch("factory.live.subprocess.run",
                                return_value=CompletedProcess([], 0, stdout=UserPublisherTest.token)))

    def test_user_authored_draft_recovers_after_github_saved_response(self):
        self.use_owner_publisher()
        self.remote.lose_response = True
        intents = []
        with self.assertRaisesRegex(RuntimeError, "requires approval"):
            self.publish()
        self.assertIsNone(self.remote.head)
        draft = self.publish(on_intent=intents.append, before_write=lambda: None)
        self.assertEqual((draft["author_login"], draft["author_id"], draft["commit"]),
                         ("fixture-owner", 8, self.candidate))
        self.assertEqual(intents[0]["owner_publish"], {"login": "fixture-owner", "id": 8, "repository_id": 9})
        self.assertEqual(self.live.recover_published_draft(intents[0], "run-1"), draft)
        resumed = self.publish(prior_intent=intents[0], on_intent=intents.append, before_write=lambda: None)
        self.assertEqual(resumed, draft)
        self.assertEqual(self.remote.created, 1)
        self.assertEqual(self.live.status(draft, run_id="run-1")["ci"], "passed")

    def test_lost_create_response_does_not_claim_an_unverified_draft(self):
        self.use_owner_publisher()
        self.remote.lose_response = True
        request = self.live.github.request
        for mismatch in ("owner", "run marker", "candidate marker", "head", "multiple"):
            with self.subTest(mismatch=mismatch):
                self.remote.entries.clear()
                self.remote.head = None

                def read_back(method, path, token, data=None):
                    result = request(method, path, token, data)
                    if method == "GET" and "/pulls?" in path and result:
                        entry = deepcopy(result[0])
                        entry["body"] += "\nOperator edit"
                        if mismatch == "owner":
                            entry["user"]["id"] += 1
                        elif mismatch == "run marker":
                            entry["body"] = entry["body"].replace("factory-run:run-1", "factory-run:other")
                        elif mismatch == "candidate marker":
                            entry["body"] = entry["body"].replace(self.candidate, "a" * 40)
                        elif mismatch == "head":
                            entry["head"]["sha"] = "a" * 40
                        else:
                            return [entry, {**entry, "number": 8}]
                        return [entry]
                    return result

                with patch.object(self.live.github, "request", side_effect=read_back):
                    with self.assertRaisesRegex(RuntimeError, "Connection dropped after saving"):
                        self.publish(on_intent=lambda intent: None, before_write=lambda: None)

    def test_user_publisher_refuses_or_marks_a_foreign_draft_stale(self):
        self.use_owner_publisher()
        intents = []
        draft = self.publish(on_intent=intents.append, before_write=lambda: None)
        self.remote.entries[0]["user"]["type"] = "Bot"
        with self.assertRaisesRegex(RuntimeError, "Existing draft author"):
            self.publish(on_intent=intents.append, before_write=lambda: None)
        self.assertEqual(self.remote.patched, 0)
        self.assertEqual(self.live.status(draft, run_id="run-1")["ci"], "stale")
        self.assertEqual(self.live.required_status(draft, [], "run-1")["ci"], "stale")
        self.assertIsNone(self.live.recover_published_draft(intents[0], "run-1"))

    def test_user_legacy_status_checks_marker_before_reading_ci(self):
        self.use_owner_publisher()
        draft = self.publish(on_intent=lambda _: None, before_write=lambda: None)
        self.remote.entries[0]["body"] = "Marker removed"
        self.live.github.request.reset_mock()
        observed = self.live.status(draft, run_id="run-1")
        self.assertEqual(observed["ci"], "stale")
        self.assertFalse(any("check-runs?" in call.args[1] for call in self.live.github.request.call_args_list))

    def test_user_legacy_status_withholds_green_when_draft_changes_during_check_read(self):
        self.use_owner_publisher()
        draft = self.publish(on_intent=lambda _: None, before_write=lambda: None)
        saved = deepcopy(self.remote.entries[0])
        request = self.live.github.request.side_effect
        exact_check_path = f"/repos/test-org/sample/commits/{self.candidate}/check-runs?filter=latest&per_page=100"
        for scenario in ("marker", "ready", "head", "base"):
            with self.subTest(scenario=scenario):
                self.remote.entries[0] = deepcopy(saved)
                self.remote.head = self.candidate
                self.remote.base = self.base
                checks_seen = []

                def changed(method, path, token, data=None):
                    result = request(method, path, token, data)
                    if path == exact_check_path:
                        checks_seen.append(result)
                        if scenario == "marker":
                            self.remote.entries[0]["body"] = "Marker removed"
                        elif scenario == "ready":
                            self.remote.entries[0]["draft"] = False
                        elif scenario == "head":
                            self.remote.head = "1" * 40
                        else:
                            self.remote.base = "2" * 40
                    return result

                with patch.object(self.live.github, "request", side_effect=changed):
                    observed = self.live.status(draft, run_id="run-1")
                self.assertEqual(len(checks_seen), 1)
                self.assertEqual(checks_seen[0]["check_runs"][0]["conclusion"], "success")
                self.assertEqual(observed["ci"], "stale")
                self.assertNotIn("ci_required", observed)

    def test_sync_preserves_only_explicit_github_draft_flags(self):
        receipt = self.publish()
        self.assertIs(receipt["is_draft"], True)
        remote = self.remote.entries[0]
        remote["draft"] = False
        self.assertIs(self.live.status(receipt)["is_draft"], False)
        remote["draft"] = True
        self.assertIs(self.live.status(receipt)["is_draft"], True)
        for invalid in (None, "false", 0):
            remote["draft"] = invalid
            self.assertNotIn("is_draft", self.live.status(receipt))
        del remote["draft"]
        self.assertNotIn("is_draft", self.live.status(receipt))

    def test_changed_inflight_description_keeps_human_edits_and_requires_new_inspection(self):
        intents = []
        recorded = self.publish(on_intent=intents.append)
        original = self.remote.entries[0]["body"]
        self.remote.entries[0]["body"] = "Human edit\n" + original
        intent, = intents
        self.assertIsNone(intent["number"])
        pending = {"pending_branch": recorded["head"], "pending_pull_number": recorded["number"],
                   "candidate_sha": self.candidate, "description_conflict": True}
        self.assertEqual(self.live.recover_published_draft(intent, "run-1"), pending)
        for failure in (GitHubError("GET", "/base", 404), GitHubError("GET", "/base", 429)):
            with self.subTest(failure=failure), patch.object(self.live, "branch_sha", side_effect=failure) as lookup:
                self.assertEqual(self.live.recover_published_draft(intent, "run-1"), pending)
                lookup.assert_called_once_with(intent["base"], "test-placeholder")
        self.remote.base = "a" * 40
        self.assertEqual(self.live.recover_published_draft(intent, "run-1"), {**pending, "observed_base_sha": self.remote.base})
        with self.assertRaises(DraftBaseMoved):
            self.publish(prior_intent=intent)
        self.remote.base = self.base
        with self.assertRaises(PublishedDraftEdited):
            self.publish(prior_intent=intent)
        with self.assertRaises(PublishedDraftEdited):
            self.publish(previous_sha=self.candidate, prior_intent=intent)
        self.assertEqual(self.live.recover_published_draft(intent, "run-1"), pending)
        self.assertEqual(self.remote.entries[0]["body"], "Human edit\n" + original)
        self.source.write_text("print(3)\n")
        repair = self.commit("repair")
        with self.assertRaisesRegex(RuntimeError, "previous draft description was edited"):
            self.publish(repair, previous_sha=self.candidate, prior_intent=intent)
        self.assertEqual(self.remote.head, self.candidate)
        self.assertEqual(self.remote.entries[0]["body"], "Human edit\n" + original)

    def test_same_head_republication_requires_exact_wire_body_and_matching_intent(self):
        self.use_owner_publisher()
        intents = []
        options = {"on_intent": intents.append, "before_write": lambda: None}
        exact = self.publish(**options)
        intent, = intents
        self.assertEqual(self.publish(previous_sha=self.candidate, prior_intent=intent, **options), exact)
        for body, digest in (("Newly approved prose", intent["description_sha256"]), ("Demo body", "b" * 64)):
            with self.subTest(body=body), self.assertRaises(PublishedDraftEdited):
                self.publish(previous_sha=self.candidate, prior_intent={**intent, "description_sha256": digest},
                             body=body, **options)
        original = deepcopy(self.remote.entries[0])
        for mismatch in ("candidate marker", "run marker", "author", "head"):
            entry = deepcopy(original)
            if mismatch == "candidate marker":
                entry["body"] = entry["body"].replace(self.candidate, "a" * 40)
            elif mismatch == "run marker":
                entry["body"] = entry["body"].replace("factory-run:run-1", "factory-run:other")
            elif mismatch == "author":
                entry["user"]["id"] += 1
            else:
                entry["head"]["sha"] = "a" * 40
            self.remote.entries[:] = [entry]
            with self.subTest(mismatch=mismatch), self.assertRaises(RuntimeError) as error:
                self.publish(previous_sha=self.candidate, prior_intent=intent, **options)
            self.assertNotIsInstance(error.exception, PublishedDraftEdited)
        self.assertEqual((self.remote.created, self.remote.patched), (1, 0))

    def test_reconcile_when_github_saves_before_losing_response(self):
        self.remote.lose_response = True
        first = self.publish()
        second = self.publish()
        self.assertEqual(first["number"], second["number"])
        self.assertEqual(self.remote.created, 1)
        self.assertEqual(second["commit"], self.candidate)
        self.assertEqual(self.live.status(second)["ci"], "passed")

    def test_retarget_and_replace_an_owned_stack_head(self):
        first = self.publish(base="factory/project/parent")
        self.source.write_text("print(3)\n")
        newer = self.commit("new candidate")
        updated = self.publish(newer, previous_sha=first["commit"])
        self.assertEqual(updated["number"], first["number"])
        self.assertEqual(updated["base"], "main")
        self.assertEqual(updated["commit"], newer)
        self.assertEqual(self.remote.created, 1)
        self.assertEqual(self.remote.patched, 1)

    def test_refuse_a_remote_head_changed_outside_factory(self):
        self.publish()
        self.remote.entries[0]["head"]["sha"] = "a" * 40
        self.remote.head = "a" * 40
        self.source.write_text("print(3)\n")
        newer = self.commit("new candidate")
        with self.assertRaisesRegex(RuntimeError, "outside Factory"):
            self.publish(newer, previous_sha=self.candidate)
        self.assertEqual(self.remote.head, "a" * 40)

    def test_retarget_after_interrupted_draft_update(self):
        first = self.publish(base="factory/project/parent")
        self.source.write_text("print(3)\n")
        interrupted_head = self.commit("first retarget")
        intents = []
        remote_request = self.remote.request

        def interrupt_patch(method, *args):
            if method == "PATCH":
                self.assertEqual(self.remote.head, interrupted_head)
                self.assertEqual(intents[-1]["observed_head"], first["commit"])
                raise RuntimeError("Connection dropped before saving retarget")
            return remote_request(method, *args)

        with patch.object(self.remote, "request", side_effect=interrupt_patch):
            with self.assertRaisesRegex(RuntimeError, "before saving retarget"):
                self.publish(interrupted_head, previous_sha=first["commit"], on_intent=intents.append)
        self.assertEqual(self.remote.entries[0]["base"]["ref"], "factory/project/parent")
        self.source.write_text("print(4)\n")
        newer = self.commit("retarget with fresh evidence")
        updated = self.publish(newer, previous_sha=first["commit"], prior_intent=intents[-1])
        self.assertEqual(updated["number"], first["number"])
        self.assertEqual(updated["commit"], newer)
        self.assertEqual(updated["base"], "main")
        self.assertEqual(self.remote.created, 1)
        self.assertEqual(self.remote.patched, 1)

    def test_recover_branch_push_without_a_created_draft(self):
        intents = []
        remote_request = self.remote.request

        def interrupt_post(method, *args):
            if method == "POST":
                self.assertEqual(self.remote.head, self.candidate)
                self.assertIsNone(intents[-1]["observed_head"])
                raise RuntimeError("Connection dropped before creating draft")
            return remote_request(method, *args)

        with patch.object(self.remote, "request", side_effect=interrupt_post):
            with self.assertRaisesRegex(RuntimeError, "before creating draft"):
                self.publish(on_intent=intents.append)
        self.source.write_text("print(3)\n")
        newer = self.commit("repin after failure")
        published = self.publish(newer, prior_intent=intents[-1])
        self.assertEqual(published["commit"], newer)
        self.assertEqual(self.remote.created, 1)

    def test_repair_is_incomplete_until_the_description_matches_the_new_head(self):
        first = self.publish()
        self.source.write_text("print(3)\n")
        newer = self.commit("repaired candidate")
        intents = []
        remote_request = self.remote.request

        def interrupt_patch(method, *args):
            if method == "PATCH":
                self.assertEqual(self.remote.head, newer)
                self.remote.entries[0]["head"]["sha"] = newer
                raise RuntimeError("Connection dropped before updating the description")
            return remote_request(method, *args)

        with patch.object(self.remote, "request", side_effect=interrupt_patch):
            with self.assertRaisesRegex(RuntimeError, "before updating the description"):
                self.publish(newer, previous_sha=first["commit"], on_intent=intents.append)
        pending = {
            "pending_branch": first["head"], "pending_pull_number": first["number"], "candidate_sha": newer,
        }
        self.assertEqual(self.live.recover_published_draft(intents[-1], "run-1"), pending)
        self.assertIsNone(self.live.recover_published_draft({**intents[-1], "observed_head": "b" * 40}, "run-1"))
        self.remote.base = "c" * 40
        self.assertEqual(self.live.recover_published_draft(intents[-1], "run-1"), pending)
        with self.assertRaises(DraftBaseMoved):
            self.publish(newer, previous_sha=first["commit"], prior_intent=intents[-1])
        self.assertEqual((self.remote.created, self.remote.patched), (1, 0))
        self.remote.base = self.base
        updated = self.publish(newer, previous_sha=first["commit"], prior_intent=intents[-1])
        self.assertEqual(updated["number"], first["number"])
        self.assertEqual(updated["commit"], newer)
        self.assertIn(f"<!-- factory-candidate:{newer} -->", self.remote.entries[0]["body"].splitlines())
        self.assertEqual(self.live.recover_published_draft(intents[-1], "run-1", approved_body="New owner description"),
                         {**pending, "description_conflict": True})
        self.assertEqual(self.live.recover_published_draft(intents[-1], "run-1", approved_body="Demo body"), updated)
        self.assertEqual(self.live.recover_published_draft(intents[-1], "run-1"), updated)
        self.remote.base = "c" * 40
        self.assertEqual(self.live.recover_published_draft(intents[-1], "run-1"),
                         {**pending, "observed_base_sha": self.remote.base})
        with self.assertRaises(DraftBaseMoved):
            self.publish(newer, previous_sha=first["commit"], prior_intent=intents[-1])
        self.remote.entries[0]["body"] = f"<!-- factory-run:run-1 -->\n<!-- factory-candidate:{'d' * 40} -->"
        self.assertIsNone(self.live.recover_published_draft({**intents[-1], "description_pinned": False}, "run-1"))
        self.assertEqual(self.remote.created, 1)
        self.assertEqual(self.remote.patched, 1)

    def test_recover_saved_draft_after_the_base_moves_during_post(self):
        intents = []
        old_base = self.base
        git(self.repo, "checkout", "--quiet", "--detach", old_base)
        (self.repo / "unrelated.py").write_text("print('base advanced')\n")
        advanced_base = self.commit("unrelated work on main")
        remote_request = self.remote.request

        def advance_after_post(method, *args):
            result = remote_request(method, *args)
            if method == "POST":
                self.remote.base = advanced_base
            return result

        with patch.object(self.remote, "request", side_effect=advance_after_post):
            with self.assertRaisesRegex(RuntimeError, "base moved"):
                self.publish(on_intent=intents.append)
        self.assertEqual(self.remote.created, 1)
        self.base = advanced_base
        self.source.write_text("print(2)\n")
        newer = self.commit("verified on the new main")
        updated = self.publish(newer, prior_intent=intents[-1])
        self.assertEqual(updated["number"], 7)
        self.assertEqual(updated["commit"], newer)
        self.assertEqual(updated["base_sha"], advanced_base)
        self.assertEqual(self.remote.created, 1)
        self.assertEqual(self.remote.patched, 1)

    def test_publication_does_not_write_if_intent_cannot_be_saved(self):
        def fail_to_save(_intent):
            raise RuntimeError("Intent could not be committed")

        with self.assertRaisesRegex(RuntimeError, "Intent could not be committed"):
            self.publish(on_intent=fail_to_save)
        self.assertIsNone(self.remote.head)
        self.assertEqual(self.remote.created, 0)

    def test_write_callback_can_stop_after_preflight_without_pushing(self):
        intents = []

        def expired():
            self.assertEqual(intents[-1]["candidate_sha"], self.candidate)
            self.assertIsNone(self.remote.head)
            raise Interrupted()

        with self.assertRaises(Interrupted):
            self.publish(on_intent=intents.append, before_write=expired)
        self.assertIsNone(self.remote.head)
        self.assertEqual(self.remote.created, 0)

    def test_write_callback_can_stop_after_push_without_creating_the_draft(self):
        heads = []
        intents = []

        def expire_after_push():
            heads.append(self.remote.head)
            if self.remote.head is not None:
                raise Interrupted()

        with self.assertRaises(Interrupted):
            self.publish(on_intent=intents.append, before_write=expire_after_push)
        self.assertEqual(heads, [None, self.candidate])
        self.assertEqual(self.remote.created, 0)
        intent = intents[-1]
        self.assertEqual(self.live.recover_published_draft(intent, "run-1"),
                         {"pending_branch": intent["branch"], "candidate_sha": self.candidate})
        self.remote.head = "b" * 40
        self.assertIsNone(self.live.recover_published_draft(intent, "run-1"))

    def test_existing_draft_update_checks_budget_before_patch_even_without_push(self):
        first = self.publish(base="factory/project/parent")
        intents = []

        def expired():
            self.assertEqual(intents[-1]["number"], first["number"])
            self.assertEqual(self.remote.head, first["commit"])
            raise Interrupted()

        with self.assertRaises(Interrupted):
            self.publish(previous_sha=first["commit"], on_intent=intents.append, before_write=expired)
        self.assertEqual(self.remote.patched, 0)
        self.assertEqual(self.remote.entries[0]["base"]["ref"], "factory/project/parent")

    def test_expired_recovery_reads_only_the_exact_already_published_draft(self):
        intents = []
        published = self.publish(on_intent=intents.append)
        with (
            patch.object(self.remote, "token", wraps=self.remote.token) as token,
            patch.object(self.remote, "request", wraps=self.remote.request) as request,
            patch("factory.live.git", side_effect=AssertionError("Recovery cannot write Git refs")),
        ):
            actual = self.live.recover_published_draft({**intents[-1], "number": published["number"]}, "run-1")
        token.assert_called_once_with("reconcile")
        self.assertEqual([event.args[0] for event in request.call_args_list], ["GET", "GET", "GET"])
        self.assertEqual(
            [event.args[1].removeprefix(self.remote.repo_api) for event in request.call_args_list[1:]],
            ["/git/ref/heads/factory/project/item", "/git/ref/heads/main"],
        )
        self.assertEqual(actual, published)
        self.assertEqual(self.remote.created, 1)

    def test_reconcile_installation_token_has_only_read_permissions(self):
        client = GitHubApp(self.live.repository, self.live.config)
        with (
            patch.object(client, "jwt", return_value="fixture-jwt"),
            patch.object(client, "request", return_value={"token": "fixture-token"}) as request,
        ):
            self.assertEqual(client.token("reconcile"), "fixture-token")
        request.assert_called_once_with(
            "POST", "/app/installations/2/access_tokens", "fixture-jwt",
            {"repositories": ["sample"], "permissions": {"contents": "read", "pull_requests": "read"}},
        )

    def test_token_refresh_is_shared_by_purpose_without_blocking_other_purposes(self):
        client = GitHubApp(self.live.repository, self.live.config)
        status_started, second_started, release = Event(), Event(), Event()

        def mint(_method, _path, _jwt, data):
            if "checks" in data["permissions"]:
                status_started.set()
                if not release.wait(4):
                    raise AssertionError("The test did not release the status token request")
                return {"token": "fixture-status"}
            return {"token": "fixture-publish"}

        def second_status():
            second_started.set()
            return client.token("status")

        with (
            patch.object(client, "jwt", return_value="fixture-jwt"),
            patch.object(client, "request", side_effect=mint) as request,
            ThreadPoolExecutor(max_workers=3) as threads,
        ):
            first = threads.submit(client.token, "status")
            try:
                self.assertTrue(status_started.wait(2))
                second = threads.submit(second_status)
                self.assertTrue(second_started.wait(2))
                write = threads.submit(client.token, "publish")
                self.assertEqual(write.result(timeout=2), "fixture-publish")
                self.assertFalse(second.done())
            finally:
                release.set()
            self.assertEqual(first.result(timeout=2), "fixture-status")
            self.assertEqual(second.result(timeout=2), "fixture-status")
            self.assertEqual(request.call_count, 2)

    def test_confirmed_rate_limit_pauses_other_github_requests_until_the_deadline(self):
        path = "/repos/test-org/sample/pulls/1"
        for status, headers, body, delay in (
            (429, {"Retry-After": "120"}, None, 120),
            (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1095"}, None, 95),
            (403, {}, b'{"message":"You have exceeded a secondary rate limit."}', 60),
            (429, {}, None, 60),
        ):
            with self.subTest(status=status, headers=headers):
                client = GitHubApp(self.live.repository, self.live.config)
                now = 100
                response = BytesIO(body) if body else None
                error = HTTPError(f"https://api.github.com{path}", status, "Fixture limit", headers, response)
                with (
                    patch("factory.live.time.monotonic", side_effect=lambda: now),
                    patch("factory.live.time.time", return_value=1000),
                    patch.object(client.http, "open", side_effect=[error, BytesIO(b'{"resumed": true}')]) as send,
                ):
                    with self.assertRaises(GitHubRateLimited) as limited:
                        client.request("GET", path, "read-token")
                    self.assertEqual((limited.exception.status, limited.exception.retry_after), (status, delay))
                    now += delay - 1
                    with self.assertRaises(GitHubRateLimited) as waiting:
                        client.request("GET", "/repos/test-org/sample/pulls/2", "other-token")
                    self.assertEqual(waiting.exception.retry_after, 1)
                    self.assertEqual(send.call_count, 1)
                    now += 1
                    self.assertEqual(client.request("GET", path, "read-token"), {"resumed": True})

    def test_incomplete_github_read_is_retryable_without_exposing_its_body(self):
        client = GitHubApp(self.live.repository, self.live.config)
        path = "/repos/test-org/sample/pulls/1"
        response = BytesIO()
        with (patch.object(client.http, "open", return_value=response),
              patch.object(response, "read", side_effect=IncompleteRead(b"fixture private content", expected=15))):
            with self.assertRaisesRegex(TransientFailure, "^GitHub API connection failed$") as failure:
                client.request("GET", path, "read-token")
        self.assertTrue(failure.exception.retryable)

    def test_github_permission_failure_preserves_other_requests(self):
        client = GitHubApp(self.live.repository, self.live.config)
        path = "/repos/test-org/sample/pulls/1"
        error = HTTPError(f"https://api.github.com{path}", 403, "Fixture denied", {},
                          BytesIO(b'{"message":"Resource not accessible by integration"}'))
        with patch.object(client.http, "open", side_effect=[error, BytesIO(b'{"allowed": true}')]):
            with self.assertRaises(GitHubError) as denied:
                client.request("GET", path, "unprivileged")
            self.assertFalse(denied.exception.retryable)
            self.assertEqual(client.request("GET", path, "allowed"), {"allowed": True})

    def test_expired_recovery_rejects_unrelated_missing_or_changed_proof(self):
        intents = []
        self.publish(on_intent=intents.append)
        exact = deepcopy(self.remote.entries[0])
        intent = {**intents[-1], "number": exact["number"]}
        for changes in (
            {"repository": "test-org/another"}, {"branch": "main"}, {"base": "release"},
            {"candidate_sha": "invalid"}, {"base_sha": "invalid"}, {"number": 20},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(self.live.recover_published_draft({**intent, **changes}, "run-1"))
        for changes in (
            {"body": "<!-- factory-run:another-run -->"}, {"draft": False}, {"state": "closed"},
            {"head": {**exact["head"], "sha": "b" * 40}}, {"base": {"ref": "factory/project/parent"}},
            {"head": {**exact["head"], "ref": "factory/project/other"}},
            {"head": {**exact["head"], "repo": {"full_name": "test-org/another"}}},
        ):
            with self.subTest(changes=changes):
                self.remote.entries[:] = [{**exact, **changes}]
                self.assertIsNone(self.live.recover_published_draft(intent, "run-1"))
        self.remote.entries[:] = [exact, exact]
        self.assertIsNone(self.live.recover_published_draft(intent, "run-1"))
        self.remote.entries[:] = [exact]
        self.remote.head = "d" * 40
        self.assertIsNone(self.live.recover_published_draft(intent, "run-1"))
        self.remote.head = None
        self.assertIsNone(self.live.recover_published_draft(intent, "run-1"))
        self.remote.head = self.candidate
        self.remote.base = "c" * 40
        self.assertEqual(self.live.recover_published_draft(intent, "run-1"), {
            "pending_branch": intent["branch"], "pending_pull_number": intent["number"],
            "candidate_sha": self.candidate, "observed_base_sha": self.remote.base,
        })
        self.remote.base = None
        self.assertIsNone(self.live.recover_published_draft(intent, "run-1"))

    def test_expired_recovery_requires_both_pull_request_repository_identities(self):
        intents = []
        published = self.publish(on_intent=intents.append)
        intent = {**intents[-1], "number": published["number"]}
        draft = deepcopy(self.remote.entries[0])
        for part in ("head", "base"):
            with self.subTest(part=part):
                omitted = {k: v for k, v in draft[part].items() if k != "repo"}
                self.remote.entries[:] = [{**draft, part: omitted}]
                self.assertIsNone(self.live.recover_published_draft(intent, "run-1"))

    def test_prior_intent_cannot_override_an_unrelated_head_or_marker(self):
        intents = []
        self.publish(on_intent=intents.append)
        self.source.write_text("print(3)\n")
        newer = self.commit("new candidate")
        self.remote.head = self.remote.entries[0]["head"]["sha"] = "a" * 40
        with self.assertRaisesRegex(RuntimeError, "outside Factory"):
            self.publish(newer, prior_intent=intents[-1], on_intent=intents.append)
        self.assertEqual(len(intents), 1)
        self.assertEqual(self.remote.head, "a" * 40)
        self.remote.head = self.remote.entries[0]["head"]["sha"] = self.candidate
        with self.assertRaisesRegex(RuntimeError, "outside Factory"):
            self.publish(newer, prior_intent={**intents[-1], "repository": "test-org/another"})
        self.remote.entries[0]["body"] = "<!-- factory-run:another-run -->"
        with self.assertRaisesRegex(RuntimeError, "another pull request"):
            self.publish(newer, prior_intent=intents[-1])
        self.assertEqual(self.remote.patched, 0)

    def test_refuse_publishing_a_changed_workflow(self):
        workflows = self.repo / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "test.yml").write_text("name: test\n")
        new = self.commit("change policy")
        with self.assertRaisesRegex(RuntimeError, "protected path"):
            self.publish(new)

    def test_refuse_a_moved_base(self):
        self.remote.base = "a" * 40
        with self.assertRaisesRegex(RuntimeError, "base moved"):
            self.publish()
        self.assertEqual(self.remote.created, 0)

    def test_recovered_draft_checks_current_base_before_accepting_prior_publication(self):
        draft = self.publish()
        self.remote.base = "a" * 40
        with self.assertRaisesRegex(RuntimeError, "base moved"):
            self.publish()
        self.assertEqual(self.live.status(draft)["base_sha"], self.remote.base)
        self.assertEqual(self.remote.created, 1)

    def test_issue_intake_matches_open_issues_with_exact_label_only(self):
        records = [
            {"number": 1, "state": "open", "title": "Eligible", "labels": [{"name": "factory ok"}]},
            {"number": 2, "state": "closed", "title": "Closed", "labels": [{"name": "factory ok"}]},
            {"number": 3, "state": "open", "title": "Wrong label", "labels": [{"name": "factory"}]},
            {"number": 4, "state": "open", "title": "PR", "labels": [{"name": "factory ok"}],
             "pull_request": {"url": "test"}},
        ]
        with patch.object(self.remote, "request", return_value=records) as request:
            self.assertEqual(self.live.intake_issues(), [])
            request.assert_not_called()
            self.live.issue_label = "factory ok"
            self.assertEqual([issue["number"] for issue in self.live.intake_issues()], [1])
            self.assertEqual(request.call_args.args[0], "GET")
            self.assertIn("labels=factory+ok", request.call_args.args[1])

    def test_builder_returns_only_explicit_rebuttal(self):
        event = json.dumps({"type": "message", "message": {"role": "assistant", "content": [{
            "type": "text", "text": '{"rebuttal":"Measured delta was zero"}',
        }]}})
        with patch.object(self.live, "goose", return_value=event):
            result = self.live.build(self.repo, {"title": "Test rebuttal"}, "Review finding", lambda: False)
        self.assertEqual(result["rebuttal"], "Measured delta was zero")

    def test_builder_and_repair_pick_assignments_for_the_approved_scope(self):
        account = SimpleNamespace(route=SimpleNamespace(provider="codex"))
        with patch.object(self.live, "omnigent") as runner:
            runner.build.return_value = {"reply": {}}
            self.live.build(self.repo, {"title": "Fix mode selector", "write_paths": ["web/src"]},
                            "Task brief", lambda: False, account=account)
            builder_prompt = runner.build.call_args.args[1]
            self.assertIn("repository mapping for cross-module changes", builder_prompt)
            self.assertIn("find the relevant browser fixture", builder_prompt)
            self.assertIn("Codex explorer", builder_prompt)
            self.assertIn("Handle small or serial work directly", builder_prompt)
            self.assertIs(runner.build.call_args.kwargs["account"], account)

            self.live.build(self.repo, {"title": "Repair queue check", "write_paths": None},
                            "Failed check receipt", lambda: False, account=account, role="repair")
            repair_prompt = runner.build.call_args.args[1]
            self.assertIn("reported failure to choose a reproduction", repair_prompt)
            self.assertNotIn("find the relevant browser fixture", repair_prompt)
            self.assertEqual(runner.build.call_args.kwargs["role"], "repair")

    def test_read_only_workers_select_task_specific_evidence_on_pi(self):
        account = SimpleNamespace(route=SimpleNamespace(provider="neon"))
        task = {"title": "Check mode switch", "write_paths": ["integrations/omnigent/native/chat-ui.patch"]}
        with patch.object(self.live, "omnigent") as runner:
            runner.build.return_value = {"reply": {"approach": "reuse"}}
            self.live.research(self.repo, task, "Research skills", lambda: False, account=account)
            research_prompt = runner.build.call_args.args[1]
            self.assertIn("Compare distinct reuse candidates", research_prompt)
            self.assertIn("factory_delegate", research_prompt)
            self.assertIn("analyze supplied evidence on the approved model", research_prompt)
            self.assertTrue(runner.build.call_args.kwargs["read_only"])
            self.assertFalse(runner.build.call_args.kwargs["public_research"])

            runner.build.return_value = {"reply": {"verdict": "accept", "finding": "Verified behavior"}}
            self.live.critique(self.repo, task, "Changed areas and check results", lambda: False, account=account)
            review_prompt = runner.build.call_args.args[1]
            self.assertIn("test-gap review", review_prompt)
            self.assertIn("If the change affects a rendered view, find the relevant browser fixture", review_prompt)
            self.assertIn("Run repository and browser checks yourself", review_prompt)
            self.assertIn("Confirm blocking findings yourself", review_prompt)
            self.assertNotIn("Codex explorer", review_prompt)
            self.assertTrue(runner.build.call_args.kwargs["read_only"])

    def test_research_preserves_public_approval_without_enabling_search_on_pi(self):
        account = SimpleNamespace(route=SimpleNamespace(provider="neon"))
        with patch.object(self.live, "omnigent") as runner:
            runner.public_research = True
            runner.uses_split_codex.return_value = False
            runner.build.return_value = {"reply": {}, "public_search_used": True}
            result = self.live.research(self.repo, {"title": "Check mode switch"}, "Research skills",
                                        lambda: False, public=True, account=account)
        self.assertTrue(result["public_requested"])
        self.assertFalse(result["public_search_used"])
        self.assertFalse(runner.build.call_args.kwargs["public_research"])


class WorkspaceSnapshotTest(TestCase):
    def test_reject_symlinks_and_keep_controller_git_metadata_out(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            (source / ".git").mkdir()
            (source / ".git" / "config").write_text("metadata")
            (source / "app.py").write_text("print('hello')\n")
            snapshot = root / "snapshot"
            copy_tree(source, snapshot)
            self.assertTrue((snapshot / "app.py").exists())
            self.assertFalse((snapshot / ".git").exists())
            scratch = source / "scratch"
            scratch.mkdir()
            (scratch / "link\nname").symlink_to(root / "somewhere")
            with self.assertRaisesRegex(ValueError, r"symlink or nonregular file: 'scratch/link\\nname'$"):
                copy_tree(source, root / "invalid")
