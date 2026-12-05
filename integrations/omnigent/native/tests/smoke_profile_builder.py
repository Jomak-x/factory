"""Check saved profile and Orbit routing choices in authenticated native chats."""
from contextlib import asynccontextmanager
import json
from pathlib import Path
import re
import time

from playwright.sync_api import expect


def fixture_app():
    return routed_fixture_app(with_quota=False)


def orbit_quota_fixture_app():
    return routed_fixture_app(with_quota=True)


def routed_fixture_app(*, with_quota):
    """Use the real controller and revision checks with offline account telemetry."""
    from factory.accounts import AccountRoutes
    from factory.app import make_app
    from factory.profiles import Profiles

    app = make_app(config={}, worker=False)
    lifespan = app.router.lifespan_context
    route_ids = ("standard", "research", "reserve") if with_quota else ("standard", "research")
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
    account_config = {"default": "standard", "routes": routes, "send_off_routing": roles}
    if with_quota:
        account_config["send_off_model_choices"] = {
            role: [choice] + [
                {"route": route, "model": f"fixture-{route}" if role == "builder" else choice["model"]}
                for route in ("research", "reserve")
            ]
            for role, choice in roles.items() if role != "planner"
        }

    def quota(route, _threshold):
        now = int(time.time())
        weekly = {"standard": (28, 4), "research": (37, 2), "reserve": (9, 3)}
        used, days = weekly[route.id]
        limits = [{"name": "secondary", "used_percent": used, "window_minutes": 10_080,
                   "resets_at": now + days * 86_400}]
        if route.id == "standard":
            limits.insert(0, {"name": "primary", "used_percent": 12, "window_minutes": 300,
                              "resets_at": now + 3_600})
        return {"status": "connected", "observed_at": now, "ordinary_usage_allowed": True,
                "limit_status": "reported", "limits": limits}

    @asynccontextmanager
    async def routed(application):
        async with lifespan(application):
            service = application.state.service
            service.accounts = AccountRoutes(
                account_config, broker_probe=quota if with_quota else lambda *_: {},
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
                expect(panel.locator("summary").filter(has_text="Model account · Standard account")).to_have_count(0)
                expect(panel.get_by_text("Model accounts", exact=True)).to_be_visible()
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
    print("Verified saved builder routes across profile changes and independent chat approvals at 1540px and 390px.")


def check_orbit_routing(browser, context, origin, checkout, output):
    from smoke_chat_factory import call_orbit_tool, chat, receipt, screenshot

    account_pool = ["research", "standard"]
    model = {"route": "research", "model": "fixture-research"}

    def routing_receipt(saved):
        snapshot, routing = saved["chat_snapshot"], saved["routing"]
        assert snapshot["send_off_account_pool"] == account_pool, snapshot
        assert snapshot["send_off_models"] == {"builder": model}, snapshot
        assert saved["send_off_account_pool"] == account_pool and saved["send_off_models"] == {"builder": model}, saved
        assert routing["account_pool"] == account_pool, routing
        assert routing["candidates"]["builder"] == [model], routing
        for role in ("reviewer", "repair"):
            assert sorted(choice["route"] for choice in routing["candidates"][role]) == account_pool, routing
        return routing

    def show_routing(panel):
        section = panel.get_by_role("region", name="Accounts and models", exact=True)
        expect(section).to_contain_text("Standard account")
        expect(section).to_contain_text("Research account")
        expect(section).not_to_contain_text("Reserve account")
        expect(section).to_contain_text("fixture-research")
        assert section.evaluate("element => element.scrollWidth <= element.clientWidth + 1")
        return section

    def check_width(browser_context, width):
        title = f"Orbit routing at {width}px"
        source = chat(browser_context.request, origin, title, labels={"factory_chat_mode": "orbit"})
        page = browser_context.new_page()
        try:
            page.goto(f"/c/{source}")
            page.get_by_test_id("factory-chat-cockpit").get_by_role("button", name="Send offs").click()
            panel = page.get_by_test_id("factory-orbit-cockpit")
            panel.get_by_role("button", name="New draft", exact=True).click()
            panel.get_by_role("textbox", name="Title", exact=True).fill(title)
            panel.get_by_role("textbox", name="Brief", exact=True).fill("Review the selected account and keep current totals valid.")

            routes = panel.get_by_role("region", name="Accounts and models", exact=True)
            allowed = routes.get_by_role("group", name="Allowed accounts", exact=True)
            standard = allowed.get_by_role("checkbox", name="Standard account", exact=True)
            research = allowed.get_by_role("checkbox", name="Research account", exact=True)
            reserve = allowed.get_by_role("checkbox", name="Reserve account", exact=True)
            standard.check()
            research.check()
            reserve.uncheck()
            expect(standard).to_be_checked()
            expect(research).to_be_checked()
            expect(reserve).not_to_be_checked()
            standard_windows = standard.locator("xpath=ancestor::label/..")
            research_windows = research.locator("xpath=ancestor::label/..")
            expect(standard_windows.get_by_text("5-hour window", exact=True)).to_be_visible(timeout=15_000)
            expect(standard_windows.get_by_text("88% remaining", exact=True)).to_be_visible()
            expect(standard_windows.get_by_text("Weekly", exact=True)).to_be_visible()
            expect(standard_windows.get_by_text("72% remaining", exact=True)).to_be_visible()
            expect(research_windows.get_by_text("Weekly", exact=True)).to_be_visible()
            expect(research_windows.get_by_text("63% remaining", exact=True)).to_be_visible()
            expect(research_windows.get_by_text("5-hour window", exact=True)).to_have_count(0)
            expect(standard_windows.get_by_text(re.compile(r"^Resets "))).to_have_count(2)
            expect(research_windows.get_by_text(re.compile(r"^Resets "))).to_have_count(1)

            build = routes.get_by_role("combobox", name="Build model", exact=True)
            for label in ("Build model", "Review model", "Repair model"):
                expect(routes.get_by_role("combobox", name=label, exact=True)).to_contain_text("Automatic")
            build.click()
            expect(page.get_by_role("option", name="fixture-reserve · Reserve account", exact=True)).to_have_count(0)
            page.get_by_role("option", name="fixture-research · Research account", exact=True).click()
            expect(build).to_contain_text("fixture-research · Research account")
            assert routes.evaluate("element => element.scrollWidth <= element.clientWidth + 1")
            routes.get_by_role("combobox", name="Repair model", exact=True).scroll_into_view_if_needed()
            screenshot(page, output / f"orbit-routing-editor-{width}.png")

            panel.get_by_role("button", name="Save draft", exact=True).click()
            expect(panel.get_by_role("heading", name=title, exact=True)).to_be_visible()
            show_routing(panel)
            saved = receipt(browser_context.request, origin, source)
            assert saved["revision"] == 1 and saved["approved_revision"] is None, saved
            saved_routing = routing_receipt(saved)
            updated_goal = "Keep empty lists safe and preserve all previously valid totals."
            updated = call_orbit_tool(browser_context, origin, checkout, source, {
                "project_id": saved["id"], "revision": saved["revision"], "plan": {
                    "title": title, "goal": updated_goal,
                    "tasks": [{key: task[key] for key in ("key", "title", "description", "depends")}
                              for task in saved["tasks"]],
                },
            })
            assert updated["schemas"] == ["sys_factory_plan"], updated
            assert updated["result"]["id"] == saved["id"] and updated["result"]["revision"] == 2, updated
            expect(panel.get_by_text(updated_goal, exact=True)).to_be_visible(timeout=15_000)
            show_routing(panel)
            edited = receipt(browser_context.request, origin, source)
            assert edited["id"] == saved["id"] and edited["approved_revision"] is None, edited
            assert routing_receipt(edited) == saved_routing

            queued = width == 390
            panel.get_by_role("button", name="Queue" if queued else "Send off", exact=True).click()
            flight = panel.get_by_role("navigation", name="Send offs").get_by_role("button", name=re.compile(r"^In flight"))
            expect(flight).to_have_attribute("aria-pressed", "true")
            panel.get_by_role("button", name=re.compile(r"^" + re.escape(title))).click()
            show_routing(panel).scroll_into_view_if_needed()
            screenshot(page, output / f"orbit-routing-approved-{width}.png")
            approved = receipt(browser_context.request, origin, source)
            assert (approved["id"], approved["status"], approved["approved_revision"]) == (
                saved["id"], "queued" if queued else "active", 2,
            ), approved
            assert routing_receipt(approved) == saved_routing
            if queued:
                panel.get_by_role("button", name="Run now", exact=True).click()
                panel.get_by_role("button", name=re.compile(r"^" + re.escape(title))).click()
                show_routing(panel)
                started = receipt(browser_context.request, origin, source)
                assert (started["status"], started["approved_revision"]) == ("active", 2), started
                assert routing_receipt(started) == saved_routing
        finally:
            page.close()

    check_width(context, 1540)
    mobile = browser.new_context(base_url=origin, storage_state=context.storage_state(),
                                 viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    try:
        check_width(mobile, 390)
    finally:
        mobile.close()
    print("Orbit preserved allowed accounts and a pinned builder through agent edits, Send off, and Queue at desktop and mobile widths.")
