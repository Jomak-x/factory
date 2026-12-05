import hashlib
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from fastapi.testclient import TestClient

from deploy.upstream import publish, receive_event, repair, stage, upkeep
from factory.app import make_app


ROOT = Path(__file__).resolve().parents[1]
BASE = "1" * 40
CHAT = "a" * 32
TOKEN = "factory-upstream-test-stage-token"


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.entry = {"id": "example", "label": "Example", "upstream": {"name": "example", "kind": "pypi"},
                      "mode": "text", "pins": [{"file": "requirements.txt", "pattern": r"^example==([\d.]+)$"}],
                      "check": "Run the Python tests."}
        self.result = {"id": "example", "status": "blocked", "current": "1.2.0", "candidate": "1.3.0"}

    def git(self, *args):
        return upkeep.run("git", *args, cwd=self.root).strip()

    def test_repository_inventory_matches_tracked_skill_registrations(self):
        upkeep.check_coverage(ROOT, upkeep.inventory(ROOT))

    def test_overlay_candidates_cannot_replace_the_upstream_lineage(self):
        candidate = '2' * 40
        entry = {'upstream': {'name': 'omnigent-ai/omnigent'}}
        with patch.object(upkeep, 'api') as compare:
            for status, merge_base, expected in [('ahead', BASE, 'candidate'), ('behind', candidate, 'current'),
                                                  ('diverged', '3' * 40, 'blocked')]:
                compare.return_value = {'status': status, 'merge_base_commit': {'sha': merge_base}}
                self.assertEqual(upkeep.overlay_lineage(entry, BASE, candidate)[0], expected)
            compare.assert_called_with(f'/repos/omnigent-ai/omnigent/compare/{BASE}...{candidate}?per_page=1')
            compare.return_value = {'status': 'ahead', 'merge_base_commit': {'sha': '3' * 40}}
            with self.assertRaisesRegex(ValueError, 'lineage'):
                upkeep.overlay_lineage(entry, BASE, candidate)

    def test_repair_verification_uses_the_proposed_revision_if_upstream_moved(self):
        entry = {'id': 'omnigent-host', 'label': 'Omnigent host', 'mode': 'overlay',
                 'upstream': {'name': 'omnigent-ai/omnigent'}}
        candidate = '2' * 40
        with (patch.object(upkeep, 'current', return_value=BASE),
              patch.object(upkeep, 'latest', return_value='3' * 40) as latest,
              patch.object(upkeep, 'inherited_skills', return_value=[]),
              patch.object(upkeep, 'overlay_lineage', return_value=('candidate', ''))):
            result, _ = upkeep.discover(self.root, entry, (BASE, candidate))
        latest.assert_not_called()
        self.assertEqual(result['candidate'], candidate)

    def test_unregistered_skill_and_unregistered_package_fail_coverage(self):
        self.git("init", "--quiet")
        skill = self.root / "agents/new/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("A new skill")
        data = {"components": [self.entry], "skills": [], "manifests": {"requirements.txt": ["example"]}}
        with self.assertRaisesRegex(ValueError, "agents/new/SKILL.md"):
            upkeep.check_coverage(self.root, data)
        data["skills"] = [{"file": "agents/new/SKILL.md", "used_by": []}]
        (self.root / "requirements.txt").write_text("example==1.2.0\nmissed-package==2.0.0\n")
        with self.assertRaisesRegex(ValueError, "missed-package"):
            upkeep.check_coverage(self.root, data)

    def test_finalize_recovers_patch_after_candidate_commit(self):
        self.git("init", "--quiet")
        requirements = self.root / "requirements.txt"
        requirements.write_text("example==1.2.0\n")
        self.git("add", "requirements.txt")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Base")
        base = self.git("rev-parse", "HEAD")
        report = self.root / "report.json"
        candidate = self.root / "updates.patch"
        upkeep.apply(self.root, self.entry, self.result, None)
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qam", "Verify")
        payload = {"schema": 1, "base": base, "deliver": True,
                   "entries": [{**self.result, "status": "prepared"}]}
        for passed, expected in ((False, "blocked"), (True, "passed")):
            upkeep.write_report(report, payload)
            upkeep.finalize(self.root, {"components": [self.entry]}, report, candidate, passed)
            self.assertEqual(json.loads(report.read_text())["entries"][0]["status"], expected)
            self.assertEqual(bool(candidate.read_bytes()), passed)
        self.assertIn("+example==1.3.0", candidate.read_text())

    def test_verified_repair_is_bound_to_pins_and_cannot_change_other_paths(self):
        self.git('init', '--quiet')
        overlay = self.root / 'integrations/omnigent/native/upstream.patch'
        overlay.parent.mkdir(parents=True)
        upstream_diff = 'diff --git a/{0} b/{0}\n--- a/{0}\n+++ b/{0}\n@@ -1 +1 @@\n-{1}\n+factory\n'
        original = upstream_diff.format('upstream.py', 'release 1')
        updated = upstream_diff.format('upstream.py', 'release 2')
        overlay.write_text(original)
        pin = self.root / 'omnigent.ref'
        old, new = '1' * 40, '2' * 40
        pin.write_text(f'{old}\n')

        def commit(message):
            self.git('add', '--', str(overlay.relative_to(self.root)), pin.name)
            self.git('-c', 'user.name=Test', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', message)
            return self.git('rev-parse', 'HEAD')

        base = commit('Base')
        marker = repair.metadata(base, old, new)
        overlay.write_text(updated)
        proposal = commit(marker)
        self.git('checkout', '--quiet', '--detach', base)
        entry = {'id': 'omnigent-host', 'mode': 'overlay',
                 'pins': [{'file': pin.name, 'pattern': r'^([0-9a-f]{40})$'}]}
        result = {'id': entry['id'], 'current': old, 'candidate': new}
        self.assertIsNone(repair.proposal(self.root, proposal, base, {**result, 'candidate': '3' * 40}))

        with patch.object(upkeep, 'check_overlay', side_effect=ValueError('Preflight failed')):
            self.assertFalse(repair.apply_proposal(self.root, proposal, base, entry, result, upkeep.apply))
        self.assertEqual(overlay.read_text(), original)
        self.assertEqual(pin.read_text(), f'{old}\n')

        with patch.object(upkeep, 'check_overlay'):
            self.assertTrue(repair.apply_proposal(self.root, proposal, base, entry, result, upkeep.apply))
        self.assertEqual(pin.read_text(), f'{new}\n')
        self.assertEqual(overlay.read_text(), updated)
        report = self.root / 'report.json'
        output = self.root / 'updates.patch'
        upkeep.write_report(report, {'base': base, 'entries': [{**result, 'status': 'prepared', 'repair': proposal}]})
        upkeep.finalize(self.root, {'components': [entry]}, report, output, True)
        self.assertIn('upstream.patch', output.read_text())

        self.git('checkout', '--quiet', '--detach', '-f', base)
        overlay.write_text(upstream_diff.format('unrelated.py', 'release 2'))
        other_files = commit(marker)
        with self.assertRaisesRegex(ValueError, 'files or modes'):
            repair.proposal(self.root, other_files, base, result)

    def test_vps_artifact_requires_exact_run_and_checksum(self):
        output = io.BytesIO()
        with ZipFile(output, "w") as archive:
            archive.writestr("report.json", json.dumps({"schema": 1, "base": BASE, "deliver": True,
                                                      "entries": [self.result]}))
            archive.writestr("updates.patch", b"verified bytes")
        bundle = output.getvalue()
        artifact = {"id": 19, "name": "factory-upstream-14-2", "expired": False, "size_in_bytes": len(bundle),
                    "digest": "sha256:" + hashlib.sha256(bundle).hexdigest(),
                    "workflow_run": {"id": 14, "head_branch": "main", "head_sha": BASE,
                                     "repository_id": 6, "head_repository_id": 6}}
        run = {"id": 14, "run_attempt": 2, "head_sha": BASE, "conclusion": "success"}

        def api(endpoint, output=None):
            if output is None:
                return {"artifacts": [artifact]}
            output.write(bundle)

        github = Mock(repo_id=6, api=Mock(side_effect=api))
        self.assertEqual(stage.load_artifact(github, run)["entries"], [self.result])
        verified_patch = self.root / 'updates.patch'
        stage.load_artifact(github, run, verified_patch)
        self.assertEqual(verified_patch.read_bytes(), b'verified bytes')
        artifact["digest"] = "sha256:" + "0" * 64
        with self.assertRaisesRegex(ValueError, "checksum"):
            stage.load_artifact(github, run)

    def test_private_events_only_wake_their_allowlisted_factory_service(self):
        repo = {'id': receive_event.REPOSITORY_ID}
        payload = {'action': 'completed', 'repository': repo,
                   'workflow': {'path': receive_event.WORKFLOW}, 'workflow_run': {
                       'status': 'completed', 'conclusion': 'success', 'head_sha': BASE,
                       'head_repository': repo, 'head_branch': receive_event.BRANCH, 'event': 'push',
                   }}
        self.assertEqual(receive_event.delivery_service(payload), 'factory-maintenance-inbox.service')
        payload['workflow_run']['conclusion'] = 'failure'
        self.assertIsNone(receive_event.delivery_service(payload))
        payload['workflow'] = {'path': receive_event.MAINTENANCE}
        payload['workflow_run'].update(head_branch='main', event='schedule')
        self.assertEqual(receive_event.delivery_service(payload), 'factory-upstream-repair.service')
        payload['workflow_run']['head_repository'] = {'id': 7}
        self.assertIsNone(receive_event.delivery_service(payload))

    def test_plan_is_staging_only_and_deterministic(self):
        first = stage.plan_for(self.entry, self.result, CHAT, BASE)
        newer_base = stage.plan_for(self.entry, self.result, CHAT, "2" * 40)
        self.assertEqual(first["request_id"], newer_base["request_id"])
        self.assertEqual(first["mode"], "pr")
        self.assertEqual(first["source_session"], CHAT)
        self.assertEqual(first["expected_base"], BASE)
        self.assertEqual(len(first["tasks"]), 1)
        self.assertIn("1.3.0", first["goal"])
        self.assertIn("requirements.txt", first["tasks"][0]["description"])

    def test_native_stage_requires_the_expected_base_and_retries_one_draft(self):
        with patch.dict(os.environ, {"FACTORY_UPSTREAM_STAGE_TOKEN": TOKEN,
                                     "FACTORY_UPSTREAM_SOURCE_SESSION": CHAT}):
            app = make_app(self.root, worker=False)
        headers = {"Authorization": f"Bearer {TOKEN}"}
        with TestClient(app) as client:
            service = app.state.service
            receipt = service.repository_receipt(refresh=True)
            payload = {"title": "Maintenance fixture", "goal": "Update the verified example.",
                       "source_session": CHAT, "mode": "pr", "request_id": "a" * 40,
                       "expected_base": "0" * 40,
                       "tasks": [{"key": "totals", "title": "Totals", "description": "Use the fixture."}]}
            self.assertEqual(client.post("/api/stage", json=payload, headers=headers).status_code, 409)
            payload["expected_base"] = receipt["base_sha"]
            self.assertEqual(client.post("/api/stage", json={**payload, "source_session": "b" * 32},
                                         headers=headers).status_code, 403)
            self.assertEqual(client.post("/api/stage", json={**payload, "mode": "auto"},
                                         headers=headers).status_code, 403)
            first = client.post("/api/stage", json=payload, headers=headers)
            retry = client.post("/api/stage", json=payload, headers=headers)
            self.assertEqual(first.status_code, 201, first.text)
            self.assertEqual(first.json(), retry.json())
            drafts = client.get("/api/state").json()["projects"]
            self.assertEqual(len(drafts), 1)
            self.assertEqual(drafts[0]["status"], "planning")
            self.assertIsNone(drafts[0]["tasks"][0]["run"])

    def test_summary_uses_registry_labels_and_ignores_upstream_prose(self):
        entry = {**self.result, "label": "not trusted", "detail": "<script>sth</script>"}
        report = {"schema": 1, "base": BASE, "deliver": True, "entries": [entry]}
        inventory = {"example": self.entry}
        results = publish.report_data(report, inventory)
        summary = publish.summary(report, results, inventory)
        self.assertIn("| Example |", summary)
        self.assertNotIn("<script>", summary)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            publish.report_data({**report, "entries": [entry, entry]}, inventory)

    def test_compare_recognizes_unchanged_inputs_across_main_updates(self):
        head = "2" * 40
        api = Mock(return_value={"status": "ahead", "merge_base_commit": {"sha": BASE},
                                 "files": [{"filename": "factory/chat.py"},
                                           {"filename": "docs/new.md", "previous_filename": "docs/old.md"}]})
        changed = publish.changes_between(api, BASE, head)
        self.assertEqual(changed, {"factory/chat.py", "docs/new.md", "docs/old.md"})
        self.assertFalse(changed & publish.input_paths(self.entry))
        api.return_value["files"].append({"filename": "requirements.txt"})
        self.assertTrue(publish.changes_between(api, BASE, head) & publish.input_paths(self.entry))
        api.return_value["status"] = "diverged"
        with self.assertRaisesRegex(ValueError, "fresh maintenance check"):
            publish.changes_between(api, BASE, head)


if __name__ == "__main__":
    unittest.main()
