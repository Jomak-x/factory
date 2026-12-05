"""Exercise the managed Pi launch without a Docker daemon or paid account."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pydantic import ValidationError


HOST = "a" * 32
OMNIGENT_TOKEN = "synthetic-omnigent-host-token"
NEON_GRANT = {
    "model": "fixture-model",
    "worker_origin": "http://10.213.84.3:8783",
    "key": "synthetic-single-use-model-token",
    "context_tokens": 4096,
    "output_tokens": 256,
}


class FactoryDockerProviderTests(unittest.TestCase):
    def setUp(self):
        try:
            from omnigent.community.sandbox.factorydocker import FactoryDockerLauncher, ProviderConfig
        except ImportError:
            self.skipTest("Matching Omnigent provider API is unavailable")
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config = ProviderConfig(
            spool=Path(temporary.name).resolve(), worker_image="sha256:" + "a" * 64,
            worker_network="factory-fixture", worker_user="1000:1000",
            owner="test-owner", worker_server_url="http://omnigent:6767",
            neon_pi={"image": "sha256:" + "b" * 64, "network": "factory-neon-private",
                     "server_url": "http://private-relay:6767", "gateway": NEON_GRANT["worker_origin"]},
        )
        self.launcher = FactoryDockerLauncher(config=self.config)
        self.launcher.bind_owner(self.config.owner)

    def staged_job(self, grant=None, *, read_only=False):
        job = self.launcher.control.create(HOST, time.time() + 60, neon=grant, read_only=read_only)
        (job / "snapshot").mkdir()
        return job

    def start(self):
        return self.launcher.start_host(
            "unused-reservation", token=OMNIGENT_TOKEN, host_id=HOST,
            host_name="managed-aaaaaaaa", server_url="https://ignored.example",
        )

    def test_neon_launch_claims_before_writing_isolated_single_model_config(self):
        job = self.staged_job({**NEON_GRANT, "gateway_retries_429": True}, read_only=True)
        control = self.launcher.control

        def require_claim(network, gateway):
            self.assertEqual(network, self.config.neon_pi.network)
            self.assertEqual(gateway, NEON_GRANT["worker_origin"])
            self.assertEqual(control.state(job)["state"], "claimed")

        with patch.object(control, "check_account_network", side_effect=require_claim), patch.object(
            control, "call", return_value=SimpleNamespace(returncode=0)
        ) as docker:
            self.assertEqual(self.start(), "/workspace")
            with self.assertRaisesRegex(RuntimeError, "already claimed"):
                self.start()
        docker.assert_called_once()
        args, options = docker.call_args
        self.assertIn(self.config.neon_pi.image, args)
        self.assertIn(self.config.neon_pi.server_url, args)
        self.assertEqual(args[args.index("--network") + 1], self.config.neon_pi.network)
        self.assertIn(f"type=bind,src={job / 'snapshot'},dst=/workspace,readonly", args)
        self.assertIn(f"type=bind,src={job / 'pi-models.json'},dst=/run/factory-pi-models.json,readonly", args)
        self.assertIn('/opt/factory-pi/extensions/factory-delegate.mjs', " ".join(args))
        self.assertIn('$HOME/.pi/agent/extensions/factory-delegate.js', " ".join(args))
        self.assertNotIn(NEON_GRANT["key"], " ".join(args))
        self.assertEqual(options["extra_env"], {"OMNIGENT_HOST_TOKEN": OMNIGENT_TOKEN})
        provider = json.loads((job / "pi-models.json").read_text())["providers"]["neon"]
        self.assertEqual(provider["apiKey"], NEON_GRANT["key"])
        self.assertEqual(provider["baseUrl"], NEON_GRANT["worker_origin"] + "/v1")
        self.assertEqual([model["id"] for model in provider["models"]], [NEON_GRANT["model"]])
        self.assertEqual(json.loads((job / "pi-settings.json").read_text())["retry"], {"enabled": False})

    def test_legacy_neon_binding_preserves_pi_retry_settings(self):
        job = self.staged_job(NEON_GRANT)
        with patch.object(self.launcher.control, "check_account_network"), patch.object(
            self.launcher.control, "call", return_value=SimpleNamespace(returncode=0)
        ):
            self.start()
        self.assertNotIn("retry", json.loads((job / "pi-settings.json").read_text()))

    def test_neon_binding_rejects_a_malformed_retry_capability(self):
        with self.assertRaisesRegex(ValueError, "retry capability"):
            self.staged_job({**NEON_GRANT, "gateway_retries_429": "true"})

    def test_neon_grant_cannot_target_a_different_gateway(self):
        job = self.staged_job({**NEON_GRANT, "worker_origin": "http://10.213.84.4:8783"})
        with patch.object(self.launcher.control, "call") as docker:
            with self.assertRaisesRegex(RuntimeError, "approved Neon gateway"):
                self.start()
        docker.assert_not_called()
        self.assertFalse((job / "pi-models.json").exists())

    def test_ordinary_worker_keeps_its_configured_image_and_network(self):
        job = self.staged_job()
        with patch.object(self.launcher.control, "call", return_value=SimpleNamespace(returncode=0)) as docker:
            self.assertEqual(self.start(), "/workspace")
        args, _ = docker.call_args
        self.assertIn(self.config.worker_image, args)
        self.assertIn(self.config.worker_server_url, args)
        self.assertEqual(args[args.index("--network") + 1], self.config.worker_network)
        self.assertFalse((job / "pi-models.json").exists())
        self.assertFalse((job / "pi-settings.json").exists())

    def test_neon_worker_requires_a_separate_network(self):
        config = self.config.model_dump()
        config["neon_pi"]["network"] = config["worker_network"]
        with self.assertRaisesRegex(ValidationError, "dedicated private network"):
            type(self.config).model_validate(config)
