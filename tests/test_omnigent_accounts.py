from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from factory.omnigent_runner import AccountsCredential


class AccountsCredentialTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.file = self.root / "credentials.json"
        self.password = "test-operator-password"
        self.write("factory-operator", self.password)
        self.url = "http://127.0.0.1:13012"

    def write(self, username, password):
        self.file.write_text(json.dumps({"username": username, "password": password}))
        self.file.chmod(0o600)

    def credential(self, url=None, file=None):
        return AccountsCredential(
            url or self.url, str(file or self.file), self.root / "data", self.root / "spool",
        )

    def transport(self, handler):
        make_client = httpx.Client
        return patch.object(
            httpx, "Client",
            side_effect=lambda **options: make_client(transport=httpx.MockTransport(handler), **options),
        )

    @staticmethod
    def response(user="factory-operator", number=1, lifetime=300):
        raw = json.dumps({"user": {"id": user}, "token": f"header.payload.test{number}", "expires_in": lifetime})
        return httpx.Response(200, stream=httpx.ByteStream(raw.encode()))

    def test_reuses_one_login_and_renews_before_the_operation_deadline(self):
        calls = []
        clock = [10.0]

        def handle(request):
            self.assertEqual((request.method, str(request.url)), ("POST", self.url + "/auth/login"))
            self.assertEqual(json.loads(request.content), {"username": "factory-operator", "password": self.password})
            calls.append(request.url.path)
            return self.response(number=len(calls))

        credential = self.credential()
        with self.transport(handle) as clients, patch("factory.omnigent_runner.time.monotonic", side_effect=lambda: clock[0]):
            with ThreadPoolExecutor(max_workers=4) as pool:
                tokens = list(pool.map(credential.token, [20] * 6))
            self.assertEqual(tokens, ["header.payload.test1"] * 6)
            self.assertEqual(calls, ["/auth/login"])
            self.assertFalse(clients.call_args.kwargs["follow_redirects"])
            self.assertFalse(clients.call_args.kwargs["trust_env"])
            clock[0] = 260.0
            self.assertEqual(credential.token(30), "header.payload.test2")
            self.assertEqual(credential.token(30), "header.payload.test2")
        self.assertEqual(calls, ["/auth/login", "/auth/login"])

    def test_refuses_redirect_wrong_principal_and_insufficient_ttl(self):
        cases = (
            (lambda: httpx.Response(307, headers={"Location": "https://example.invalid/private"}), "renew"),
            (lambda: self.response(user="another-user"), "renew"),
            (lambda: self.response(lifetime=30), "expires before"),
        )
        for build_response, error in cases:
            with self.subTest(error=error):
                requests = []

                def handle(request):
                    requests.append(str(request.url))
                    return build_response()

                with self.transport(handle), self.assertRaisesRegex(RuntimeError, error) as caught:
                    self.credential().token(45)
                self.assertNotIn(self.password, str(caught.exception))
                self.assertEqual(requests, [self.url + "/auth/login"])

    def test_rejects_nonliteral_loopback_or_path_prefix(self):
        for url in ("https://omni.example", "http://localhost:13012", self.url + "/path", self.url + "?x=1"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.credential(url=url)

    def test_refuses_nonprivate_symlink_and_worker_paths(self):
        self.file.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "mode-0600"):
            self.credential()
        self.file.chmod(0o600)
        link = self.root / "symlink.json"
        link.symlink_to(self.file)
        with self.assertRaisesRegex(ValueError, "mode-0600"):
            self.credential(file=link)
        for directory in ("data", "spool"):
            target = self.root / directory / "private.json"
            with self.subTest(directory=directory), self.assertRaisesRegex(ValueError, "outside"):
                self.credential(file=target)

    def test_reload_allows_password_rotation_but_rejects_principal_change(self):
        credential = self.credential()
        replacement = "replacement-test-password"
        self.write("factory-operator", replacement)

        def handle(request):
            self.assertEqual(json.loads(request.content)["password"], replacement)
            return self.response()

        with self.transport(handle):
            self.assertEqual(credential.token(), "header.payload.test1")
        self.write("different-user", replacement)
        with patch("factory.omnigent_runner.time.monotonic", return_value=credential.expires_at + 1):
            with self.assertRaisesRegex(RuntimeError, "principal changed"):
                credential.token()
