"""Test the offline one-shot ACP connection and its binding checks."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from omnigent_factory_extension import codex_split_broker as broker
from omnigent_factory_extension.split_executor import SplitExecutorError


JOB = "a" * 32
OTHER = "b" * 32
ECHO_AGENT = """import sys
for line in sys.stdin.buffer:
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.flush()
"""


class CodexSplitBrokerTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.job = Path(scratch.name) / JOB
        self.job.mkdir(mode=0o700)
        self.directory = broker.prepare_tunnel(self.job)

    def test_private_tunnel_is_one_shot_and_cleans_child(self):
        processes = []
        start_child = subprocess.Popen

        def capture_process(*args, **kwargs):
            child = start_child(*args, **kwargs)
            processes.append(child)
            return child

        with (
            patch.object(broker, "ACP_COMMAND", (sys.executable, "-c", ECHO_AGENT)),
            patch.object(broker.subprocess, "Popen", side_effect=capture_process),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            serving = pool.submit(broker.serve, self.directory, JOB, timeout=2)
            socket_path = self.directory / broker.SOCKET_NAME
            deadline = time.monotonic() + 2
            # This fixture calls serve directly, before the CLI can set its private umask.
            while True:
                try:
                    mode = socket_path.lstat().st_mode
                except FileNotFoundError:
                    mode = 0
                if stat.S_ISSOCK(mode) and stat.S_IMODE(mode) == 0o600:
                    break
                self.assertLess(time.monotonic(), deadline, "The broker did not create its private socket")
                time.sleep(0.01)
            with broker.connect_to_broker(self.directory, JOB, timeout=2) as client:
                client.settimeout(2)
                with client.makefile("rwb") as stream:
                    for request in ({"method": "initialize"}, {"method": "session/prompt"}):
                        stream.write(json.dumps(request).encode() + b"\n")
                        stream.flush()
                        self.assertEqual(json.loads(stream.readline()), request)
                self.assertFalse(socket_path.exists())
                with self.assertRaisesRegex(SplitExecutorError, "did not accept"):
                    with broker.connect_to_broker(self.directory, JOB, timeout=0):
                        self.fail("A second connection reached the same broker")
            serving.result(timeout=3)

        [child] = processes
        self.assertIsNotNone(child.poll())
        with self.assertRaisesRegex(SplitExecutorError, "already been claimed"):
            broker.serve(self.directory, JOB, timeout=0)

    def test_rejects_mismatched_job_and_socket_symlink(self):
        with self.assertRaisesRegex(SplitExecutorError, "attestation does not match"):
            broker.serve(self.directory, OTHER, timeout=0)
        with self.assertRaisesRegex(SplitExecutorError, "attestation does not match"):
            with broker.connect_to_broker(self.directory, OTHER, timeout=0):
                self.fail("Mismatched job reached the broker")
        (self.directory / broker.SOCKET_NAME).symlink_to(self.directory / broker.JOB_MARKER)
        with self.assertRaisesRegex(SplitExecutorError, "not a private job socket"):
            with broker.connect_to_broker(self.directory, JOB, timeout=0):
                self.fail("Symlink was accepted as a broker socket")

    def test_rejects_non_private_directory_and_duplicate_preparation(self):
        with self.assertRaisesRegex(SplitExecutorError, "already been claimed"):
            broker.prepare_tunnel(self.job)
        self.directory.chmod(0o755)
        with self.assertRaisesRegex(SplitExecutorError, "private, owner-controlled"):
            broker.serve(self.directory, JOB, timeout=0)


if __name__ == "__main__":
    unittest.main()
