"""Check saved profile builder choices in two authenticated native chat approvals."""
from contextlib import asynccontextmanager
import json
from pathlib import Path
import time

from playwright.sync_api import expect

from factory.accounts import AccountRoutes
from factory.app import make_app
from factory.profiles import Profiles


def fixture_app():
    """Use the real controller and revision checks with offline account telemetry."""
    app = make_app(config={}, worker=False)
    lifespan = app.router.lifespan_context
    route_ids = ("standard", "research")
    routes = [{
        "id": key, "label": key.title() + " account", "kind": "subscription",
        "agent_id": "fixture-" + key, "workspace_id": "workspace-" + key, "user_id": key,
        "codex_broker": {
            "credential_directory": "/fixture/" + key, "image": "sha256:" + "1" * 64,
            "network": "fixture", "egress_proxy": "http://10.1.1.2:3128", "overage_disabled": True,
        },
    } for key in route_ids]
    roles = {role: {"route": "standard", "model": "fixture-" + role}
             for role in ("builder", "planner", "reviewer", "repair")}
    choices = {role: [choice, {"route": "research", "model": "fixture-research" if role == "builder" else choice["model"]}]
               for role, choice in roles.items() if role != "planner"}

    def quota(route, _):
        now = int(time.time())
        limits = [{"name": "secondary", "used_percent": 28 if route.id == "standard" else 37, "window_minutes": 10080,
                   "resets_at": now + 4 * 86400}]
        if route.id == "standard":
            limits.insert(0, {"name": "primary", "used_percent": 12, "window_minutes": 300,
                              "resets_at": now + 3600})
        return {"status": "connected", "observed_at": now, "ordinary_usage_allowed": True,
                "limit_status": "reported", "limits": limits}

    @asynccontextmanager
    async def routed(application):
        async with lifespan(application):
            service = application.state.service
            service.accounts = AccountRoutes(
                {"default": "standard", "routes": routes, "send_off_routing": roles, "send_off_model_choices": choices},
                broker_probe=quota,
            )
            root = Path(__file__).resolve().parents[4]
            example = json.loads((root / "profiles.example.json").read_text())
            service.profiles = Profiles({"skills_dir": root / "skills", "profiles": {
                "research": {"title": "Research", "builder": {"route": "research", "model": "fixture-research"},
                             "skills": example["profiles"]["evidence-first"]["skills"]},
            }})
            yield

    app.router.lifespan_context = routed
    return app


def check_older_approval_and_catalog(page, panel, chat_id):
    # Project an old approval and a current operator update onto the actual owner-scoped state.
    # The empty/single-profile catalog and duplicate check names mirror supported live configurations.
    selection = {"profile": "default", "skills": [], "check_source": "inherited", "checks": [
        {"name": "lint", "task_keys": None}, {"name": "lint", "task_keys": ["totals"]},
    ]}

    def current_catalog(route):
        assert route.request.post_data_json["action"] == "state"
        response = route.fetch()
        assert response.ok
        payload = response.json()
        payload["profiles"] = [{"id": "default", "title": "Default", "approval_preview": selection}]
        for project in payload["projects"]:
            project.pop("approved_profile", None)
        route.fulfill(response=response, json=payload)

    page.route(f"**/v1/extensions/factory-chat/{chat_id}", current_catalog)
    page.reload()
    page.get_by_role("button", name="Open plan").click()
    expect(panel.get_by_text("Approved skills and checks", exact=True)).to_have_count(0)
    expect(panel.get_by_text("lint · all tasks", exact=True)).to_have_count(0)
    panel.get_by_role("button", name="Plan follow-up").click()
    panel.get_by_text("Budget and profile", exact=True).click()
    expect(panel.get_by_text("Execution profile · Default", exact=True)).to_be_visible()
    expect(panel.get_by_text("lint · all tasks", exact=True)).to_be_visible()
    expect(panel.get_by_text("lint · totals", exact=True)).to_be_visible()
    selection.update(checks=[])
    expect(panel.get_by_text("No local checks configured.", exact=True)).to_be_visible(timeout=18000)
    expect(panel.get_by_text("lint · all tasks", exact=True)).to_have_count(0)


