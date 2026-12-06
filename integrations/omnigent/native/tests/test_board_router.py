"""Exercise the bridge boundary and the actual Factory controller."""
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from factory.app import make_app
from factory.gitops import git
from omnigent_factory_board.routes import Settings, create_board_router


ORIGIN = "https://operator.example"
RUNNER_ORIGIN = "omnigent://internal"
PASSWORD = "test-only-long-factory-password"
OWNER = "board-owner"


class AuthFixture:
    def get_user_id(self, request):
        return request.cookies.get("actor")


class RouterTests(unittest.TestCase):
    def setUp(self):
        self.data = tempfile.TemporaryDirectory()
        self.addCleanup(self.data.cleanup)
        self.settings = Settings(OWNER, ORIGIN, "http://127.0.0.1:3700", "factory", PASSWORD)
        with patch.dict("os.environ", {"FACTORY_PASSWORD": PASSWORD}):
            self.factory = make_app(root=self.data.name, config={}, worker=False)
        controller = TestClient(self.factory)
        self.enterContext(controller)
        self.owned_chats = {"conv_first", "d" * 32}
        self.client = self.bridge_client(httpx.ASGITransport(app=self.factory))
        self.headers = {"Origin": ORIGIN, "X-Omnigent-Factory-Board": "1"}
        self.client.cookies.set("actor", OWNER)

    def bridge_client(self, transport, **options):
        bridge = FastAPI()
        bridge.include_router(create_board_router(
            self.settings, AuthFixture(), transport=transport,
            owns_chat=lambda actor, chat: actor == OWNER and chat in self.owned_chats,
            owns_orbit=lambda actor, chat: actor == OWNER and chat == "conv_first",
            runner_origin=RUNNER_ORIGIN,
            **options,
        ), prefix="/v1")
        return self.enterContext(TestClient(bridge))

    def call(self, operation, **fields):
        return self.client.post(
            "/v1/extensions/factory-board", headers=self.headers, json={"operation": operation, **fields}
        )

    def board_action(self, action, *, chat="conv_first", headers=None, **fields):
        return self.client.post(
            f"/v1/extensions/factory-chat/{chat}/board",
            headers={"Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1", **(headers or {})},
            json={"action": action, **fields},
        )

    def test_included_review_resume_uses_the_account_readiness_timeout(self):
        def response(request):
            self.assertEqual(request.extensions["timeout"]["read"], 150)
            self.assertEqual(request.url.path, "/api/factory-chat/conv_first")
            return httpx.Response(200, json={"projects": []})

        client = self.bridge_client(httpx.MockTransport(response))
        client.cookies.set("actor", OWNER)
        response = client.post("/v1/extensions/factory-chat/conv_first",
                               headers={"Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1"},
                               json={"action": "account_resume_review"})
        self.assertEqual(response.status_code, 200)

    def test_learning_requires_an_owned_orbit_and_draft_tool_cannot_save_lessons(self):
        path = "/v1/extensions/factory-chat/conv_first"
        browser = {"Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1"}
        runner = {"Origin": RUNNER_ORIGIN, "X-Omnigent-Factory-Orbit": "1"}
        save = {"action": "save_learning", "lesson_name": "check-the-base", "learning_note": "Reproduce on main first."}
        self.assertEqual(self.client.post(path, headers={**browser, "Origin": RUNNER_ORIGIN}, json=save).status_code, 403)
        self.assertEqual(self.client.post(path.replace("conv_first", "d" * 32), headers=browser, json=save).status_code, 404)
        self.assertEqual(self.client.post(
            "/v1/extensions/factory-orbit/conv_first/draft", headers=runner, json=save,
        ).status_code, 422)
        self.assertEqual(self.client.post(path, headers=browser, json={
            "action": "collect_learning", "pr_number": True,
        }).status_code, 422)
        self.assertEqual(self.call("getPolicies").json()["global"]["settings"], {})

    def test_orbit_stages_feedback_without_approving_it(self):
        svc = self.factory.state.service
        base = git(svc.repo, "rev-parse", "HEAD")
        svc.live = SimpleNamespace(
            repository="example/orders", base_branch="main", verifier_image="fixture",
            verify_checks=[{"name": "Regression", "command": ["/fixture/check"]}],
            prepare=lambda: base,
        )
        path = "/v1/extensions/factory-orbit/conv_first/draft"
        runner = {"Origin": RUNNER_ORIGIN, "X-Omnigent-Factory-Orbit": "1"}
        draft = {
            "request_id": "b15faefa48f74424bdcd583dbe62b678",
            "learning": {"note": "Reproduce the keyboard focus issue.", "write_paths": ["ui", "tests"]},
        }
        staged = self.client.post(path, headers=runner, json=draft)
        self.assertEqual(staged.status_code, 200, staged.text)
        self.assertEqual(staged.json()["state"], "planning")
        self.assertEqual(self.client.post(path, headers=runner, json=draft).json(), staged.json())
        self.assertEqual(self.client.post(path, headers=runner, json={**draft, "mayhem": True}).status_code, 422)
        with svc.connect() as db:
            project = svc.row(db, "projects", staged.json()["id"])
            self.assertIsNone(project["approved_revision"])
            self.assertEqual(project["tasks"][0]["write_paths"], ["ui", "tests"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0)

    def test_only_owner_learning_can_import_and_use_earlier_feedback(self):
        svc = self.factory.state.service
        head, earlier, digest = "a" * 40, "b" * 40, "c" * 64
        feedback = Mock(return_value={
            "number": 7, "commit": head, "url": "https://github.com/example/orders/pull/7", "truncated": False,
            "items": [{"id": "review:15", "digest": digest, "commit": earlier, "historical": True,
                       "source": "coderabbit", "text": "Untrusted review prose"}],
        })
        svc.live = SimpleNamespace(repository="example/orders", base_branch="main", verifier_image="fixture",
                                   verify_checks=[], review_feedback=feedback)
        path = "/v1/extensions/factory-chat/conv_first"
        browser = {"Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1"}
        runner = {"Origin": RUNNER_ORIGIN, "X-Omnigent-Factory-Orbit": "1"}
        collect = {"action": "collect_learning", "pr_number": 7, "retrospective": True}
        source = {"pr_number": 7, "commit": earlier, "feedback_id": "review:15",
                  "feedback_digest": digest, "retrospective": True}
        note = "Verify the reported behavior on the pinned base."
        self.assertEqual(self.client.post(path, headers={**browser, "Origin": RUNNER_ORIGIN}, json=collect).status_code, 403)
        self.assertEqual(self.client.post(path.replace("conv_first", "d" * 32),
                                          headers=browser, json=collect).status_code, 404)
        self.assertEqual(self.client.post(
            "/v1/extensions/factory-orbit/conv_first/draft", headers=runner,
            json={"request_id": "1234567890abcdef", "learning": {"note": note, "write_paths": ["factory"], "source": source}},
        ).status_code, 422)
        feedback.assert_not_called()

        imported = self.client.post(path, headers=browser, json=collect)
        self.assertEqual(imported.status_code, 200, imported.text)
        self.assertEqual(imported.json()["learning_feedback"], feedback.return_value)
        feedback.assert_called_once_with(7, expected_commit=None, retrospective=True)
        saved = self.client.post(path, headers=browser, json={
            "action": "save_learning", "lesson_name": "regression-on-base", "learning_note": note,
            "learning_source": source,
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        feedback.assert_called_with(7, expected_commit=earlier, retrospective=True)
        skill = svc.policy_skill(saved.json()["lesson_receipt"]["id"])
        self.assertEqual(skill["instructions"], note)
        self.assertNotIn("Untrusted review prose", skill["content"])

    def test_saved_owner_lesson_reaches_workers_only_after_policy_selection_and_approval(self):
        path = "/v1/extensions/factory-chat/conv_first"
        headers = {"Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1"}

        def chat(action, **fields):
            response = self.client.post(path, headers=headers, json={"action": action, **fields})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        lesson = "Reproduce the failing behavior on the approved base before editing."
        saved = chat("save_learning", lesson_name="reproduce-on-base", learning_note=lesson)["lesson_receipt"]
        catalog = self.call("getPolicies").json()
        self.assertEqual(catalog["global"]["settings"], {})
        self.assertIn(saved["id"], catalog["skills"])
        settings = {"scope": "global", "revision": catalog["global"]["revision"], "settings": {"skills": [saved["id"]]}}
        self.assertEqual(self.call("savePolicy", body=settings).status_code, 200)
        staged = chat("stage", plan={"title": "Totals", "goal": "Fix empty orders", "mode": "pr"})["draft_receipt"]
        project = chat("send", project_id=staged["id"], revision=staged["revision"])["projects"][0]
        self.assertEqual(project["approved_revision"], staged["revision"])
        svc = self.factory.state.service
        with svc.connect() as db:
            approved = svc.row(db, "projects", staged["id"])
        instructions, selected = svc.worker_instructions(approved, "builder")
        self.assertIn(lesson, instructions)
        self.assertIn(saved["name"], {skill["name"] for skill in selected})

    def test_mayhem_start_requires_the_owner_and_the_agreed_chat_revision(self):
        path = "/v1/extensions/factory-chat/conv_first"
        chat_headers = {"Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1"}
        tool_headers = {"Origin": RUNNER_ORIGIN, "X-Omnigent-Factory-Orbit": "1"}
        draft_path = "/v1/extensions/factory-orbit/conv_first/draft"
        plan = {"title": "Order milestones", "goal": "Handle totals then tags", "tasks": [
            {"key": "totals", "title": "Totals", "description": "Handle missing totals"},
            {"key": "tags", "title": "Tags", "description": "Handle tags", "depends": ["totals"]},
        ]}

        def action(kind, **fields):
            return self.client.post(path, headers=chat_headers, json={"action": kind, **fields})

        def stage(**fields):
            return self.client.post(draft_path, headers=tool_headers, json={"mayhem": True, "plan": plan, **fields})

        self.assertEqual(stage().status_code, 409)
        self.assertTrue(action("orbit_mode", mode="mayhem").json()["mayhem_enabled"])
        draft = stage().json()
        updated = stage(project_id=draft["id"], revision=draft["revision"]).json()
        start = {"project_id": draft["id"], "revision": updated["revision"]}
        self.assertEqual(action("start_mayhem", **{**start, "revision": draft["revision"]}).status_code, 409)
        self.assertEqual(self.client.post(draft_path, headers=tool_headers,
                                          json={"action": "start_mayhem", **start}).status_code, 422)
        self.client.cookies.set("actor", "second-user")
        self.assertEqual(action("start_mayhem", **start).status_code, 403)
        self.client.cookies.set("actor", OWNER)
        self.assertEqual(self.client.post(path.replace("conv_first", "d" * 32), headers=chat_headers,
                                          json={"action": "start_mayhem", **start}).status_code, 404)
        self.assertEqual(action("send", **start).status_code, 409)
        self.assertTrue(all(task["run"] is None for task in action("state").json()["projects"][0]["tasks"]))
        approved = action("start_mayhem", **start)
        self.assertTrue(approved.is_success, approved.text)
        self.assertEqual(approved.json()["projects"][0]["approved_revision"], updated["revision"])

        svc = self.factory.state.service
        for _ in range(20):
            if not svc.step():
                break
        root, child = [task["run"] for task in action("state").json()["projects"][0]["tasks"]]
        self.assertEqual((root["state"], child["state"]), ("draft", "queued"))
        svc.run_action(root["id"], "merge")
        self.assertTrue(svc.step())
        self.assertEqual(action("state").json()["projects"][0]["tasks"][1]["run"]["state"], "build")
        exited = action("orbit_mode", mode="control").json()
        self.assertFalse(exited["mayhem_enabled"])
        self.assertEqual(exited["projects"][0]["tasks"][1]["run"]["state"], "cancelled")
        self.assertFalse(svc.step())

    def test_authority_and_origin_gates(self):
        self.client.cookies.clear()
        self.assertEqual(self.call("state").status_code, 401)
        self.client.cookies.set("actor", "second-user")
        self.assertEqual(self.call("state").status_code, 403)
        self.client.cookies.set("actor", OWNER)
        self.headers["Origin"] = "https://untrusted.example"
        self.assertEqual(self.call("state").status_code, 403)
        self.headers = {"Origin": ORIGIN}
        self.assertEqual(self.call("state").status_code, 403)

    def test_credit_setting_is_owner_only_and_requires_deployment_support(self):
        self.assertFalse(self.call("getCodexCreditSetting").json()["available"])
        self.assertEqual(self.call("saveCodexCreditSetting", body={"enabled": True}).status_code, 409)
        accounts = self.factory.state.service.accounts
        accounts.routes["codex"] = SimpleNamespace(
            broker=SimpleNamespace(allow_prepaid_credits=True),
        )
        accounts.broker_catalog_snapshot = lambda route: {"label": "Send off Codex", "credit_balance": "2500",
                                                          "limits": [{"used_percent": 83, "resets_at": 2000000010}]}
        self.assertTrue(self.call("getCodexCreditSetting").json()["enabled"])
        account, = self.call("getCodexCreditSetting").json()["accounts"]
        self.assertEqual(account["credit_balance"], "2500")
        self.assertEqual(account["limits"][0]["resets_at"], 2000000010)
        self.assertEqual(self.call("saveCodexCreditSetting", body={"enabled": "false"}).status_code, 422)
        self.client.cookies.set("actor", "second-user")
        self.assertEqual(self.call("saveCodexCreditSetting", body={"enabled": False}).status_code, 403)
        self.client.cookies.set("actor", OWNER)
        self.assertFalse(self.call("saveCodexCreditSetting", body={"enabled": False}).json()["enabled"])
        self.assertFalse(self.call("getCodexCreditSetting").json()["enabled"])

    def test_only_fixed_operations(self):
        self.assertEqual(self.call("state", path="/api/stage").status_code, 422)
        self.assertEqual(self.call("stage").status_code, 422)
        self.assertEqual(self.call("getRun", id="0123456789ab/../../stage").status_code, 422)
        self.assertEqual(self.call("state", body={"url": "http://example.com"}).status_code, 422)
        self.assertEqual(self.call("state", id="0123456789ab").status_code, 422)
        reply = self.client.post(
            "/v1/extensions/factory-board",
            headers={**self.headers, "Content-Type": "application/json"},
            content=b"x" * (64 * 1024 + 1),
        )
        self.assertEqual(reply.status_code, 413)

    def test_skill_library_requires_the_owner_and_keeps_native_project_choices(self):
        self.client = self.bridge_client(httpx.ASGITransport(app=self.factory),
                                         list_projects=lambda actor: [{"id": "orders", "name": "Orders"}])
        body = {"name": "ui-review", "description": "Review the changed view.", "roles": ["reviewer"],
                "instructions": "Verify the changed controls and accessible labels."}
        self.client.cookies.set("actor", "second-user")
        self.assertEqual(self.call("registerPolicySkill", body=body).status_code, 403)
        self.client.cookies.set("actor", OWNER)
        added = self.call("registerPolicySkill", body=body)
        self.assertEqual(added.status_code, 201, added.text)
        self.assertEqual(added.json()["native_projects"], [{"id": "orders", "name": "Orders"}])
        skill_id = added.json()["skill_id"]
        self.assertNotIn("content", added.json()["skills"][skill_id])
        self.assertIn(body["instructions"], self.call("getPolicySkill", body={"id": skill_id}).json()["content"])
        self.client.cookies.clear()
        self.assertEqual(self.call("getPolicySkill", body={"id": skill_id}).status_code, 401)

    def test_native_policy_uses_the_server_project_and_rejects_foreign_settings(self):
        self.client = self.bridge_client(
            httpx.ASGITransport(app=self.factory),
            chat_project=lambda chat: "owned-project" if chat == "conv_first" else None,
            list_projects=lambda actor: [{"id": "owned-project", "name": "Orders"}],
        )
        self.client.cookies.set("actor", OWNER)
        body = {"revision": 0, "settings": {"max_minutes": 12}}
        reply = self.call("savePolicy", body={**body, "scope": "native:foreign-project"})
        self.assertEqual(reply.status_code, 404, reply.text)
        reply = self.call("savePolicy", body={**body, "scope": "native:owned-project"})
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.json()["native_projects"], [{"id": "owned-project", "name": "Orders"}])
        reply = self.client.post("/v1/extensions/factory-chat/conv_first", headers={
            "Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1",
            "X-Factory-Policy-Scope": "native:foreign-project",
        }, json={"action": "stage", "plan": {"title": "Totals", "goal": "Fix totals", "mode": "pr"}})
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.json()["projects"][0]["max_minutes"], 12)

    def test_no_redirect_or_error_secret(self):
        seen = []

        def response(request):
            seen.append(str(request.url))
            return httpx.Response(307, headers={"Location": "http://example.com/private"})

        self.client = self.bridge_client(httpx.MockTransport(response))
        self.client.cookies.set("actor", OWNER)
        reply = self.call("state")
        self.assertEqual(reply.status_code, 502)
        self.assertEqual(seen, ["http://127.0.0.1:3700/api/state"])
        self.assertNotIn(PASSWORD, reply.text)

    def test_real_controller_plan_approval_and_review(self):
        reply = self.call("createProject", body={
            "title": "Publish through native board", "goal": "Fix orders", "mode": "pr"
        })
        self.assertEqual(reply.status_code, 201, reply.text)
        project = reply.json()
        state = self.call("state").json()
        self.assertEqual(state["projects"][0]["status"], "planning")
        approval = self.call("projectAction", id=project["id"], body={"action": "approve", "revision": 1})
        self.assertEqual(approval.status_code, 200, approval.text)

        for _ in range(100):
            if not self.factory.state.service.step():
                break
        run = self.call("state").json()["projects"][0]["tasks"][0]["run"]
        self.assertEqual(run["state"], "draft")
        detail = self.call("getRun", id=run["id"]).json()
        self.assertEqual(sum(event["kind"] == "challenge" for event in detail["events"]), 2)
        self.assertEqual(self.call("getDraft", id=run["id"]).json()["commit"], run["candidate_sha"])
        self.assertTrue(self.call("metrics").json()["checks"]["receipts"])

    def test_publication_retry_passes_exact_identity_through_the_owned_chat(self):
        native_project = "owned-project"
        self.client = self.bridge_client(httpx.ASGITransport(app=self.factory),
                                         chat_project=lambda _: native_project)
        self.client.cookies.set("actor", OWNER)
        headers = {"Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1"}
        path = "/v1/extensions/factory-chat/conv_first"

        def post(body, *, target=path, extra_headers=None):
            return self.client.post(target, headers={**headers, **(extra_headers or {})}, json=body)

        staged = post({"action": "stage", "plan": {
            "title": "Fix order totals", "goal": "Preserve non-empty totals", "mode": "pr",
        }})
        self.assertEqual(staged.status_code, 200, staged.text)
        project, = staged.json()["projects"]
        sent = post({"action": "send", "project_id": project["id"], "revision": project["revision"]})
        self.assertEqual(sent.status_code, 200, sent.text)
        run = sent.json()["projects"][0]["tasks"][0]["run"]
        self.assertNotIn("retry_publication", run)
        service = self.factory.state.service
        service.live = SimpleNamespace(repository="example/orders", base_branch="main", verifier_image="fixture",
                                       verify_checks=[])
        candidate = "a" * 40
        with service.connect(True) as db:
            db.execute("UPDATE runs SET state='publish',candidate_sha=? WHERE id=?", (candidate, run["id"]))
            pending = service.row(db, "runs", run["id"])
        branch = f"factory/{project['id']}/{pending['task_key']}"
        self.assertTrue(service.block_publication_recovery(pending, branch, reason="lookup_unavailable"))
        checkpoint = {"attempt": run["attempt"], "candidate_sha": candidate}
        state = post({"action": "state"})
        self.assertEqual(state.status_code, 200, state.text)
        self.assertEqual(state.json()["projects"][0]["tasks"][0]["run"]["retry_publication"], checkpoint)
        body = {"action": "retry_publication", "project_id": project["id"], "run_id": run["id"],
                **checkpoint}
        with (patch.object(service, "stage_approval_change", return_value=None),
              patch.object(service, "recover_publication", return_value=True) as lookup):
            self.assertEqual(post(body, extra_headers={"Origin": RUNNER_ORIGIN}).status_code, 403)
            other_chat = "/v1/extensions/factory-chat/" + "d" * 32
            self.assertEqual(post(body, target=other_chat).status_code, 404)
            self.assertEqual(post({**body, "candidate_sha": None}).status_code, 422)
            self.assertEqual(post({**body, "attempt": None}).status_code, 422)
            self.assertEqual(post({**body, "candidate_sha": "b" * 40}).status_code, 409)
            self.assertEqual(post({**body, "attempt": run["attempt"] + 1}).status_code, 409)
            native_project = "moved-project"
            self.assertEqual(post(body, extra_headers={"X-Factory-Policy-Scope": "native:owned-project"}).status_code, 409)
            lookup.assert_not_called()
            native_project = "owned-project"
            result = post(body)
            self.assertEqual(result.status_code, 200, result.text)
            lookup.assert_called_once()
            selected = lookup.call_args.args[0]
            self.assertEqual((selected["id"], selected["attempt"], selected["candidate_sha"]),
                             (run["id"], run["attempt"], candidate))
            self.assertEqual(lookup.call_args.kwargs, {"recovery": "retry"})

    def test_native_chat_pins_revision_and_returns_exact_commit(self):
        headers = {"Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1"}
        first = "/v1/extensions/factory-chat/conv_first"
        second = "/v1/extensions/factory-chat/" + "d" * 32

        def submit(path, **fields):
            response = self.client.post(path, headers=headers, json=fields)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        self.assertEqual(self.client.post(first, headers=self.headers, json={"action": "state"}).status_code, 403)
        self.assertEqual(self.client.post(
            "/v1/extensions/factory-chat/conv_nonowner", headers=headers, json={"action": "state"}
        ).status_code, 404)
        plan = {"title": "Fix order totals", "goal": "Preserve non-empty totals", "mode": "pr"}
        request_id = "412bc98df02a424cadcf9a7549786ff6"
        staged = submit(first, action="stage", plan=plan, request_id=request_id)["projects"][0]
        self.assertEqual(submit(first, action="stage", plan=plan, request_id=request_id)["projects"], [staged])
        conflicting_request = self.client.post(first, headers=headers, json={
            "action": "stage", "plan": {**plan, "goal": "Different scope"}, "request_id": request_id,
        })
        self.assertEqual(conflicting_request.status_code, 409, conflicting_request.text)
        self.assertEqual(submit(second, action="state")["projects"], [])
        foreign = self.client.post(second, headers=headers, json={
            "action": "send", "project_id": staged["id"], "revision": staged["revision"],
        })
        self.assertEqual(foreign.status_code, 404, foreign.text)
        self.assertFalse(self.factory.state.service.step())
        edited = submit(first, action="stage", plan={**plan, "goal": "Treat a missing list as zero"},
                        project_id=staged["id"], revision=staged["revision"])["projects"][0]
        self.assertEqual(edited["revision"], 2)
        frozen = edited["chat_snapshot"]["base_sha"]
        self.assertEqual(len(frozen), 40)
        stale = self.client.post(first, headers=headers, json={
            "action": "send", "project_id": staged["id"], "revision": staged["revision"],
        })
        self.assertEqual(stale.status_code, 409, stale.text)
        submit(first, action="send", project_id=staged["id"], revision=edited["revision"])
        submit(first, action="send", project_id=staged["id"], revision=edited["revision"])
        self.assertTrue(self.factory.state.service.step())
        submit(first, action="pause", project_id=staged["id"])
        self.assertFalse(self.factory.state.service.step())
        submit(first, action="resume", project_id=staged["id"])
        for _ in range(24):
            if not self.factory.state.service.step():
                break
        run = submit(first, action="state")["projects"][0]["tasks"][0]["run"]
        self.assertEqual(run["state"], "draft")
        self.assertEqual(run["base_sha"], frozen)
        final = [event["data"] for event in run["events"] if event["kind"] == "verification"][-1]
        self.assertTrue(final["passed"])
        self.assertEqual(final["candidate_sha"], run["pr"]["commit"])
        self.assertTrue(any(event["kind"] == "challenge" for event in run["events"]))
        self.assertNotIn("output", final["candidate"][0])
        follow_up = submit(first, action="follow_up", project_id=staged["id"],
                           plan={**plan, "mode": "plan"})["projects"][0]
        self.assertEqual(follow_up["parent_project_id"], staged["id"])
        self.assertIsNone(follow_up["approved_revision"])

    def test_orbit_tool_scopes_multiple_drafts_and_edits_only_the_target_revision(self):
        orbit = "/v1/extensions/factory-orbit/conv_first/draft"
        chat = "/v1/extensions/factory-chat/conv_first"
        headers = {"Origin": RUNNER_ORIGIN, "X-Omnigent-Factory-Orbit": "1"}
        owner_browser = {"Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1"}
        plan = {"title": "Fix totals", "goal": "Preserve valid totals", "tasks": [
            {"key": "totals", "title": "Check totals", "description": "Cover missing and nonempty totals."}
        ]}

        def agent(body):
            return self.client.post(orbit, headers=headers, json=body)

        self.assertEqual(agent({}).json(), {"drafts": []})
        self.assertEqual(self.client.post(
            f"/v1/extensions/factory-orbit/{'d' * 32}/draft", headers=headers, json={"plan": plan}
        ).status_code, 404)
        self.assertEqual(self.client.post(orbit, json={"plan": plan}).status_code, 403)
        self.assertEqual(self.client.post(orbit, headers={**headers, "Origin": "https://other.example"},
                                         json={"plan": plan}).status_code, 403)
        self.assertEqual(self.client.post(chat, headers={**owner_browser, "Origin": RUNNER_ORIGIN},
                                         json={"action": "state"}).status_code, 403)
        self.client.cookies.set("actor", "second-user")
        self.assertEqual(agent({}).status_code, 403)
        self.client.cookies.set("actor", OWNER)
        self.assertEqual(agent({"action": "send"}).status_code, 422)
        request_id = "aaaaaaaaaaaaaaaa"
        first = agent({"plan": plan, "request_id": request_id})
        self.assertEqual(first.status_code, 200, first.text)
        project = first.json()["id"]
        self.assertEqual(agent({"plan": plan, "request_id": request_id}).json(), first.json())
        self.assertEqual(agent({"plan": {**plan, "goal": "A different request"}, "request_id": request_id}).status_code, 409)
        second = agent({"plan": plan}).json()["id"]
        self.assertNotEqual(second, project)
        browser = self.client.post(chat, headers=owner_browser, json={
            "action": "stage", "plan": {**plan, "mode": "pr"}
        })
        self.assertEqual(browser.status_code, 200, browser.text)
        third = browser.json()["draft_receipt"]["id"]
        self.assertEqual({draft["id"] for draft in agent({}).json()["drafts"]}, {project, second, third})
        self.assertEqual([draft["id"] for draft in agent({"project_id": project}).json()["drafts"]], [project])

        other = self.client.post("/v1/extensions/factory-chat/" + "d" * 32, headers=owner_browser, json={
            "action": "stage", "plan": {**plan, "mode": "pr"}
        }).json()["draft_receipt"]["id"]
        self.assertEqual(agent({"project_id": other}).status_code, 404)
        self.assertEqual(agent({"project_id": other, "revision": 1, "plan": plan}).status_code, 404)
        self.assertEqual(agent({"plan": plan, "project_id": project}).status_code, 422)

        updated = {"plan": {**plan, "goal": "Keep positive and empty cases"}, "project_id": project, "revision": 1}
        self.assertEqual(agent(updated).json()["revision"], 2)
        self.assertEqual(agent(updated).status_code, 409)
        self.assertEqual(agent({"project_id": second}).json()["drafts"][0]["revision"], 1)
        before = next(item for item in self.client.post(
            chat, headers=owner_browser, json={"action": "state"}
        ).json()["projects"] if item["id"] == project)
        self.assertIsNone(before["tasks"][0]["run"])
        sent = self.client.post(chat, headers=owner_browser, json={
            "action": "send", "project_id": project, "revision": 2
        })
        self.assertEqual(sent.status_code, 200, sent.text)
        accepted = next(item for item in sent.json()["projects"] if item["id"] == project)
        self.assertEqual(accepted["approved_revision"], 2)
        self.assertEqual(agent({**updated, "revision": 2}).status_code, 409)
        self.assertEqual(agent({"project_id": project}).status_code, 404)
        self.assertEqual(agent({"plan": plan, "request_id": request_id}).json()["state"], "active")
        self.assertEqual({draft["id"] for draft in agent({}).json()["drafts"]}, {second, third})

    def test_control_paused_claim_wait_requires_release_and_resume(self):
        service = self.factory.state.service

        def agent(**body):
            response = self.client.post("/v1/extensions/factory-orbit/conv_first/draft", json=body,
                                        headers={"Origin": RUNNER_ORIGIN, "X-Omnigent-Factory-Orbit": "1"})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        def owner(**body):
            response = self.client.post("/v1/extensions/factory-chat/conv_first", json=body,
                                        headers={"Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1"})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        def send(title):
            draft = agent(plan={"title": title, "goal": "Preserve totals", "tasks": [
                {"key": "totals", "title": "Totals", "description": "Handle empty totals", "write_paths": ["orders.py"]},
            ]})
            project = next(project for project in owner(action="send", project_id=draft["id"],
                                                       revision=draft["revision"])["projects"]
                           if project["id"] == draft["id"])
            return {"project_id": project["id"], "run_id": project["tasks"][0]["run"]["id"]}

        def read(target):
            return agent(view="control", **target)["run"]

        holder = send("Owner workspace")
        self.assertTrue(service.step())
        owner(action="takeover", **holder)
        self.assertTrue(service.step())
        held = read(holder)
        self.assertTrue(held["recovery"]["repository_reserved"])

        active = send("Active contender")
        paused = send("Paused contender")
        self.assertEqual(read(active)["recovery"]["cause"], "claim_wait")
        self.assertIn("automatically", read(active)["recovery"]["next_step"])
        owner(action="pause", project_id=paused["project_id"])
        blocked = read(paused)["recovery"]
        self.assertEqual(blocked["cause"], "paused_claim_wait")
        self.assertEqual(blocked["blocked_paths"], ["orders.py"])
        self.assertIn("Resume queue", blocked["next_step"])
        self.assertNotIn("automatically", blocked["next_step"])

        owner(action="release", attempt=held["attempt"], **holder)
        self.assertFalse(read(holder)["recovery"]["repository_reserved"])
        self.assertTrue(service.takeover_path(holder["run_id"]).is_dir())
        released = read(paused)
        self.assertEqual(released["state"], "queued")
        self.assertEqual(released["recovery"]["cause"], "project_paused")
        self.assertNotIn("blocked_paths", released["recovery"])
        self.assertIn("Resume queue", released["recovery"]["next_step"])
        self.assertTrue(service.step())
        self.assertEqual(read(active)["state"], "build")
        for _ in range(16):
            if not service.step():
                break
        self.assertEqual(read(active)["state"], "draft")
        self.assertFalse(service.step())
        self.assertEqual(read(paused)["state"], "queued")

        owner(action="resume", project_id=paused["project_id"])
        self.assertTrue(service.step())
        self.assertEqual(read(paused)["state"], "build")

    def test_control_recovers_exact_failed_workspace_after_competing_writer_releases(self):
        c = self.factory.state.service
        def agent(body, chat="conv_first"):
            return self.client.post(f"/v1/extensions/factory-orbit/{chat}/draft", json=body,
                                    headers={"Origin": RUNNER_ORIGIN, "X-Omnigent-Factory-Orbit": "1"})
        def owner(body, chat="conv_first", origin=ORIGIN):
            return self.client.post(f"/v1/extensions/factory-chat/{chat}", json=body,
                                    headers={"Origin": origin, "X-Omnigent-Factory-Chat": "1"})

        def browser(body):
            response = owner(body)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        plan = {"title": "Fix totals", "goal": "Preserve totals", "tasks": [
            {"key": "totals", "title": "Totals", "description": "Handle empty totals", "depends": [], "write_paths": ["orders.py"]}]}
        draft = agent({"plan": plan}).json()
        project = draft["id"]
        sent = browser({"action": "send", "project_id": project, "revision": draft["revision"]})
        run_id = sent["projects"][0]["tasks"][0]["run"]["id"]
        target = {"project_id": project, "run_id": run_id}
        self.assertTrue(c.step())
        with c.connect() as db:
            run = c.row(db, "runs", run_id)
        work = Path(self.data.name) / "fixture-builder"
        c.worktree(work, run["base_sha"])
        (work / "orders.py").write_text("def total(items):\n    return sum(items or [])\n")
        checkpoint = c.save_checkpoint(work, run, "worker-failure")
        c.update(run, "error", "Builder failed with saved changes", fields={"state": "needs_you", "error": "Builder failed with saved changes"},
                 workspace_sha=checkpoint, stage="build", attempt=run["attempt"], round=run["round"],
                 base_sha=run["base_sha"], candidate_sha=run["candidate_sha"])

        overview = agent({"view": "control", "project_id": project}).json()["send_offs"][0]["runs"][0]
        self.assertEqual(overview["recovery"]["workspace_sha"], checkpoint)
        self.assertIn("confirm Take over", overview["recovery"]["next_step"])
        self.assertNotIn("request_handback", overview["recovery"])
        self.assertNotIn("failed_build_handback", overview)
        owner_run = browser({"action": "state"})["projects"][0]["tasks"][0]["run"]
        pins = owner_run["failed_build_handback"]
        request = {"action": "takeover", **target, **pins}
        model_request = {"view": "control", "recovery": "handback", **target, **pins, "workspace_sha": checkpoint}
        self.assertEqual(agent(model_request).status_code, 422)
        self.assertEqual(owner(request, origin=RUNNER_ORIGIN).status_code, 403)
        self.assertEqual(owner({"action": "takeover", **target, "attempt": request["attempt"]}).status_code, 422)
        for override in ({"attempt": 1}, {"revision": 2}, {"checkpoint_event_id": 1}):
            self.assertEqual(owner({**request, **override}).status_code, 409)
        self.assertEqual(owner(request, "d"*32).status_code, 404)
        self.client.cookies.set("actor", "different-owner")
        self.assertEqual(owner(request).status_code, 403)
        self.client.cookies.set("actor", OWNER)
        untouched = agent({"view": "control", **target}).json()["run"]
        self.assertEqual(untouched["state"], "needs_you")
        with c.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM repository_reservations WHERE run_id=?", (run_id,)).fetchone())

        other = c.create({**plan, "mode": "pr"}, source_session="conv_hidden")
        c.project_action(other["id"], "approve", other["revision"])
        self.assertTrue(c.step())
        item = c.next_run()
        blocker, blocker_project = item[:2]
        self.assertEqual(blocker_project["id"], other["id"])
        self.assertTrue(c.reserve_stage_writer(blocker, blocker_project))
        for _ in range(2):
            browser(request)
            response = agent({"view": "control", **target})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["run"]["state"], "stopping")
            status = response.json()["run"]["recovery"]
            stop, = [event["data"] for event in response.json()["events"] if event["kind"] == "stop"]
            self.assertEqual((stop["source"], stop["plan_revision"], stop["checkpoint_event_id"]),
                             ("owner_chat", draft["revision"], pins["checkpoint_event_id"]))
            self.assertEqual((status["cause"], status["blocked_paths"], status["workspace_sha"]),
                             ("claim_wait", ["orders.py"], checkpoint))
            self.assertNotIn(blocker["id"], response.text)
            self.assertNotIn(other["id"], response.text)

        browser({"action": "stop", "project_id": project})
        c.wakeup.clear()
        stopped = browser(request)["projects"][0]
        self.assertEqual((stopped["status"], stopped["tasks"][0]["run"]["state"]), ("complete", "stopping"))
        self.assertFalse(c.wakeup.is_set())
        self.assertFalse(c.takeover_path(run_id).exists())
        self.assertEqual(owner({**request, "checkpoint_event_id": pins["checkpoint_event_id"] + 1}).status_code, 409)
        with c.connect(True) as db:
            db.execute("UPDATE events SET kind='fixture_missing_request' WHERE run_id=? AND kind='stop'", (run_id,))
            db.execute("UPDATE runs SET state='needs_you',stop_action=NULL WHERE id=?", (run_id,))
        self.assertEqual(owner(request).status_code, 409)
        with c.connect(True) as db:
            db.execute("UPDATE events SET kind='stop' WHERE run_id=? AND kind='fixture_missing_request'", (run_id,))
            db.execute("UPDATE runs SET state='stopping',stop_action='takeover' WHERE id=?", (run_id,))
            db.execute("UPDATE projects SET status='active' WHERE id=?", (project,))
            db.execute("UPDATE runs SET worker_fence='fixture' WHERE id=?", (blocker["id"],))
        self.assertEqual(agent({"view": "control", **target}).json()["run"]["recovery"]["cause"], "worker_fence")
        with c.connect(True) as db:
            db.execute("UPDATE runs SET worker_fence=NULL WHERE id=?", (blocker["id"],))
            db.execute("UPDATE repository_reservations SET attempt=attempt+1 WHERE run_id=?", (blocker["id"],))
        self.assertEqual(agent({"view": "control", **target}).json()["run"]["recovery"]["cause"], "claim_cleanup")
        with c.connect(True) as db:
            db.execute("UPDATE repository_reservations SET attempt=attempt-1 WHERE run_id=?", (blocker["id"],))
        c.run_stage(item, writer_reserved=True)
        self.assertTrue(c.step())
        handed = agent({"view": "control", **target}).json()["run"]
        self.assertEqual((handed["state"], handed["attempt"]), ("taken_over", request["attempt"]))
        self.assertEqual(git(c.takeover_path(run_id), "rev-parse", "HEAD"), checkpoint)
        self.assertTrue(handed["recovery"]["repository_reserved"])
        browser(request)
        browser({"action": "release", "attempt": handed["attempt"], **target})
        browser(request)
        self.assertEqual(git(c.takeover_path(run_id), "rev-parse", "HEAD"), checkpoint)
        self.assertFalse(agent({"view": "control", **target}).json()["run"]["recovery"]["repository_reserved"])
        browser({"action": "reverify", **target})
        verified = agent({"view": "control", **target}).json()["run"]
        self.assertEqual((verified["state"], verified["candidate_sha"]), ("verify", checkpoint))
        replay = browser(request)["projects"][0]["tasks"][0]["run"]
        self.assertEqual((replay["state"], replay["attempt"], replay["candidate_sha"]),
                         ("verify", pins["attempt"] + 1, checkpoint))
        browser({"action": "pause", "project_id": project})
        self.assertEqual(browser(request)["projects"][0]["status"], "paused")
        worker_url = "/c/conv_fixture_worker"
        with c.connect(True) as db:
            db.execute("UPDATE projects SET status='complete' WHERE id=?", (project,))
            db.execute("UPDATE runs SET session_url=? WHERE id=?", (worker_url, run_id))
            c.event(db, run_id, "session", "Started worker", url=worker_url)
        complete = browser(request)
        self.assertEqual(complete["projects"][0]["status"], "complete")
        complete_run = complete["projects"][0]["tasks"][0]["run"]
        handback, = (event["data"] for event in complete_run["events"] if event["kind"] == "taken_over")
        self.assertEqual(handback["workspace"], str(c.takeover_path(run_id)))
        self.assertEqual(complete_run["session_url"], worker_url)
        with c.connect(True) as db:
            db.execute("UPDATE projects SET worker_cleanup_started_at='started' WHERE id=?", (project,))
        cleaned = browser(request)["projects"][0]["tasks"][0]["run"]
        self.assertEqual((cleaned["state"], cleaned["attempt"]), ("verify", pins["attempt"] + 1))
        self.assertIsNone(cleaned["session_url"])
        self.assertFalse(any("workspace" in event["data"] or event["data"].get("url") == worker_url
                             for event in cleaned["events"]))
        for override in ({"attempt": verified["attempt"]}, {"revision": pins["revision"] + 1},
                         {"checkpoint_event_id": pins["checkpoint_event_id"] + 1}):
            self.assertEqual(owner({**request, **override}).status_code, 409)
        self.assertEqual(owner(request, "d" * 32).status_code, 404)
        self.assertEqual(agent(model_request).status_code, 422)
        self.client.cookies.set("actor", "different-owner")
        self.assertEqual(owner(request).status_code, 403)
        self.client.cookies.set("actor", OWNER)

        with c.connect(True) as db:
            db.execute("UPDATE events SET data=json_set(data,'$.workspace_sha',?) WHERE run_id=? AND kind='stop'",
                       ("a" * 40, run_id))
        self.assertEqual(owner(request).status_code, 409)
        with c.connect(True) as db:
            db.execute("UPDATE events SET data=json_set(data,'$.workspace_sha',?) WHERE run_id=? AND kind='stop'",
                       (checkpoint, run_id))
            db.execute("UPDATE events SET kind='fixture_unfinished' WHERE run_id=? AND kind='taken_over'", (run_id,))
        self.assertEqual(owner(request).status_code, 409)
        with c.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='stop'", (run_id,)).fetchone()[0], 1)
            self.assertIsNone(db.execute("SELECT 1 FROM repository_reservations WHERE run_id=?", (run_id,)).fetchone())

    def test_delete_draft_requires_owned_orbit_and_same_origin(self):
        chat = "/v1/extensions/factory-chat/conv_first"
        agent = self.client.post(
            "/v1/extensions/factory-orbit/conv_first/draft",
            headers={"Origin": RUNNER_ORIGIN, "X-Omnigent-Factory-Orbit": "1"},
            json={"plan": {
                "title": "Delete this plan", "goal": "Verify the expected draft is removed.",
                "tasks": [{"key": "totals", "title": "Check totals", "description": "Check the draft list."}],
            }},
        )
        self.assertEqual(agent.status_code, 200, agent.text)
        draft = agent.json()
        body = {"action": "delete_draft", "project_id": draft["id"], "revision": draft["revision"]}
        headers = {"Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1"}
        self.assertEqual(self.client.post(
            chat, headers={**headers, "Origin": RUNNER_ORIGIN}, json=body
        ).status_code, 403)
        self.assertEqual(self.client.post(
            "/v1/extensions/factory-chat/" + "d" * 32, headers=headers, json=body
        ).status_code, 404)
        deleted = self.client.post(chat, headers=headers, json=body)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(deleted.json()["projects"], [])

    def test_orbit_uses_the_native_project_policy_and_rechecks_it_before_dispatch(self):
        self.client = self.bridge_client(
            httpx.ASGITransport(app=self.factory),
            chat_project=lambda chat: "orders" if chat == "conv_first" else None,
            list_projects=lambda actor: [{"id": "orders", "name": "Orders"}],
        )
        self.client.cookies.set("actor", OWNER)
        scope = "native:orders"
        saved = self.call("savePolicy", body={"scope": scope, "revision": 0, "settings": {"max_minutes": 12}})
        self.assertEqual(saved.status_code, 200, saved.text)
        plan = {"title": "Fix totals", "goal": "Preserve valid totals", "tasks": [
            {"key": "totals", "title": "Check totals", "description": "Cover empty orders."}
        ]}
        created = self.client.post("/v1/extensions/factory-orbit/conv_first/draft", headers={
            "Origin": RUNNER_ORIGIN, "X-Omnigent-Factory-Orbit": "1", "X-Factory-Policy-Scope": "native:elsewhere",
        }, json={"plan": plan})
        self.assertEqual(created.status_code, 200, created.text)
        project_id = created.json()["id"]
        queued = self.client.post("/v1/extensions/factory-chat/conv_first", headers={
            "Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1",
        }, json={"action": "queue", "project_id": project_id, "revision": created.json()["revision"]})
        self.assertEqual(queued.status_code, 200, queued.text)
        project = queued.json()["projects"][0]
        self.assertEqual((project["status"], project["max_minutes"], project["policy_snapshot"]),
                         ("queued", 12, {"max_minutes": 12}))
        changed = self.call("savePolicy", body={"scope": scope, "revision": 1, "settings": {"max_minutes": 15}})
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertTrue(self.factory.state.service.promote_queued(None))
        after = self.call("state").json()["projects"][0]
        self.assertEqual((after["status"], after["deadline_at"]), ("queue_blocked", None))
        self.assertIn("policy changed", after["queue_error"])

    def test_orbit_tool_defaults_to_one_pr_and_uses_deliberate_stacks(self):
        orbit = "/v1/extensions/factory-orbit/conv_first/draft"
        headers = {"Origin": RUNNER_ORIGIN, "X-Omnigent-Factory-Orbit": "1"}
        tasks = [
            {"key": "totals", "title": "Check totals", "description": "Cover empty totals."},
            {"key": "names", "title": "Check names", "description": "Cover empty names.", "depends": ["totals"]},
        ]
        plan = {"title": "Fix order details", "goal": "Preserve valid order details", "tasks": tasks[:1]}

        def agent(**body):
            return self.client.post(orbit, headers=headers, json=body)

        plain = agent(plan=plan).json()["id"]
        stacked_plan = {**plan, "tasks": tasks}
        self.assertEqual(agent(plan=stacked_plan).status_code, 422)
        stacked = agent(plan=stacked_plan, stack=True)
        self.assertEqual(stacked.status_code, 200, stacked.text)
        project_id = stacked.json()["id"]
        self.assertEqual(agent(plan=stacked_plan, project_id=plain, revision=1).status_code, 422)
        self.assertEqual(agent(plan=stacked_plan, project_id=plain, revision=1, stack=True).status_code, 422)
        self.assertEqual(agent(plan=stacked_plan, project_id=project_id, revision=1).status_code, 200)
        drafts = {item["id"]: item for item in agent().json()["drafts"]}
        self.assertEqual((drafts[plain]["mode"], drafts[plain]["stack"], drafts[plain]["revision"]), ("pr", 0, 1))
        self.assertEqual((drafts[project_id]["mode"], drafts[project_id]["stack"]), ("pr", 1))

    def test_same_orbit_chat_holds_one_send_off_while_another_starts(self):
        orbit = "/v1/extensions/factory-orbit/conv_first/draft"
        chat = "/v1/extensions/factory-chat/conv_first"
        other = "/v1/extensions/factory-chat/" + "d" * 32
        agent_headers = {"Origin": RUNNER_ORIGIN, "X-Omnigent-Factory-Orbit": "1"}
        browser_headers = {"Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1"}
        plan = {"title": "Fix totals", "goal": "Preserve valid totals", "tasks": [
            {"key": "totals", "title": "Check totals", "description": "Cover missing and nonempty totals."}
        ]}

        def agent(**body):
            return self.client.post(orbit, headers=agent_headers, json=body)

        def browser(action, path=chat, **body):
            return self.client.post(path, headers=browser_headers, json={"action": action, **body})

        first = agent(plan=plan).json()["id"]
        self.assertEqual(browser("queue", project_id=first, revision=2).status_code, 409)
        ready = browser("queue", project_id=first, revision=1).json()["projects"][0]
        run = ready["tasks"][0]["run"]["id"]
        self.assertEqual((ready["status"], ready["approved_revision"]), ("queued", 1))
        self.assertEqual(browser("queue", project_id=first, revision=1).json()["projects"][0]["tasks"][0]["run"]["id"], run)
        self.assertIsNone(self.factory.state.service.next_run())
        self.assertIsNone(self.call("state").json()["projects"][0]["deadline_at"])
        self.assertEqual(browser("send", path=other, project_id=first, revision=1).status_code, 404)
        self.assertEqual(agent(plan=plan, project_id=first, revision=1).status_code, 409)

        second = agent(plan={**plan, "title": "Fix totals edge cases"}).json()["id"]
        sent = browser("send", project_id=second, revision=1).json()["projects"][0]
        self.assertEqual((sent["status"], sent["approved_revision"]), ("active", 1))
        self.assertEqual(self.factory.state.service.next_run()[1]["id"], second)
        control = agent(view="control").json()["send_offs"]
        self.assertEqual({entry["id"]: entry["status"] for entry in control}, {first: "queued", second: "active"})
        self.assertEqual(agent(view="control", plan=plan).status_code, 422)
        self.assertEqual(agent(view="control", action="send").status_code, 422)
        self.assertEqual(len(browser("stage", path=other, plan={**plan, "mode": "pr"}).json()["projects"]), 1)
        self.assertEqual(len(agent(view="control").json()["send_offs"]), 2)

        released = browser("send", project_id=first, revision=1).json()["projects"][1]
        self.assertEqual(released["status"], "active")
        self.assertEqual(released["tasks"][0]["run"]["id"], run)
        repeated = browser("send", project_id=first, revision=1).json()["projects"][1]
        self.assertEqual(repeated["tasks"][0]["run"]["id"], run)
        self.assertEqual(browser("cancel_queue", project_id=first).status_code, 409)
        self.assertEqual(browser("state").json()["projects"][1]["status"], "active")
        self.assertTrue(all(project["deadline_at"] for project in self.call("state").json()["projects"]
                            if project["id"] in {first, second}))
        third = agent(plan={**plan, "title": "Check totals again"}).json()["id"]
        browser("queue", project_id=third, revision=1)
        cancelled = browser("cancel_queue", project_id=third).json()["projects"][0]
        self.assertEqual((cancelled["status"], cancelled["tasks"][0]["run"]["state"]), ("complete", "cancelled"))

    def test_queue_releases_in_order_when_the_current_send_off_is_ready_to_review(self):
        service = self.factory.state.service
        service.demo_delay = 0
        path = "/v1/extensions/factory-chat/conv_first"
        headers = {"Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1"}

        def submit(action, **body):
            response = self.client.post(path, headers=headers, json={"action": action, **body})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()["projects"]

        def stage(title):
            return submit("stage", plan={"title": title, "goal": "Fix orders", "mode": "pr"})[0]["id"]

        running = stage("In progress")
        submit("send", project_id=running, revision=1)
        earlier = stage("First queued")
        submit("queue", project_id=earlier, revision=1)
        later = stage("Second queued")
        submit("queue", project_id=later, revision=1)
        unsent = stage("Unsent draft")

        def control(**selection):
            return self.client.post(
                "/v1/extensions/factory-orbit/conv_first/draft",
                headers={"Origin": RUNNER_ORIGIN, "X-Omnigent-Factory-Orbit": "1"},
                json={"view": "control", **selection},
            )

        before = control().json()
        self.assertEqual(before["counts"], {"drafts": 1, "in_flight": 3, "review": 0})
        self.assertEqual([item["id"] for item in before["send_offs"]], [running, earlier, later])
        self.assertEqual(control(project_id=unsent).json()["drafts"][0]["title"], "Unsent draft")
        self.assertEqual(control(project_id="f" * 12).status_code, 404)

        for _ in range(12):
            self.assertTrue(service.step())
            items = {item["id"]: item for item in submit("state")}
            if items[earlier]["status"] == "active":
                break
        self.assertEqual(items[earlier]["status"], "active")
        self.assertEqual(items[later]["status"], "queued")
        self.assertEqual(items[running]["tasks"][0]["run"]["state"], "draft")
        overview = control().json()
        self.assertEqual(overview["backend"], "demo")
        self.assertEqual(overview["counts"], {"drafts": 1, "in_flight": 2, "review": 1})
        selected = control(project_id=running).json()
        result = selected["send_offs"][0]
        self.assertEqual(result["section"], "review")
        run = result["runs"][0]
        self.assertTrue(run["verification"]["passed"])
        self.assertTrue(all(check["code"] == 0 for check in run["verification"]["checks"]))
        self.assertEqual(run["review"]["verdict"], "accept")
        self.assertNotIn("url", run["pr"])

        for _ in range(12):
            self.assertTrue(service.step())
            items = {item["id"]: item for item in submit("state")}
            if items[later]["status"] == "active":
                break
        self.assertEqual(items[later]["status"], "active")
        self.assertEqual(items[earlier]["tasks"][0]["run"]["state"], "draft")

        extra = [stage(f"Queued follow-up {index + 1}") for index in range(12)]
        for project_id in extra:
            submit("queue", project_id=project_id, revision=1)
        crowded = control().json()
        self.assertEqual(crowded["counts"], {"drafts": 1, "in_flight": 13, "review": 2})
        self.assertEqual(len(crowded["send_offs"]), 14)
        self.assertIn(running, {entry["id"] for entry in crowded["send_offs"]})
        self.assertNotIn(extra[-1], {entry["id"] for entry in crowded["send_offs"]})
        self.assertEqual(control(project_id=extra[-1]).json()["send_offs"][0]["id"], extra[-1])

    def test_native_board_uses_server_actor_and_chat_scope(self):
        delegated_actor = "investigator-session"
        spoofed_headers = {"X-Factory-Actor": delegated_actor}
        created = self.board_action("create", headers=spoofed_headers,
                                    title="Prove the finding", description="Reproduce first")
        self.assertEqual(created.status_code, 200, created.text)
        task_id = created.json()["task"]["id"]
        claim_fields = {"task_id": task_id, "role": "investigator"}
        board = self.factory.state.collaboration
        delegated = board.act(OWNER, "conv_first", delegated_actor, {"action": "claim", **claim_fields})["task"]
        fence = delegated["claim"]["fence"]

        self.client.cookies.set("actor", "second-user")
        denied = self.board_action("release", headers={"X-Factory-Actor": OWNER}, task_id=task_id, fence=fence)
        self.assertEqual(denied.status_code, 403, denied.text)
        self.client.cookies.set("actor", OWNER)

        other_chat = "d" * 32
        self.assertEqual(self.board_action("state", chat=other_chat).json()["tasks"], [])
        self.assertEqual(self.board_action("claim", chat=other_chat, **claim_fields).status_code, 404)
        self.assertEqual(self.board_action("release", chat=other_chat, task_id=task_id, fence=fence).status_code, 404)
        self.assertEqual(self.board_action("claim", headers=spoofed_headers, **claim_fields).status_code, 409)
        denied = self.board_action("release", headers=spoofed_headers, actor=delegated_actor,
                                   task_id=task_id, fence=fence)
        self.assertEqual(denied.status_code, 409, denied.text)

        thread = self.board_action("state", task_id=task_id).json()["thread"]
        self.assertEqual(thread["task"], delegated)
        self.assertEqual([(note["kind"], note["actor"]) for note in thread["notes"]],
                         [("created", OWNER), ("claimed", delegated_actor)])

    def test_native_board_renews_and_reclaims_leases_but_rejects_stale_fences(self):
        now = 100
        self.factory.state.collaboration.clock = lambda: now
        created = self.board_action("create", title="Investigate missing totals", description="Reproduce first")
        self.assertEqual(created.status_code, 200, created.text)
        task_id = created.json()["task"]["id"]
        claim_fields = {"task_id": task_id, "role": "investigator", "lease_seconds": 15}
        claimed = self.board_action("claim", **claim_fields)
        self.assertEqual(claimed.status_code, 200, claimed.text)
        claim = claimed.json()["task"]["claim"]
        self.assertEqual((claim["actor"], claim["expires_at"]), (OWNER, 115))
        old_fence = claim["fence"]

        now = 110
        self.assertEqual(self.board_action("claim", **claim_fields).json()["task"]["claim"], claim)
        heartbeat = self.board_action("heartbeat", task_id=task_id, fence=old_fence, lease_seconds=15)
        self.assertEqual(heartbeat.status_code, 200, heartbeat.text)
        renewed = heartbeat.json()["task"]["claim"]
        self.assertEqual(renewed, {**claim, "expires_at": 125})
        now = claim["expires_at"]
        self.assertEqual(self.board_action("state", task_id=task_id).json()["thread"]["task"]["claim"], renewed)

        now = renewed["expires_at"]
        expired = self.board_action("state", task_id=task_id).json()["thread"]["task"]
        self.assertEqual(expired["state"], "ready")
        self.assertIsNone(expired["claim"])
        self.assertEqual(self.board_action("release", task_id=task_id, fence=old_fence).status_code, 409)
        reclaimed = self.board_action("claim", **claim_fields)
        self.assertEqual(reclaimed.status_code, 200, reclaimed.text)
        current = reclaimed.json()["task"]["claim"]
        self.assertEqual(current["actor"], OWNER)
        self.assertGreater(current["fence"], old_fence)
        handoff = {
            "outcome": "ready", "summary": "Reproduced missing totals",
            "evidence": [{"kind": "reproduction", "reference": "An empty order returned no total"}],
        }
        for action, fields in (("heartbeat", {"lease_seconds": 15}), ("release", {}), ("handoff", handoff)):
            with self.subTest(action=action):
                stale = self.board_action(action, task_id=task_id, fence=old_fence, **fields)
                self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(self.board_action("state", task_id=task_id).json()["thread"]["task"]["claim"], current)

        handed_off = self.board_action("handoff", task_id=task_id, fence=current["fence"], **handoff)
        self.assertEqual(handed_off.status_code, 200, handed_off.text)
        self.assertEqual(handed_off.json()["task"]["role"], "builder")
        self.assertIsNone(handed_off.json()["task"]["claim"])
        building = self.board_action("claim", task_id=task_id, role="builder")
        self.assertEqual(building.status_code, 200, building.text)
        released = self.board_action("release", task_id=task_id, fence=building.json()["task"]["claim"]["fence"])
        self.assertEqual(released.status_code, 200, released.text)
        thread = self.board_action("state", task_id=task_id).json()["thread"]
        self.assertEqual(thread["task"]["state"], "ready")
        self.assertIsNone(thread["task"]["claim"])
        self.assertEqual([note["kind"] for note in thread["notes"]],
                         ["created", "claimed", "claimed", "handoff", "claimed", "released"])

    def test_native_board_manual_claim_and_factory_plan_contend_for_the_task(self):
        created = self.board_action("create", title="Investigate an empty order", description="Reproduce first")
        self.assertEqual(created.status_code, 200, created.text)
        task_id = created.json()["task"]["id"]
        ready = Barrier(2, timeout=5)

        def submit(action, **fields):
            ready.wait()
            return self.board_action(action, task_id=task_id, **fields)

        with ThreadPoolExecutor(max_workers=2) as workers:
            manual = workers.submit(submit, "claim", role="investigator")
            factory = workers.submit(submit, "stage_task")
            claimed, staged = manual.result(), factory.result()
        self.assertEqual(sorted([claimed.status_code, staged.status_code]), [200, 409],
                         (claimed.text, staged.text))
        board_task = self.board_action("state", task_id=task_id).json()["thread"]["task"]
        if claimed.status_code == 200:
            self.assertEqual(board_task["claim"], claimed.json()["task"]["claim"])
            self.assertIsNone(board_task["project_id"])
            self.assertEqual(self.call("state").json()["projects"], [])
            released = self.board_action("release", task_id=task_id, fence=board_task["claim"]["fence"])
            self.assertEqual(released.status_code, 200, released.text)
            staged = self.board_action("stage_task", task_id=task_id)
            self.assertEqual(staged.status_code, 200, staged.text)
            board_task = self.board_action("state", task_id=task_id).json()["thread"]["task"]
        project, = self.call("state").json()["projects"]
        self.assertEqual(board_task["project_id"], project["id"])
        self.assertEqual(staged.json()["project_id"], project["id"])
        self.assertTrue(board_task["linked"])
        self.assertIsNone(board_task["claim"])
        managed = self.board_action("claim", task_id=task_id, role="builder")
        self.assertEqual(managed.status_code, 409, managed.text)

    def test_board_state_discovers_owned_project_and_task_only_chats(self):
        headers = {"Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1"}
        project_path = "/v1/extensions/factory-chat/conv_first"
        task_chat = "d" * 32
        task_path = f"/v1/extensions/factory-chat/{task_chat}"
        staged = self.client.post(project_path, headers=headers, json={
            "action": "stage", "plan": {"title": "Approved work", "goal": "Preserve totals", "mode": "plan"},
        })
        self.assertEqual(staged.status_code, 200, staged.text)
        project = staged.json()["projects"][0]
        sent = self.client.post(project_path, headers=headers, json={
            "action": "send", "project_id": project["id"], "revision": project["revision"],
        })
        self.assertEqual(sent.status_code, 200, sent.text)
        task = {"action": "create", "title": "Collaboration only", "description": "Record evidence"}
        added = self.client.post(task_path + "/board", headers=headers, json=task)
        self.assertEqual(added.status_code, 200, added.text)
        self.assertEqual(self.client.post(task_path, headers=headers, json={"action": "state"}).json()["projects"], [])

        board = self.factory.state.collaboration
        board.act(OWNER, "conv_deleted", OWNER, {**task, "title": "Deleted chat task"}, operator=True)
        self.owned_chats.add("conv_owned_without_work")
        board.act("foreign", "conv_owned_without_work", "foreign", {**task, "title": "Foreign task"}, operator=True)
        self.headers["X-Factory-Actor"] = "foreign"
        listed = self.call("state")
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json()["source_chats"], ["conv_first", task_chat])
        work = next(row for row in listed.json()["projects"] if row["id"] == project["id"])
        self.assertEqual(work["profile"], project["profile"])
        self.assertIn(work["profile"], [profile["id"] for profile in listed.json()["profiles"]])
        self.assertEqual(work["source_session"], "conv_first")
        self.assertNotIn(task["title"], listed.text)
        self.assertNotIn("Foreign task", listed.text)
        self.assertNotIn("Deleted chat task", listed.text)
        self.assertEqual(self.client.post(task_path + "/board", headers=headers, json={
            "action": "state",
        }).json()["tasks"][0]["title"], task["title"])

        self.owned_chats.remove(task_chat)
        self.assertEqual(self.call("state").json()["source_chats"], ["conv_first"])
        unauthorized = self.client.post(task_path + "/board", headers=headers, json={"action": "state"})
        self.assertEqual(unauthorized.status_code, 404)
        self.assertNotIn(task["title"], unauthorized.text)

    def test_native_auto_intake_keeps_approval_scope_and_bounds(self):
        headers = {"Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1"}
        path = "/v1/extensions/factory-chat/conv_first"
        other = "/v1/extensions/factory-chat/" + "d" * 32

        def submit(action, *, endpoint=path, request_headers=headers, **fields):
            return self.client.post(endpoint, headers=request_headers, json={"action": action, **fields})

        staged = submit("stage", plan={
            "title": "Bounded Auto", "goal": "Preserve order totals", "mode": "auto", "max_tasks": 2,
            "tasks": [{"key": "totals", "title": "Fix totals", "description": "Preserve order totals"}],
        })
        self.assertEqual(staged.status_code, 200, staged.text)
        project = staged.json()["projects"][0]
        project_id = project["id"]
        task = {"key": "names", "title": "Clean order names", "description": "Preserve existing totals",
                "depends": ["totals"]}
        intake = {"source": "issue-42", "task": task}

        self.assertEqual(submit("intake", project_id=project_id, intake=intake).status_code, 409)
        approved = submit("send", project_id=project_id, revision=project["revision"])
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(submit("intake", project_id=project_id, intake=intake, endpoint=other).status_code, 404)
        self.assertEqual(submit("intake", project_id=project_id, intake=intake, request_headers={
            **headers, "Origin": "https://untrusted.example",
        }).status_code, 403)
        self.assertEqual(submit("intake", project_id=project_id, intake=intake, run_id=project_id).status_code, 422)
        for invalid in (
            {"source": "github:42", "task": task},
            {**intake, "task": {**task, "key": "Invalid"}},
            {**intake, "task": {**task, "depends": ["missing"]}},
        ):
            self.assertEqual(submit("intake", project_id=project_id, intake=invalid).status_code, 422)

        with self.factory.state.service.connect(True) as db:
            db.execute("UPDATE projects SET approved_at=0 WHERE id=?", (project_id,))
        self.assertEqual(submit("intake", project_id=project_id, intake=intake).status_code, 409)
        self.assertEqual(submit("renew", project_id=project_id, minutes=30).status_code, 200)
        self.assertEqual(submit("pause", project_id=project_id).status_code, 200)
        queued = submit("intake", project_id=project_id, intake=intake)
        self.assertEqual(queued.status_code, 200, queued.text)
        payload = queued.json()
        self.assertEqual(payload["intake_receipt"], {"task_key": "names", "duplicate": False})
        self.assertEqual(payload["projects"][0]["status"], "paused")
        self.assertEqual(payload["projects"][0]["approved_revision"], project["revision"])
        original, added = payload["projects"][0]["tasks"]
        self.assertEqual((original["key"], added["key"], added["depends"]), ("totals", "names", ["totals"]))
        self.assertEqual(added["run"]["state"], "queued")
        self.assertFalse(self.factory.state.service.step())

        duplicate = submit("intake", project_id=project_id, intake=intake)
        self.assertEqual(duplicate.status_code, 200, duplicate.text)
        self.assertEqual(duplicate.json()["intake_receipt"], {"task_key": "names", "duplicate": True})
        self.assertEqual(duplicate.json()["projects"][0]["tasks"], [original, added])
        overflow = submit("intake", project_id=project_id, intake={"source": "issue-43", "task": {
            **task, "key": "tags",
        }})
        self.assertEqual(overflow.status_code, 422, overflow.text)
        self.assertEqual(submit("stop", project_id=project_id).status_code, 200)
        self.assertEqual(submit("intake", project_id=project_id, intake=intake).status_code, 409)

    def test_external_factory_origins_are_rejected(self):
        for uri in ("http://example.com:3700", "http://127.0.0.1:3700/path", "https://name@127.0.0.1:3700"):
            with self.subTest(uri=uri), self.assertRaises(ValueError):
                Settings(OWNER, ORIGIN, uri, "factory", PASSWORD).validate()

    def test_stop_and_delete_sendoff_through_its_source_chat(self):
        headers = {"Origin": ORIGIN, "X-Omnigent-Factory-Chat": "1"}
        path = "/v1/extensions/factory-chat/conv_first"
        other = "/v1/extensions/factory-chat/" + "d" * 32

        def submit(action, *, endpoint=path, **fields):
            return self.client.post(endpoint, headers=headers, json={"action": action, **fields})

        draft = {"plan": {"title": "Disposable Sendoff", "goal": "Preserve order totals", "mode": "pr",
                          "tasks": [{"key": "totals", "title": "Fix totals", "description": "Preserve order totals"}]},
                 "request_id": "a" * 32}
        staged = submit("stage", **draft)
        self.assertEqual(staged.status_code, 200, staged.text)
        project, = staged.json()["projects"]
        confirmation = {"project_id": project["id"], "revision": project["revision"]}
        self.assertEqual(submit("send", **confirmation).status_code, 200)
        self.assertTrue(self.factory.state.service.step())
        self.assertEqual(submit("delete_sendoff", **confirmation).status_code, 409)
        stopped = submit("stop", project_id=project["id"])
        self.assertEqual(stopped.status_code, 200, stopped.text)
        self.assertFalse(stopped.json()["projects"][0]["can_delete_sendoff"])
        self.assertEqual(submit("delete_sendoff", **confirmation).status_code, 409)
        self.assertTrue(self.factory.state.service.step())
        self.assertTrue(submit("state").json()["projects"][0]["can_delete_sendoff"])
        self.assertEqual(submit("delete_sendoff", endpoint=other, **confirmation).status_code, 404)
        self.assertEqual(submit("delete_sendoff", **{**confirmation, "revision": 99}).status_code, 409)
        deleted = submit("delete_sendoff", **confirmation)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(deleted.json()["projects"], [])
        self.assertEqual(submit("delete_sendoff", **confirmation).status_code, 200)
        self.assertEqual(submit("stage", **draft).status_code, 409)


if __name__ == "__main__":
    unittest.main()
