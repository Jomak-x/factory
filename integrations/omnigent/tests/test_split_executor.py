"""The split executor's private, single-connection job boundary."""
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from omnigent_factory_extension.split_executor import (
    CLIENT_CLAIM,
    JOB_MARKER,
    SOCKET_NAME,
    SplitExecutorError,
    connect_job,
    prepare_bridge,
    prepare_claim_directory,
    probe,
    serve,
)

JOB_ID = "1" * 32
FAKE_CODEX = """#!/usr/bin/env python3
import json
import os
import sys

assert sys.argv[1:] == ["exec-server", "--listen", "stdio"]
assert "FACTORY_FIXTURE_PRIVATE_MARKER" not in os.environ
result = {}
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    method = message["method"]
    params = message.get("params", {})
    if method == "fs/writeFile":
        result[params["path"]] = params["dataBase64"]
    if method == "fs/remove":
        assert params.get("recursive") is False and params.get("force") is False
        result.pop(params["path"])
    value = {"dataBase64": result[params["path"]]} if method == "fs/readFile" else {}
    print(json.dumps({"id":message["id"], "result":value}), flush=True)
"""


class SplitExecutorTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.job = self.root / JOB_ID
        self.job.mkdir(mode=0o700)

    @contextmanager
    def listener(self, bridge):
        path = bridge / SOCKET_NAME
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(path))
            try:
                path.chmod(0o600)
                listener.listen(1)
                yield listener
            finally:
                path.unlink(missing_ok=True)

    def test_both_mounts_attest_the_same_job_and_duplicate_claim_is_rejected(self):
        bridge = prepare_bridge(self.job)
        claims = prepare_claim_directory(self.job)
        self.assertEqual((bridge / JOB_MARKER).read_text(), JOB_ID + "\n")
        self.assertEqual((claims / JOB_MARKER).read_text(), JOB_ID + "\n")

        with self.listener(bridge) as listener:
            with connect_job(bridge, claims, JOB_ID, timeout=0.1) as connected:
                with listener.accept()[0] as peer:
                    peer.sendall(b"fixture")
                    self.assertEqual(connected.recv(7), b"fixture")
        self.assertTrue((claims / CLIENT_CLAIM).is_file())
        self.assertFalse((bridge / CLIENT_CLAIM).exists())

        with self.listener(bridge):
            with self.assertRaisesRegex(SplitExecutorError, "already been claimed"):
                with connect_job(bridge, claims, JOB_ID, timeout=0.1):
                    self.fail("A replaced executor socket was accepted")

    def test_mismatched_job_or_overlapping_mounts_fail_before_consuming_claim(self):
        bridge = prepare_bridge(self.job)
        claims = prepare_claim_directory(self.job)
        (claims / JOB_MARKER).write_text("2" * 32 + "\n")
        with self.assertRaisesRegex(SplitExecutorError, "attestation"):
            with connect_job(bridge, claims, JOB_ID, timeout=0.1):
                self.fail("A mismatched workspace was accepted")
        with self.assertRaisesRegex(SplitExecutorError, "outside"):
            with connect_job(bridge, bridge, JOB_ID, timeout=0.1):
                self.fail("The executor could access its own trusted claim")
        self.assertFalse((claims / CLIENT_CLAIM).exists())
        self.assertFalse((bridge / CLIENT_CLAIM).exists())

    def test_socket_symlink_is_rejected_and_cannot_be_retried(self):
        bridge = prepare_bridge(self.job)
        claims = prepare_claim_directory(self.job)
        decoy = self.root / "decoy"
        decoy.write_text("untrusted")
        (bridge / SOCKET_NAME).symlink_to(decoy)
        with self.assertRaisesRegex(SplitExecutorError, "private job socket"):
            with connect_job(bridge, claims, JOB_ID, timeout=0.1):
                self.fail("A socket symlink was accepted")
        self.assertTrue((claims / CLIENT_CLAIM).is_file())
        self.assertEqual(decoy.read_text(), "untrusted")

    def test_fixture_probe_uses_the_official_wire_and_worker_shuts_down(self):
        # The worker CLI applies this before bind creates the socket inode.
        self.addCleanup(os.umask, os.umask(0o077))
        bridge = prepare_bridge(self.job, fixture=True)
        claims = self.job / "account"
        program = self.root / "fixture-codex"
        program.write_text(FAKE_CODEX)
        program.chmod(0o700)
        errors = []

        def worker():
            try:
                serve(bridge, JOB_ID, workspace=self.root, codex=str(program), timeout=3)
            except Exception as error:
                errors.append(error)

        with patch.dict(os.environ, {"FACTORY_FIXTURE_PRIVATE_MARKER": "synthetic"}):
            thread = Thread(target=worker, daemon=True)
            thread.start()
            self.assertEqual(probe(bridge, claims, JOB_ID, timeout=3), {
                "job_id": JOB_ID, "official_exec_server": True, "fixture_write_read_remove": True,
            })
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertFalse((bridge / SOCKET_NAME).exists())
        with self.assertRaisesRegex(SplitExecutorError, "already been claimed"):
            serve(bridge, JOB_ID, workspace=self.root, codex=str(program), timeout=0.1)

    def test_probe_rejects_a_non_fixture_job_without_claiming_it(self):
        bridge = prepare_bridge(self.job)
        claims = prepare_claim_directory(self.job)
        with self.assertRaises(FileNotFoundError):
            probe(bridge, claims, JOB_ID, timeout=0.1)
        self.assertFalse((claims / CLIENT_CLAIM).exists())


if __name__ == "__main__":
    unittest.main()