def check_send_off_account(context, origin, width):
    from smoke_chat_factory import chat, receipt

    source = chat(context.request, origin, f"Send off account {width}")
    page = context.new_page()
    try:
        page.set_viewport_size({"width": width, "height": 844})
        page.goto("/c/" + source)
        page.get_by_role("button", name="Plan work").click()
        panel = page.get_by_test_id("factory-chat-drawer" if width == 390 else "factory-chat-side-panel")
        panel.get_by_label("Title", exact=True).fill("Select a subscription")
        panel.get_by_label("Plan", exact=True).fill("Preserve existing totals while making empty totals safe.")
        quota = panel.get_by_role("region", name="Send off accounts")
        quota.get_by_role("checkbox", name="Research account").check()
        expect(quota.get_by_text("2 allowed", exact=True)).to_be_visible()
        expect(panel.get_by_role("combobox", name="Builder", exact=True)).to_have_count(0)
        research = quota.get_by_text("Research account", exact=True).locator("../..")
        expect(research.get_by_text("Weekly", exact=True)).to_be_visible(timeout=15000)
        expect(research.get_by_text("63% remaining", exact=True)).to_be_visible()
        expect(research.get_by_text("5-hour window", exact=True)).to_have_count(0)
        standard = quota.get_by_text("Standard account", exact=True).locator("../..")
        expect(standard.get_by_text("5-hour window", exact=True)).to_be_visible()
        expect(standard.get_by_text("Weekly", exact=True)).to_be_visible()
        quota.get_by_role("checkbox", name="Standard account").uncheck()
        panel.get_by_role("button", name="Save plan").click()
        expect(panel.get_by_text("Revision 1", exact=True)).to_be_visible()
        expect(quota.get_by_text("1 allowed", exact=True)).to_be_visible()
        expect(quota.get_by_text("Standard account", exact=True)).to_have_count(0)
        saved = receipt(context.request, origin, source)
        assert saved["chat_snapshot"]["send_off_account_pool"] == ["research"]
        assert saved["routing"]["candidates"]["builder"] == [{"route": "research", "model": "fixture-research"}]
        panel.get_by_role("button", name="Send off").click()
        expect(page.get_by_test_id("factory-chat-phase")).to_have_text("Queued")
        approved = receipt(context.request, origin, source)
        assert approved["approved_revision"] == saved["revision"]
        assert approved["routing"] == saved["routing"]
    finally:
        page.close()


