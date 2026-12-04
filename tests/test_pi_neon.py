import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from deploy.omnigent import pi_neon


BASE = "https://br-test-api.ai.test.aws.neon.tech"


def catalog_model(name, lab, *, operation="chat"):
    return {
        "name": name,
        "lab": lab,
        "type": operation,
        "released": True,
        "reasoning": True,
        "modalities": {"input": ["text", "image", "pdf"], "output": ["text"]},
        "cost": {"input": 0.1, "output": 0.5, "cache_read": 0.01},
        "limit": {"context": 200_000, "output": 64_000},
    }


class PiNeonTests(unittest.TestCase):
    def test_catalog_selects_supported_chat_entries_and_uses_each_native_api(self):
        public = {
            "claude-haiku-5-5": catalog_model("Haiku", "anthropic"),
            "gpt-5-3-codex": catalog_model("Codex", "openai"),
            "gemini-3-7-flash": catalog_model("Gemini", "google"),
            "gpt-oss-20b": catalog_model("GPT OSS", "openai"),
            "embedding": catalog_model("Embedding", "qwen", operation="embedding"),
            "decision": catalog_model("Decision", "typesafe-ai", operation="decision"),
        }
        live = [{"id": model, "enabled": True} for model in public] + [{"id": "unavailable", "enabled": False}]
        rows, excluded = pi_neon.chat_models(live, public, BASE)
        models = {row["id"]: row for row in rows}
        self.assertEqual(excluded, {"embedding": 1, "decision": 1, "unavailable": 1})
        self.assertEqual(models["claude-haiku-5-5"]["baseUrl"], BASE + "/anthropic")
        self.assertTrue(models["claude-haiku-5-5"]["compat"]["forceAdaptiveThinking"])
        self.assertEqual(models["gpt-5-3-codex"]["api"], "openai-responses")
        self.assertEqual(models["gpt-5-3-codex"]["baseUrl"], BASE + "/openai/v1")
        self.assertEqual(models["gemini-3-7-flash"]["api"], "google-generative-ai")
        self.assertEqual(models["gemini-3-7-flash"]["baseUrl"], BASE + "/gemini/v1beta")
        self.assertFalse(models["gpt-oss-20b"]["compat"]["supportsDeveloperRole"])
        self.assertEqual(models["gpt-oss-20b"]["input"], ["text", "image"])

    def test_sync_uses_token_only_for_branch_metadata_and_retains_existing_providers(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            host = pi_neon.Host(home, home, home, home, home, "1.3.0")
            token = "nt_live_" + "a" * 24
            for name, value in (("gateway.token", token), ("gateway.url", BASE)):
                (home / name).write_text(value)
                (home / name).chmod(0o600)
            models = [{"id": "gpt-6-luna", "enabled": True}]
            catalog = {"gpt-6-luna": catalog_model("GPT-6 Luna", "openai")}
            authenticated = Mock()
            authenticated.__enter__ = Mock(return_value=authenticated)
            authenticated.__exit__ = Mock(return_value=False)
            authenticated.read.return_value = json.dumps({"data": models})
            public = Mock()
            public.__enter__ = Mock(return_value=public)
            public.__exit__ = Mock(return_value=False)
            public.read.return_value = json.dumps({"neon": {"models": catalog}})
            opener = Mock()
            opener.open.side_effect = [authenticated, public]
            with patch.object(pi_neon, "build_opener", return_value=opener):
                provider = pi_neon.fetch_provider(host)
            request, public_url = [call.args[0] for call in opener.open.call_args_list]
            self.assertEqual(request.full_url, BASE + "/v1/models")
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(request.get_header("Authorization"), "Bearer " + token)
            self.assertEqual(public_url, "https://neon.com/models.json")
            host.pi_dir.mkdir(parents=True)
            path = host.pi_dir / "models.json"
            path.write_text(json.dumps({"providers": {"other": {"apiKey": "$OTHER"}}}))
            pi_neon.write_catalog(host, provider)
            self.assertNotIn(token, path.read_text())
            self.assertEqual(json.loads(path.read_text())["providers"]["other"], {"apiKey": "$OTHER"})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_sandbox_mounts_only_workspace_and_pi_state_writable(self):
        home = Path("/home/fixture")
        workspace = home / "project"
        state = home / "omnigent/pi-native/session"
        config = state / "neon-pi-config"
        host = pi_neon.Host(home, home / "node", home / "neon", home / "config", home / "omnigent", "1.3.0")
        argv = pi_neon.sandbox_command(host, workspace, state, config, ["--model", "neon/gpt-6-luna"])
        writable = [argv[index + 1] for index, arg in enumerate(argv) if arg == "--bind"]
        readonly = [argv[index + 1] for index, arg in enumerate(argv) if arg == "--ro-bind"]
        self.assertEqual(writable, [str(workspace), str(state)])
        self.assertIn(str(host.token_file), readonly)
        self.assertIn(str(config / "models.json"), readonly)
        self.assertEqual(argv[-3:], [str(host.cli), "--model", "neon/gpt-6-luna"])
