import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from omnigent_factory_extension.codex_credentials import (
    CODEX_BINARY, FILE_STORE_CONFIG, CodexCredentialsBusy, CodexCredentialsMissing,
    CodexCredentialsUnavailable, codex_device_login, codex_process_env, codex_turn_lease, credential_store_lease,
)


def write_private(path, contents):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        output.write(contents)


class CodexCredentialStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = self.root / "persistent"
        self.store.mkdir(mode=0o700)
        self.auth = self.store / "auth.json"
        self.home = self.root / "codex"
        self.home.mkdir(mode=0o700)

    def test_mounts_an_ephemeral_symlink_to_the_current_atomic_generation(self):
        write_private(self.auth, b"old fixture")
        initial = self.auth.stat()
        with credential_store_lease(self.store) as lease:
            lease.link_into(self.home)
            lease.link_into(self.home)
            link = self.home / "auth.json"
            self.assertEqual(os.readlink(link), str(self.auth))
            next_file = self.store / ".auth-fixture"
            write_private(next_file, b"new fixture")
            next_file.replace(self.auth)
            lease.require_auth()
            self.assertTrue(link.is_symlink())
            self.assertNotEqual(link.stat().st_ino, initial.st_ino)
            self.assertEqual(stat.S_IMODE(link.stat().st_mode), 0o600)

    def test_inherited_child_descriptor_keeps_the_directory_locked_after_parent_release(self):
        write_private(self.auth, b"fixture")
        with credential_store_lease(self.store) as lease:
            with self.assertRaises(CodexCredentialsBusy):
                with credential_store_lease(self.store):
                    self.fail("The second lease was acquired")
            child = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                pass_fds=(lease.descriptor,),
            )
        try:
            with self.assertRaises(CodexCredentialsBusy):
                with credential_store_lease(self.store):
                    self.fail("The inherited lease was released early")
        finally:
            child.communicate(timeout=3)
        with credential_store_lease(self.store):
            self.assertEqual(child.returncode, 0)

    def fresh_auth(self, remaining):
        claims = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + remaining}).encode()).decode().rstrip("=")
        return json.dumps({"auth_mode": "chatgpt", "last_refresh": datetime.now(timezone.utc).isoformat(), "tokens": {
            "access_token": "e30." + claims + ".signed_fixture", "id_token": "fixture-id",
            "refresh_token": "fixture-canonical-refresh", "account_id": "fixture-account",
            "oauth_provenance": {"issuer": "https://example.invalid", "client_id": "fixture-client"},
        }, "agent_identity": {"jwt": "fixture-not-needed-for-inference"}}).encode()

    def test_fresh_login_can_run_independent_processes_but_still_excludes_rotation(self):
        original = self.fresh_auth(3600)
        write_private(self.auth, original)
        children = []
        try:
            with codex_turn_lease(self.store, lifetime=120) as first, codex_turn_lease(self.store, lifetime=120) as second:
                self.assertIsNotNone(first.snapshot)
                self.assertIsNotNone(second.snapshot)
                self.assertNotEqual(first.snapshot, second.snapshot)
                for lease in (first, second):
                    self.assertEqual(stat.S_IMODE(lease.snapshot.stat().st_mode), 0o600)
                    copy = json.loads(lease.snapshot.read_bytes())
                    self.assertEqual(copy["tokens"]["refresh_token"], "")
                    self.assertNotIn("oauth_provenance", copy["tokens"])
                    self.assertNotIn("agent_identity", copy)
                    children.append(subprocess.Popen(
                        [sys.executable, "-c", "import sys; sys.stdin.read()"],
                        stdin=subprocess.PIPE, pass_fds=(lease.descriptor,),
                    ))
                self.assertEqual(self.auth.read_bytes(), original)
                with self.assertRaises(CodexCredentialsBusy), credential_store_lease(self.store):
                    self.fail("A writer overlapped both shared turns")
            self.assertFalse(first.snapshot.exists())
            self.assertFalse(second.snapshot.exists())
            for child in children:
                with self.assertRaises(CodexCredentialsBusy), credential_store_lease(self.store):
                    self.fail("A writer overlapped an inherited shared lease")
                child.communicate(timeout=3)
            with credential_store_lease(self.store):
                self.assertEqual(self.auth.read_bytes(), original)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.communicate(timeout=3)

    def test_near_expiry_refuses_an_inference_snapshot_and_serializes_managed_refresh(self):
        write_private(self.auth, self.fresh_auth(419))
        with codex_turn_lease(self.store, lifetime=120) as lease:
            self.assertIsNone(lease.snapshot)
            lease.link_into(self.home)
            self.assertEqual((self.home / "auth.json").readlink(), self.auth)
            with self.assertRaises(CodexCredentialsBusy), codex_turn_lease(self.store, lifetime=120):
                self.fail("A second child overlapped the refresh-capable CLI")

    def test_only_an_absent_file_in_a_private_store_can_start_first_login(self):
        with self.assertRaises(CodexCredentialsMissing):
            with credential_store_lease(self.store):
                self.fail("Missing credentials were accepted")
        with credential_store_lease(self.store, require_auth=False) as lease:
            lease.link_into(self.home)
            self.assertTrue((self.home / "auth.json").is_symlink())
            with self.assertRaises(CodexCredentialsMissing):
                lease.require_auth()
            write_private(self.auth, b"fixture first sign-in")
            lease.require_auth()

    def test_refuses_symlink_or_insecure_storage_metadata(self):
        outside = self.root / "fixture"
        write_private(outside, b"fixture")
        self.auth.symlink_to(outside)
        with self.assertRaises(CodexCredentialsUnavailable):
            with credential_store_lease(self.store, require_auth=False):
                self.fail("A symlink was accepted as persistent storage")
        self.auth.unlink()
        os.link(outside, self.auth)
        with self.assertRaises(CodexCredentialsUnavailable):
            with credential_store_lease(self.store):
                self.fail("A multiply-linked credential was accepted")
        self.auth.unlink()
        write_private(self.auth, b"fixture")
        self.auth.chmod(0o640)
        with self.assertRaises(CodexCredentialsUnavailable):
            with credential_store_lease(self.store):
                self.fail("A group-readable credential was accepted")
        self.auth.chmod(0o600)
        self.store.chmod(0o750)
        with self.assertRaises(CodexCredentialsUnavailable):
            with credential_store_lease(self.store):
                self.fail("A group-readable credential directory was accepted")
        self.store.chmod(0o700)
        alias = self.root / "alias"
        alias.symlink_to(self.store, target_is_directory=True)
        with self.assertRaises(CodexCredentialsUnavailable):
            with credential_store_lease(alias):
                self.fail("A symlink was accepted as the credential mount")

    def test_never_replaces_a_preexisting_credential_in_the_ephemeral_home(self):
        write_private(self.auth, b"intended fixture")
        competing = self.home / "auth.json"
        write_private(competing, b"competing fixture")
        with credential_store_lease(self.store) as lease:
            with self.assertRaises(CodexCredentialsUnavailable):
                lease.link_into(self.home)
        self.assertFalse(competing.is_symlink())

    def test_device_login_uses_the_official_file_store_and_the_same_lease(self):
        def login(command, *, cwd, env, pass_fds, stdin, stderr, **options):
            self.assertEqual(command, [
                CODEX_BINARY, "-c", FILE_STORE_CONFIG,
                "-c", "features.respect_system_proxy=true", "-c", 'forced_login_method="chatgpt"',
                "login", "--device-auth",
            ])
            self.assertEqual(env["CODEX_HOME"], str(self.store))
            self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:3128")
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertEqual((stdin, stderr), (subprocess.DEVNULL, subprocess.DEVNULL))
            self.assertFalse((cwd / "auth.json").exists())
            self.assertFalse(self.auth.is_symlink())
            self.assertEqual(os.fstat(pass_fds[0]).st_ino, self.store.stat().st_ino)
            self.assertFalse(os.get_inheritable(pass_fds[0]))
            self.assertTrue(options["check"])
            with self.assertRaises(CodexCredentialsBusy):
                with credential_store_lease(self.store, require_auth=False):
                    self.fail("Device sign-in did not hold the lease")
            write_private(self.auth, b"fixture sign-in")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "fixture-env-not-forwarded"}), patch(
            "omnigent_factory_extension.codex_credentials.subprocess.run", side_effect=login,
        ) as command:
            codex_device_login(egress_proxy="http://127.0.0.1:3128", directory=self.store)
        self.assertFalse(command.call_args.kwargs["cwd"].exists())
        with credential_store_lease(self.store) as lease:
            lease.require_auth()

    def test_process_environment_rejects_proxy_shortcuts_and_credential_values(self):
        for proxy in (
            "https://127.0.0.1:3128", "http://127.0.0.1", "http://127.0.0.1:3128?",
            "http://private:fixture@127.0.0.1:3128", "http://127.0.0.1:3128/",
        ):
            with self.subTest(proxy=proxy), self.assertRaisesRegex(ValueError, "egress proxy"):
                codex_process_env(self.home, egress_proxy=proxy)


if __name__ == "__main__":
    unittest.main()