def check_profile_builders(context, origin, output):
    from smoke_chat_factory import chat, receipt

    for width in (1540, 390):
        first = chat(context.request, origin, f"Review shipping {width}")
        second = chat(context.request, origin, f"Review reports {width}")
        tabs = [context.new_page(), context.new_page()]
        for page, source in zip(tabs, (first, second)):
            page.set_viewport_size({"width": width, "height": 844})
            page.goto("/c/" + source)
        drawer_id = "factory-chat-drawer" if width == 390 else "factory-chat-side-panel"
        a, b = [page.get_by_test_id(drawer_id) for page in tabs]

        def select_profile(page, panel, title):
            budget = panel.get_by_text("Budget and profile", exact=True)
            if not budget.evaluate("el => el.closest('details').open"):
                budget.click()
            panel.get_by_label("Execution profile", exact=True).click()
            page.get_by_role("option", name=title, exact=True).click()

        def stage(page, panel, title, profile):
            page.get_by_role("button", name="Plan work").click()
            panel.get_by_label("Title", exact=True).fill(title)
            panel.get_by_label("Plan", exact=True).fill("Review the route before handing this approved plan off.")
            panel.get_by_label("Mode", exact=True).click()
            page.get_by_role("option", name="Plan only", exact=True).click()
            select_profile(page, panel, profile)
            expect(panel.get_by_text("No skills assigned.", exact=True)).to_be_visible()
            expect(panel.get_by_text("Fixture checks by task", exact=True)).to_be_visible()
            expect(panel.get_by_text("multi-word names · names", exact=True)).to_be_visible()
            panel.get_by_role("button", name="Save plan").click()

        def verify(panel, source, profile, revision, approved=None):
            saved = receipt(context.request, origin, source)
            assert (saved["profile"], saved["revision"], saved["approved_revision"]) == (profile, revision, approved)
            route, model = ("research", "fixture-research") if profile == "research" else ("standard", "fixture-builder")
            choices = saved["routing"]["roles"]
            assert choices["builder"] == {"route": route, "model": model}
            review = panel.get_by_role("region", name="Approved models")
            for role, label in (("builder", "builder"), ("planner", "planner"),
                                ("reviewer", "reviewer"), ("repair", "One repair round")):
                choice = choices[role]
                if role != "builder":
                    assert choice == {"route": "standard", "model": "fixture-" + role}
                expect(review.get_by_text(f"{label} · {choice['model']} ({choice['route']})", exact=True)).to_be_visible()
            if profile == "research":
                expect(panel.get_by_role("region", name="Send off account limits")).to_have_count(0)
            assert review.evaluate("el => el.scrollWidth <= el.clientWidth + 1")

        try:
            stage(tabs[0], a, "Shipping review", "Default")
            expect(a.get_by_text("Revision 1", exact=True)).to_be_visible()
            stage(tabs[1], b, "Reports review", "Default")
            expect(b.get_by_text("Revision 1", exact=True)).to_be_visible()
            verify(b, second, "default", 1)
            b.get_by_role("button", name="Approve plan").click()
            expect(tabs[1].get_by_test_id("factory-chat-phase")).to_have_text("Plan approved")

            a.get_by_role("button", name="Edit plan").click()
            select_profile(tabs[0], a, "Research")
            expect(a.get_by_text("evidence-first · builder, reviewer", exact=True)).to_be_visible()
            expect(a.get_by_text("dependency-planning · planner", exact=True)).to_be_visible()
            expect(a.get_by_text("missing list · totals", exact=True)).to_be_visible()
            expect(a.get_by_text("multi-word names · names", exact=True)).to_have_count(0)
            a.get_by_text("Tasks (1)", exact=True).click()
            key = a.get_by_label("Task key", exact=True)
            key.fill("unmatched")
            expect(a.get_by_text("No local checks match these tasks.", exact=True)).to_be_visible()
            key.fill("names")
            expect(a.get_by_text("multi-word names · names", exact=True)).to_be_visible()
            expect(a.get_by_text("missing list · totals", exact=True)).to_have_count(0)
            profile = a.get_by_text("Budget and profile", exact=True).locator("..")
            profile.scroll_into_view_if_needed()
            assert profile.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
            tabs[0].screenshot(path=output / f"profile-editor-{width}.png", animations="disabled")
            a.get_by_role("button", name="Save plan").click()
            expect(a.get_by_text("Revision 2", exact=True)).to_be_visible()
            verify(a, first, "research", 2)
            a.get_by_text("Saved skills and checks", exact=True).click()
            expect(a.get_by_text("dependency-planning · planner", exact=True)).to_be_visible()
            expect(a.get_by_text("multi-word names · names", exact=True)).to_be_visible()
            expect(a.get_by_text("missing list · totals", exact=True)).to_have_count(0)
            review = a.get_by_role("region", name="Approved models")
            review.scroll_into_view_if_needed()
            tabs[0].screenshot(path=output / f"profile-builder-{width}.png", animations="disabled")
            a.get_by_role("button", name="Approve plan").click()
            expect(tabs[0].get_by_test_id("factory-chat-phase")).to_have_text("Plan approved")

            for page, panel, source, profile, revision in (
                (tabs[0], a, first, "research", 2), (tabs[1], b, second, "default", 1),
            ):
                page.reload()
                page.get_by_role("button", name="Open plan").click()
                verify(panel, source, profile, revision, approved=revision)
                panel.get_by_text("Approved skills and checks", exact=True).click()
                if profile == "research":
                    expect(panel.get_by_text("evidence-first · builder, reviewer", exact=True)).to_be_visible()
                    expect(panel.get_by_text("multi-word names · names", exact=True)).to_be_visible()
                else:
                    expect(panel.get_by_text("No skills assigned.", exact=True)).to_be_visible()
                    expect(panel.get_by_text("missing list · totals", exact=True)).to_be_visible()
            check_older_approval_and_catalog(tabs[1], b, second)
        finally:
            for page in tabs:
                page.close()
        check_send_off_account(context, origin, width)
    print("Verified saved builder routes across profile changes and independent chat approvals at 1540px and 390px.")
