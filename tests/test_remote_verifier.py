import json
from io import BytesIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from factory.capacity import Capacity, CapacityWait
from factory.gitops import RequiredOutputLines
from factory.live import FactoryLive
from factory.remote_verifier import RemoteVerifier, capture, verify_request


class RemoteVerifierTests(TestCase):
    def test_local_reservation_prefers_hackucf_then_offloads_only_compatible_checks(self):
        live = FactoryLive.__new__(FactoryLive)
        live.verify_checks = [{"name": "Python checks"}, {"name": "x86 checks"}]
        free = 1500
        live.capacity = Capacity({"headroom_mib": 400, "pool_mib": 1000,
                                  "model_mib": 800, "verifier_mib": 400}, lambda: free)
        live.remote_verifier = SimpleNamespace(check_names={"Python checks"}, output_line_receipts_available=True)
        task = {"key": "fixture"}
        with live.verification_slot(task, ["Python checks"]) as worker:
            self.assertEqual(worker, "local")
        with live.capacity.slot("model"):
            with live.verification_slot(task, ["Python checks"]) as worker:
                self.assertEqual(worker, "oracle")
            with self.assertRaises(CapacityWait), live.verification_slot(task, None):
                self.fail("An unapproved check reached Oracle")
        self.assertEqual(live.capacity.reserved, 0)

    def test_snapshot_transfer_returns_a_bound_receipt_and_busy_queues(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "local"
            source.mkdir()
            snapshot = source / "snapshot"
            snapshot.mkdir()
            (snapshot / "orders.py").write_text("TOTAL = 42\n")
            state = root / "remote"
            state.mkdir()
            image = "sha256:" + "a" * 64
            check = {"name": "Python checks", "command": ["python3", "/opt/check.py"],
                     "required_output_lines": ["Verified"]}
            remote = RemoteVerifier({"host": "worker@host.example", "identity_file": "/private/key",
                                     "known_hosts": "/private/hosts", "image": image,
                                     "check_names": [check["name"], "Lint"], "memory_mib": 1024}, lambda pin: pin)
            legacy_worker = False

            def exchange(command, seconds, interrupted, stdin=None, *, verifier=False, output_lines=None):
                if verifier:
                    self.assertEqual(command[:2], ["fixture-podman", "run"])
                    self.assertIn("--network=none", command)
                    self.assertIn("--read-only", command)
                    mount = command[command.index("--mount") + 1].split(",")[1].split("=", 1)[1]
                    self.assertEqual((Path(mount) / "orders.py").read_text(), "TOTAL = 42\n")
                    if output_lines:
                        return capture([sys.executable, "-c", "print('Verified'); print('x' * 20_000)"],
                                       seconds, interrupted, verifier=True, output_lines=output_lines)
                    return 0, "tests passed"
                self.assertIn("-oStrictHostKeyChecking=yes", command)
                self.assertEqual(list(source.iterdir()), [snapshot])
                wire = capture([sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"],
                               seconds, interrupted, stdin)
                answer = verify_request(BytesIO(wire), "fixture-podman", image, state)
                if legacy_worker:
                    answer.pop("matched_output_lines", None)
                return json.dumps(answer)

            with patch("factory.remote_verifier.capture", side_effect=exchange), patch(
                "factory.remote_verifier.subprocess.run", return_value=SimpleNamespace(returncode=0)
            ), patch("factory.remote_verifier.available_memory", return_value=4096):
                self.assertEqual(remote.check(snapshot, "b" * 40, check, 10, 128, lambda: False),
                                 (0, "tests passed"))
                matcher = RequiredOutputLines(["Verified", "Not reported"])
                code, output = remote.check(snapshot, "b" * 40, check, 10, 128, lambda: False,
                                            output_lines=matcher)
                self.assertEqual(code, 0)
                self.assertNotIn("Verified", output)
                self.assertEqual(matcher.observed, {"Verified"})
                with patch("factory.remote_verifier.available_memory", return_value=1024):
                    with self.assertRaises(CapacityWait):
                        remote.check(snapshot, "b" * 40, check, 10, 128, lambda: False)

                legacy_worker = True
                live = FactoryLive.__new__(FactoryLive)
                live.verify_checks = [check, {"name": "Lint"}]
                live.capacity = Capacity({"headroom_mib": 400, "pool_mib": 1000,
                                          "model_mib": 800, "verifier_mib": 400}, lambda: 1500)
                live.remote_verifier = remote
                task = {"key": "fixture"}
                with live.capacity.slot("model"):
                    with live.verification_slot(task, [check["name"]]) as worker:
                        self.assertEqual(worker, "oracle")
                        with self.assertRaisesRegex(CapacityWait, "lacks streamed output receipts"):
                            remote.check(snapshot, "b" * 40, check, 10, 128, lambda: False,
                                         output_lines=RequiredOutputLines(["Verified"]))
                    with self.assertRaises(CapacityWait), live.verification_slot(task, [check["name"]]):
                        self.fail("A required-output check returned to the incompatible Oracle worker")
                    with live.verification_slot(task, ["Lint"]) as worker:
                        self.assertEqual(worker, "oracle")
                        self.assertEqual(remote.check(snapshot, "b" * 40, check, 10, 128, lambda: False),
                                         (0, "tests passed"))
                with live.verification_slot(task, [check["name"]]) as worker:
                    self.assertEqual(worker, "local")

            with patch("factory.remote_verifier.capture", return_value=json.dumps(
                {"status": "finished", "commit": "c" * 40, "code": 0, "output": "stale"}
            )):
                with self.assertRaisesRegex(RuntimeError, "mismatched receipt"):
                    remote.check(snapshot, "b" * 40, check, 10, 128, lambda: False)
