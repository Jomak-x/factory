"""Exercise native standalone controls against the real controller with a manually stepped worker."""
import json
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from playwright.sync_api import expect

from factory import demo
from factory.accounts import AccountRoutes
from factory.app import make_app
from factory.profiles import Profiles


def check_standalone_controls(context, root):
    password = "standalone-board-test-password"
    with patch.dict("os.environ", {"FACTORY_PASSWORD": password}):
        app = make_app(root=root, config={}, worker=False)
    with TestClient(app) as api:
        controller = app.state.service
        plan = {"title": "Standalone orders", "goal": "Handle missing order items", "mode": "pr"}
        project_id = controller.create(plan)["id"]
        chat_project = controller.create({**plan, "title": "Chat-owned orders"}, "conv_orders")["id"]
        page = context.new_page()
        operations = []
        fail_renew_poll = False
        routes = {
            "state": ("GET", "/api/state"), "getRun": ("GET", "/api/runs/{id}"),
            "projectAction": ("POST", "/api/projects/{id}/action"), "runAction": ("POST", "/api/runs/{id}/action"),
        }
        def bridge(route):
            nonlocal fail_renew_poll
            request = route.request.post_data_json
            if request["operation"] == "state" and fail_renew_poll:
                fail_renew_poll = False
                route.fulfill(status=503, json={"detail": "Temporary budget poll failure"})
                return
            method, path = routes[request["operation"]]
            operations.append(request)
            response = api.request(method, path.format(id=request.get("id")), json=request.get("body"),
                                   auth=("factory", password))
            route.fulfill(status=response.status_code, json=response.json())

        def click(name):
            page.get_by_role("button", name=name, exact=True).click()

        def project(id=project_id, run_id=None):
            path = "/extensions/jomak.factory-board/home?view=projects&project=" + id
            page.goto(path + ("&run=" + run_id if run_id else ""))

        def state():
            return next(item for item in controller.state()["projects"] if item["id"] == project_id)

        try:
            page.route("**/v1/extensions/factory-board", bridge)
            # Inspect actual staged routing and verifier metadata using an offline registered route.
            rule = {"name": "Orders head", "app_id": 123}
            route = {"id": "codex", "label": "Fixture", "kind": "subscription", "agent_id": "fixture",
                     "workspace_id": "test", "user_id": "tester",
                     "codex_broker": {"credential_directory": "/private/fake-subscription", "image": "sha256:" + "1"*64,
                                      "network": "test", "egress_proxy": "http://10.1.1.2:3128", "overage_disabled": True}}
            roles = {role: {"route": "codex", "model": "fixture-" + role}
                     for role in ("builder", "reviewer", "planner", "repair")}
            accounts = AccountRoutes({"routes": [route], "send_off_routing": roles}, broker_probe=lambda *_: {})
            preview = SimpleNamespace(config={}, required_ci_checks=[rule], verify_checks=[{"name": "Orders local"}])
            profiles = Profiles({"profiles": {"orders": {"checks": ["Orders local"]}}})
            with (patch.object(controller, "accounts", accounts), patch.object(controller, "profiles", profiles),
                  patch.object(controller, "live", preview)):
                before = controller.create({**plan, "profile": "orders", "tasks": demo.TASKS[:1]})
                project(before["id"])
                click("Review approval")
                expect(page.get_by_text("Local checks · Orders local", exact=True)).to_be_visible()
                expect(page.get_by_text("Required GitHub checks · Orders head (App 123)", exact=True)).to_be_visible()
                expect(page.get_by_text("One repair round · fixture-repair (codex)", exact=True)).to_be_visible()

            project(chat_project)
            expect(page.get_by_label("Project controls")).to_have_count(0)
            expect(page.get_by_role("link", name="Source chat", exact=True).first).to_be_visible()
            project()
            click("Review approval")
            expect(page.get_by_text("Review revision 1.", exact=False)).to_be_visible()
            controller.edit(project_id, {"title": "Edited standalone orders", "goal": plan["goal"], "tasks": state()["tasks"]})
            click("Approve and start")
            expect(page.get_by_role("button", name="Review approval")).to_be_visible()
            assert state()["approved_revision"] is None
            assert any(r.get("body") == {"action": "approve", "revision": 1} for r in operations)
            click("Review approval")
            expect(page.get_by_text("Review revision 2.", exact=False)).to_be_visible()
            click("Approve and start")
            click("Pause queue")
            click("Resume queue")
            click("Renew budget")
            minutes = page.get_by_label("Minutes from now")
            minutes.fill("19")
            previous_minutes = state()["max_minutes"]
            fail_renew_poll = True
            expect(page.get_by_role("alert").filter(has_text="Factory status unconfirmed")).to_be_visible(
                timeout=8_000,
            )
            expect(page.get_by_label("Project controls")).to_have_count(0)
            expect(page.get_by_role("button", name="Confirm renew budget")).to_have_count(0)
            click("Retry refresh")
            expect(minutes).to_have_value("19")
            expect(page.get_by_role("button", name="Confirm renew budget")).to_be_visible()
            assert not fail_renew_poll and state()["max_minutes"] == previous_minutes
            assert not any(r.get("body", {}).get("action") == "renew" for r in operations)
            click("Confirm renew budget")
            expect(page.get_by_text("19 min", exact=False).first).to_be_visible()
            assert state()["max_minutes"] == 19

            run_id = state()["tasks"][0]["run"]["id"]
            project(run_id=run_id)
            expect(page.get_by_role("button", name="Take over", exact=True)).to_have_count(0)
            click("Cancel run")
            click("Confirm cancel run")
            expect(page.get_by_label("Run controls")).to_have_count(0)
            assert controller.detail(run_id)["run"]["state"] == "stopping"
            controller.step()
            page.reload()
            click("Retry run")
            click("Confirm retry run")
            expect(page.get_by_role("button", name="Cancel run", exact=True)).to_be_visible()
            controller.step()
            page.reload()
            click("Take over")
            click("Confirm take over")
            expect(page.get_by_label("Run controls")).to_have_count(0)
            controller.step()
            workspace = controller.takeover_path(run_id, controller.detail(run_id)["run"]["attempt"])
            (workspace / "orders.py").write_text((workspace / "orders.py").read_text().replace("sum(items)", "sum(items or [])"))
            page.reload()
            click("Verify edited workspace")
            click("Confirm verify edited workspace")
            expect(page.get_by_role("button", name="Cancel run", exact=True)).to_be_visible()
            assert controller.detail(run_id)["run"]["state"] == "verify"
            while controller.step():
                pass
            page.reload()
            expect(page.get_by_role("button", name="Demo merge", exact=True)).to_be_visible()
            assert controller.detail(run_id)["run"]["state"] == "draft"

            # A real live sync compares GitHub's head to the locally verified candidate.
            controller.live = SimpleNamespace(config={}, base_branch="main", status=lambda pr: {**pr, "commit": "f" * 40})
            with controller.connect(True) as db:
                db.execute("UPDATE runs SET pr=json_set(pr,'$.url',?) WHERE id=?",
                           ("https://github.com/fixture/orders/pull/7", run_id))
            # The live manual sync uses this project's pinned rule while the draft is awaiting CI.
            previous = controller.detail(run_id)["run"]["pr"]
            controller.live.required_status = lambda pr, rules, _: {
                **pr, "ci": "pending", "ci_required": True, "ci_checks": [{**rules[0], "state": "pending"}]}
            with controller.connect(True) as db:
                db.execute("UPDATE projects SET required_ci=? WHERE id=?", (json.dumps([rule]), project_id))
                db.execute("""UPDATE runs SET state='awaiting_ci',
                    pr=json_set(pr,'$.ci','pending','$.ci_required',json('true'),'$.base_sha',base_sha)
                    WHERE id=?""", (run_id,))
            page.reload()
            expect(page.get_by_text("Awaiting required CI", exact=True).first).to_be_visible()
            with page.expect_response(lambda res: res.url.endswith("/v1/extensions/factory-board") and
                                      res.request.post_data_json.get("operation") == "runAction") as synced:
                click("Sync GitHub")
            assert synced.value.ok
            assert controller.detail(run_id)["run"]["pr"]["ci_checks"] == [{**rule, "state": "pending"}]
            with controller.connect(True) as db:
                db.execute("UPDATE projects SET required_ci=NULL WHERE id=?", (project_id,))
                db.execute("UPDATE runs SET state='draft',pr=? WHERE id=?", (json.dumps(previous), run_id))
            page.reload()
            expect(page.get_by_role("link", name="Open GitHub pull request")).to_have_attribute("href", "https://github.com/fixture/orders/pull/7")
            click("Sync GitHub")
            expect(page.get_by_role("button", name="Retry run", exact=True)).to_be_visible()
            assert controller.detail(run_id)["run"]["pr"]["ci"] == "stale"
            with controller.connect(True) as db:
                db.execute("UPDATE runs SET worker_fence='docker' WHERE id=?", (run_id,))
            page.reload()
            expect(page.get_by_role("button", name="Retry run", exact=True)).to_have_count(0)
            expect(page.get_by_role("button", name="Take over", exact=True)).to_have_count(0)
            click("Stop project")
            click("Confirm stop project")
            expect(page.get_by_text("Ungrouped · complete", exact=True)).to_be_visible()
            assert state()["status"] == "complete"
        finally:
            page.close()
