"""Prove the chat-first handoff using the compiled host and the Factory fixture."""
import argparse
import contextlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from smoke_real_omnigent import FACTORY_ROOT, free_port, readiness, service


# The fixture has no model providers. Disable the pinned host's discovery before CLI or tool startup.
FIXTURE_PROVIDERS = """from unittest.mock import patch
patch("omnigent.onboarding.ambient._detect_providers_now", return_value=[]).start()
"""


def chat(request, origin, title, **session_fields):
    agents = request.get("/v1/agents")
    assert agents.ok and agents.json()["data"]
    created = request.post(
        "/v1/sessions", headers={"Origin": origin},
        data={"agent_id": agents.json()["data"][0]["id"], "title": title, **session_fields},
    )
    assert created.ok, created.status
    return created.json()["id"]


def chat_state(request, origin, session):
    result = request.post(
        f"/v1/extensions/factory-chat/{session}",
        headers={"Origin": origin, "X-Omnigent-Factory-Chat": "1"},
        data={"action": "state"},
    )
    assert result.ok, (result.status, result.text())
    return result.json()


def receipt(request, origin, session):
    return chat_state(request, origin, session)["projects"][0]


def draft_plan(page, panel, title, mode):
    page.get_by_role("button", name="Plan work").click(timeout=15_000)
    expect(panel).to_be_visible()
    panel.get_by_label("Title", exact=True).fill(title)
    panel.get_by_label("Plan", exact=True).fill(
        "Handle an empty order while preserving normal order totals. Check both behaviors independently."
    )
    if mode != "Single draft PR":
        panel.get_by_label("Mode", exact=True).click()
        page.get_by_role("option", name=mode, exact=True).click()
    if mode == "Bounded Auto":
        panel.get_by_role("checkbox", name="Stack dependent drafts").check()
    panel.get_by_role("button", name="Save plan").click()
    expect(panel.get_by_text("Revision 1", exact=True)).to_be_visible()


def screenshot(page, path):
    page.screenshot(path=path, animations="disabled")


def check_factory_sign_in(browser, context, origin, owner, password):
    """A real magic-link session can open chats and explicitly verify for Factory."""
    title = "Chat with an unverified Factory sign-in"
    source = chat(context.request, origin, title)
    minted = context.request.post("/auth/magic", headers={"Origin": origin})
    assert minted.ok, minted.status
    chat_path = f"/c/{source}"
    factory_chat_path = f"/v1/extensions/factory-chat/{source}"
    board_path = "/extensions/jomak.factory-board/home?view=claims"
    board_api = "/v1/extensions/factory-board"

    with browser.new_context(base_url=origin) as handoff:
        redeemed = handoff.request.get(minted.json()["redeem_url"], max_redirects=0)
        assert redeemed.status == 302
        assert handoff.request.get("/auth/me").ok
        assert handoff.request.get("/v1/me").ok
        page = handoff.new_page()
        sign_in_visits = []
        def record_sign_in(request):
            if request.is_navigation_request() and request.url.startswith(f"{origin}/login"):
                sign_in_visits.append(request.url)

        page.on("request", record_sign_in)

        with page.expect_response(f"{origin}{factory_chat_path}") as chat_response:
            page.goto(chat_path)
        assert chat_response.value.status == 401
        expect(page.get_by_test_id("sidebar-conversation-list").get_by_role("link", name=title)).to_be_visible()
        expect(page).to_have_url(f"{origin}{chat_path}")

        with page.expect_response(f"{origin}{board_api}") as board_response:
            page.goto(board_path)
        assert board_response.value.status == 401
        verify = page.get_by_role("link", name="Verify sign-in for Factory")
        expect(verify).to_be_visible()
        assert not sign_in_visits, "Factory 401s navigated to sign-in without user action"

        verify.click()
        expect(page).to_have_url(re.compile(r"/login\?reauth=1&return_to="))
        expect(page.locator("#login-username")).to_be_visible()
        expect(page.locator("#login-password")).to_be_visible()
        page.locator("#login-username").fill(owner)
        page.locator("#login-password").fill(password)
        with page.expect_response(f"{origin}{board_api}") as confirmed:
            page.get_by_role("button", name="Sign in", exact=True).click()
        assert confirmed.value.ok
        expect(page).to_have_url(f"{origin}{board_path}")
        expect(page.get_by_test_id("factory-board-surface").get_by_role("heading", name="Factory board")).to_be_visible()
        expect(verify).to_have_count(0)
        assert len(sign_in_visits) == 1, sign_in_visits


def settled_mobile_drawer(page, drawer):
    expect(drawer).to_have_attribute("data-state", "open")
    page.wait_for_function("""() => {
        const bounds = document.querySelector('[data-testid="factory-chat-drawer"]')?.getBoundingClientRect();
        return bounds && Math.abs(bounds.left) < 1 && Math.abs(bounds.right - window.innerWidth) < 1;
    }""")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")


def check_mobile_work_list(browser, context, origin):
    source = chat(context.request, origin, "Mobile Factory work list")
    project_title, task_title = "P" * 100, "T" * 100
    path = f"/v1/extensions/factory-chat/{source}"
    headers = {"Origin": origin, "X-Omnigent-Factory-Chat": "1"}
    other = context.request.post(path, headers=headers, data={"action": "stage", "plan": {
        "title": "Another project", "goal": "Check the project picker", "mode": "plan",
    }})
    assert other.ok, (other.status, other.text())
    staged = context.request.post(path, headers=headers, data={"action": "stage", "plan": {
        "title": project_title, "goal": "Check a long project and task title", "mode": "pr",
        "tasks": [{"key": "totals", "title": task_title, "description": "Preserve existing totals."}],
    }})
    assert staged.ok, (staged.status, staged.text())
    project = staged.json()["projects"][0]
    sent = context.request.post(path, headers=headers, data={
        "action": "send", "project_id": project["id"], "revision": project["revision"],
    })
    assert sent.ok, (sent.status, sent.text())

    for width in (390, 320):
        for theme in ("light", "dark"):
            mobile = browser.new_context(base_url=origin, storage_state=context.storage_state(),
                                         viewport={"width": width, "height": 844}, is_mobile=True,
                                         has_touch=True, color_scheme=theme)
            try:
                mobile.add_init_script(f"localStorage.setItem('omnigent:theme', '{theme}')")
                page = mobile.new_page()
                page.goto(f"/c/{source}")
                page.wait_for_function("dark => document.documentElement.classList.contains('dark') === dark",
                                       arg=theme == "dark")
                cockpit = page.get_by_test_id("factory-chat-cockpit")
                work = cockpit.locator("details")
                work.locator("summary").press("Enter")
                row = work.get_by_role("button", name=re.compile(project_title))
                expect(row).to_contain_text(task_title)

                def fits(label, locator):
                    expect(locator).to_be_visible()
                    scroll, client = locator.evaluate("node => [node.scrollWidth, node.clientWidth]")
                    assert scroll <= client, f"{label} in {theme} at {width}px: {scroll}px content / {client}px box"

                fits("expanded work list", work)
                fits("work row", row)
                row.press("Enter")
                drawer = page.get_by_test_id("factory-chat-drawer")
                settled_mobile_drawer(page, drawer)
                heading = drawer.get_by_role("heading", name=project_title, exact=True)
                fits("drawer project title", heading)
                picker = drawer.get_by_role("combobox", name="Project in this chat")
                fits("drawer project picker", picker)
                picker.click()
                option = page.get_by_role("option", name=project_title, exact=True)
                fits("project option", option)
                menu = page.get_by_role("listbox")
                fits("open project picker", menu)
                menu_box = menu.bounding_box()
                assert menu_box and menu_box["x"] >= 0 and menu_box["x"] + menu_box["width"] <= width
                page.keyboard.press("Escape")
                fits("drawer task title", drawer.locator("ol > li").filter(has_text=task_title))
                run_heading = drawer.get_by_role("heading", name=task_title, exact=True)
                fits("drawer run title", run_heading)
                fits("drawer run header", run_heading.locator(".."))
                fits("scrolling drawer body", heading.locator("xpath=ancestor::div[contains(@class,'overflow-y-auto')][1]"))
                if width == 390:
                    page.route("**" + path, lambda route: route.fulfill(status=503, json={"detail": "Unavailable"}))
                    expect(drawer.get_by_role("alert")).to_contain_text("Factory status unconfirmed", timeout=18_000)
                    fits("unconfirmed project title", drawer.get_by_text(project_title, exact=True))
                    fits("unconfirmed run title", drawer.get_by_role("heading", name=task_title, exact=True))
                    page.unroute("**" + path)
                    drawer.get_by_role("button", name="Retry refresh").click()
                    expect(heading).to_be_visible()
                page.keyboard.press("Escape")
                expect(row).to_be_focused()
                fits("receipt title", cockpit.get_by_text(project_title, exact=True))
                fits("receipt status", cockpit.get_by_test_id("factory-chat-phase"))
            finally:
                mobile.close()


def check_replay_actions(context, project, run, output):
    page = context.new_page()
    requests = []

    def live_snapshot(route):
        payload = route.request.post_data_json
        if payload["operation"] == "state":
            response = route.fetch()
            assert response.ok
            snapshot = response.json()
            snapshot["backend"] = "live"
            route.fulfill(response=response, json=snapshot)
        else:
            if payload["operation"] in ("replay", "proposal"):
                requests.append(payload)
            route.continue_()

    try:
        # Keep the real owner bridge, stored verification events and replay writes.
        # Only the presentation mode changes, so a live click cannot pass via the demo fallback.
        page.route("**/v1/extensions/factory-board", live_snapshot)
        query = f"project={project['id']}&run={run['id']}"
        route = "/extensions/jomak.factory-board/home"
        page.goto(f"{route}?view=projects&{query}")
        surface = page.get_by_test_id("factory-board-surface")
        replay = surface.get_by_role("button", name="Replay candidates", exact=True)
        expect(replay).to_be_visible()
        surface.get_by_role("button", name=re.compile("^replay$", re.I)).click()
        expect(surface.get_by_role("button", name="Run demo replay")).to_have_count(0)
        replay.click()
        record = surface.get_by_role("article").filter(has=page.get_by_role("heading", name=run["title"]))
        expect(record.get_by_text(run["candidate_sha"], exact=True)).to_be_visible()
        expect(record.get_by_text("Clean control", exact=False)).to_be_visible()
        expect(record.get_by_role("link", name="Open run")).to_have_attribute("href", f"{route}?view=projects&{query}")
        expect(record.get_by_role("link", name="Source chat", exact=True)).to_have_attribute(
            "href", f"/c/{project['source_session']}?{query}")
        assert requests == [{"operation": "replay", "body": {"run_id": run["id"]}}]
        screenshot(page, output / "live-candidate-replay.png")
        def is_proposal(response):
            return (response.url.endswith("/v1/extensions/factory-board") and
                    response.request.post_data_json.get("operation") == "proposal")

        with page.expect_response(is_proposal) as created:
            record.get_by_role("button", name="Draft improvement plan").click()
        assert created.value.ok
        plan_id = created.value.json()["id"]
        assert requests[1]["operation"] == "proposal" and requests[1]["id"]
        expect(page).to_have_url(re.compile(rf"view=projects&project={plan_id}$"))
        expect(surface.get_by_role("heading", name="Preserve the verified improvement", level=3)).to_be_visible()

        page.unroute("**/v1/extensions/factory-board", live_snapshot)
        page.goto(f"{route}?view=replay")
        with page.expect_request(lambda request: request.url.endswith("/v1/extensions/factory-board")
                                 and request.post_data_json.get("operation") == "replay") as demo:
            surface.get_by_role("button", name="Run demo replay", exact=True).click()
        assert demo.value.post_data_json == {"operation": "replay", "body": {}}
        expect(surface.get_by_role("heading", name="Preserve non-empty order totals")).to_be_visible()
    finally:
        page.close()


def check_source_keyboard_navigation(context, origin, source, project):
    first, second = [task["run"] for task in project["tasks"][:2]]
    path = f"/c/{source}?project={project['id']}"
    for mobile in (False, True):
        page = context.new_page()
        try:
            if mobile:
                page.set_viewport_size({"width": 390, "height": 844})
            panel = page.get_by_test_id("factory-chat-drawer" if mobile else "factory-chat-side-panel")
            cockpit = page.get_by_test_id("factory-chat-cockpit")
            work = cockpit.locator("summary")
            row = cockpit.get_by_role("button", name=re.compile(re.escape(second["title"])))

            def close():
                if mobile:
                    settled_mobile_drawer(page, panel)
                    page.keyboard.press("Escape")
                    expect(panel).to_have_attribute("data-state", "closed")
                else:
                    panel.get_by_role("button", name="Close Factory plan").press("Enter")
                    expect(panel).to_have_count(0)

            for target in [first["id"]] + ["invalid"] * (8 if mobile else 1):
                page.goto(f"{path}&run={target}")
                if target == "invalid":
                    expect(panel.get_by_text("Selected run unavailable", exact=True)).to_be_visible()
                close()
                work.press("Enter")
                row.press("Enter")
                expect(page).to_have_url(origin + path + "&run=" + second["id"])
                expect(panel.get_by_role("heading", name=second["title"], exact=True)).to_be_visible()
                close()
                expect(row).to_be_focused()
                if target == "invalid":
                    page.go_back()
                    expect(page).to_have_url(origin + path + "&run=invalid")
                    expect(panel.get_by_text("Selected run unavailable", exact=True)).to_be_visible()
                    close()
                    expect(work).to_be_focused()
                    expect(cockpit.get_by_role("button", name="Open review")).to_have_count(0)
        finally:
            page.close()

    page = context.new_page()
    try:
        page.goto(path + "&run=" + first["id"])
        panel = page.get_by_test_id("factory-chat-side-panel")
        panel.get_by_role("button", name="Plan follow-up").click()
        panel.get_by_label("Title", exact=True).fill("Follow-up from explicit run")
        panel.get_by_role("button", name="Save plan").click()
        heading = panel.get_by_role("heading", name="Follow-up from explicit run", exact=True)
        expect(heading).to_be_visible()
        staged = receipt(context.request, origin, source)
        assert staged["id"] != project["id"] and staged["approved_revision"] is None
        expect(page).to_have_url(f"{origin}/c/{source}?project={staged['id']}")
        page.reload()
        expect(heading).to_be_visible()
        expect(panel.get_by_role("button", name="Send off")).to_be_visible()
    finally:
        page.close()


def manual_auto_intake(request, origin, page, panel):
    source = chat(request, origin, "Manual task intake")
    staged = request.post(
        f"/v1/extensions/factory-chat/{source}",
        headers={"Origin": origin, "X-Omnigent-Factory-Chat": "1"},
        data={"action": "stage", "plan": {
            "title": "Manual task intake", "goal": "Maintain order processing", "mode": "auto", "max_tasks": 2,
            "tasks": [{"key": "totals", "title": "Fix totals", "description": "Keep non-empty totals."}],
        }},
    )
    assert staged.ok, (staged.status, staged.text())
    project_id = staged.json()["projects"][0]["id"]
    page.goto(f"/c/{source}?project={project_id}")
    expect(panel).to_be_visible()
    add = panel.get_by_role("button", name="Add intake task")
    expect(add).to_have_count(0)
    panel.get_by_role("button", name="Send off").click()
    expect(add).to_be_visible()
    current_run = receipt(request, origin, source)["tasks"][0]["run"]
    page.goto(f"/c/{source}?project={project_id}&run={current_run['id']}")

    add.click()
    form = panel.get_by_role("form", name="Add intake task")
    form.get_by_label("Source reference").fill("issue-42")
    form.get_by_role("button", name="Cancel").click()
    expect(form).to_have_count(0)
    assert len(receipt(request, origin, source)["tasks"]) == 1

    add.click()
    form.get_by_label("Source reference").fill("issue-42")
    form.get_by_label("Task key").fill("names")
    form.get_by_label("Title", exact=True).fill("Clean order names")
    form.get_by_label("Description").fill("Normalize names while preserving existing orders.")
    form.get_by_label("Dependency keys").fill("totals")
    form.get_by_role("button", name="Queue task").click()
    expect(panel.get_by_text("Queued names.", exact=True)).to_be_visible()
    expect(add).to_have_count(0)
    project = receipt(request, origin, source)
    first, added = project["tasks"]
    assert first["key"] == "totals" and added["key"] == "names"
    assert added["depends"] == ["totals"] and added["run"]["state"] == "queued"
    assert project["approved_revision"] == 1
    expect(page).to_have_url(f"{origin}/c/{source}?project={project_id}")
    page.reload()
    expect(panel.get_by_role("heading", name="Clean order names", exact=True)).to_be_visible()


def check_editor_focus_after_poll(context, origin):
    for width, outcome in ((1540, "restore"), (390, "restore"), (1540, "leave"), (390, "denied")):
        session = chat(context.request, origin, f"Plan keyboard recovery {width} {outcome}")
        endpoint = f"/v1/extensions/factory-chat/{session}"
        page = context.new_page()
        page.set_viewport_size({"width": width, "height": 1000 if width == 1540 else 844})
        surface = page.get_by_test_id("factory-chat-side-panel" if width == 1540 else "factory-chat-drawer")
        draft = "Preserve the selected words in this unsent plan."
        writes = []
        reject = True

        def poll(route):
            nonlocal reject
            action = route.request.post_data_json
            if action != {"action": "state"}:
                writes.append(action)
                route.abort()
            elif reject:
                reject = False
                route.fulfill(status=503, json={"detail": "Temporary owner poll failure"})
            elif outcome == "denied":
                route.fulfill(status=403, json={"detail": "Owner authorization lost"})
            else:
                route.continue_()

        def state_response(response):
            return response.url.endswith(endpoint) and response.request.post_data_json == {"action": "state"}

        try:
            page.goto(f"/c/{session}")
            page.get_by_role("button", name="Plan work", exact=True).press("Enter", timeout=18_000)
            plan = surface.get_by_label("Plan", exact=True)
            plan.fill(draft)
            for _ in range(6):
                plan.press("ArrowLeft")
            for _ in range(5):
                plan.press("Shift+ArrowLeft")
            selection = plan.evaluate("(el) => [el.selectionStart, el.selectionEnd, el.selectionDirection]")
            assert selection[0] < selection[1]
            expect(plan).to_be_focused()
            page.route("**" + endpoint, poll)
            expect(surface.get_by_role("alert").filter(has_text="Factory status unconfirmed")).to_be_visible(
                timeout=18_000,
            )
            expect(surface).to_be_visible()
            expect(plan).to_have_count(0)
            expect(surface.get_by_role("button", name="Save plan")).to_have_count(0)
            retry = surface.get_by_role("button", name="Retry refresh")
            expect(retry).to_be_focused()
            if outcome == "leave":
                tab = surface.get_by_role("button", name="Plan and runs")
                tab.click()
                expect(tab).to_be_focused()
            with page.expect_response(state_response) as refreshed:
                retry.press("Enter")
            assert not reject and not writes
            if outcome == "denied":
                assert refreshed.value.status == 403
                expect(surface).to_have_count(0)
                expect(plan).to_have_count(0)
                continue
            assert refreshed.value.ok
            expect(plan).to_have_value(draft)
            if outcome == "restore":
                expect(plan).to_be_focused()
                assert plan.evaluate("(el) => [el.selectionStart, el.selectionEnd, el.selectionDirection]") == selection
            else:
                expect(plan).not_to_be_focused()
        finally:
            page.close()


def check_async_chat_mutations(context, origin, factory_root):
    if str(FACTORY_ROOT) not in sys.path:
        sys.path.insert(0, str(FACTORY_ROOT))
    from factory.engine import Controller, QUESTION_ERROR
    from factory.gitops import git

    request = context.request
    headers = {"Origin": origin, "X-Omnigent-Factory-Chat": "1"}
    source = chat(request, origin, "Chat mutation scope")
    path = f"/v1/extensions/factory-chat/{source}"
    page = context.new_page()
    panel = page.get_by_test_id("factory-chat-side-panel")

    def submit(action, **fields):
        response = request.post(path, headers=headers, data={"action": action, **fields})
        assert response.ok, (response.status, response.text())
        return response.json()

    def approve(title, mode):
        project = submit("stage", plan={
            "title": title, "goal": "Preserve order totals", "mode": mode, "tasks": [
                {"key": "totals", "title": "Fix totals", "description": "Keep non-empty totals."},
            ],
        })["projects"][0]
        submit("send", project_id=project["id"], revision=project["revision"])
        if mode != "plan":
            submit("pause", project_id=project["id"])
        return project["id"]

    def fill_intake(source_ref, title, key):
        panel.get_by_role("button", name="Add intake task").click()
        form = panel.get_by_role("form", name="Add intake task")
        form.get_by_label("Source reference").fill(source_ref)
        form.get_by_label("Task key").fill(key)
        form.get_by_label("Title", exact=True).fill(title)
        form.get_by_label("Description").fill("Preserve existing orders.")
        return form

    try:
        first, second = "First approved Auto", "Second approved Auto"
        first_id, second_id = approve(first, "auto"), approve(second, "auto")
        approve("Approved Plan only", "plan")
        page.goto(f"/c/{source}")
        page.get_by_role("button", name="Open plan", exact=True).click(timeout=15_000)
        picker = panel.get_by_role("combobox", name="Project in this chat")

        def pick(title):
            picker.click()
            page.get_by_role("option", name=title, exact=True).click()

        held = []
        hold = {}

        def hold_response(route):
            action = route.request.post_data_json
            if hold and all(action.get(key) == value for key, value in hold.items()):
                held.append((route, route.fetch() if action["action"] != "answer" else None))
            else:
                route.continue_()

        def release(status):
            assert len(held) == 1 and held[0][1].status == status
            route, response = held.pop()
            hold.clear()
            route.fulfill(response=response)

        def state_response(response):
            return response.url.endswith(path) and response.request.post_data_json == {"action": "state"}

        page.route("**" + path, hold_response)
        hold.update(action="intake", project_id=first_id)
        pick(first)
        intake = fill_intake("ticket-a", "A accepted task", "names")
        intake.get_by_role("button", name="Queue task").click()
        expect(intake.get_by_label("Title", exact=True)).to_be_disabled()
        pick(second)
        draft = fill_intake("ticket-b", "B typed while A waits", "names")
        with page.expect_response(state_response):
            release(200)
        expect(panel.get_by_role("heading", name="B typed while A waits")).to_have_count(0)
        expect(draft.get_by_label("Title", exact=True)).to_have_value("B typed while A waits")
        expect(picker).to_contain_text(second)
        draft.get_by_role("button", name="Queue task").click()
        expect(panel.get_by_role("heading", name="B typed while A waits")).to_be_visible()

        # An older successful response cannot replace the newer snapshot from another project.
        hold.update(action="intake", project_id=first_id)
        pick(first)
        old = fill_intake("ticket-a2", "A second task", "tags")
        old.get_by_role("button", name="Queue task").click()
        expect(old.get_by_label("Title", exact=True)).to_be_disabled()
        pick(second)
        newer = fill_intake("ticket-b2", "B newer successful task", "tags")
        newer.get_by_role("button", name="Queue task").click()
        new_heading = panel.get_by_role("heading", name="B newer successful task")
        expect(new_heading).to_be_visible()
        with page.expect_response(state_response):
            release(200)
        expect(new_heading).to_be_visible()
        expect(picker).to_contain_text(second)

        hold.update(action="intake", project_id=first_id)
        pick(first)
        failed = fill_intake("github:42", "Rejected source scope", "tags")
        failed.get_by_role("button", name="Queue task").click()
        expect(failed.get_by_label("Title", exact=True)).to_be_disabled()
        pick(second)
        next_draft = fill_intake("ticket-b3", "B retains its draft after A fails", "tags")
        release(422)
        expect(next_draft.get_by_label("Title", exact=True)).to_have_value("B retains its draft after A fails")
        expect(panel.get_by_role("alert")).to_have_count(0)

        # Put the second project into the same durable question state a live worker records.
        controller = Controller(factory_root)
        question = "Which order totals should be preserved?"
        question_id = "87" * 6
        with controller.connect(True) as db:
            run = db.execute("SELECT * FROM runs WHERE project_id=? AND task_key='totals'", (second_id,)).fetchone()
            base = git(controller.repo, "rev-parse", "demo-base")
            db.execute("UPDATE runs SET state='needs_you',base_sha=?,error=? WHERE id=?",
                       (base, QUESTION_ERROR, run["id"]))
            controller.event(db, run["id"], "question", QUESTION_ERROR, question=question, question_id=question_id,
                             workspace_sha=base, attempt=run["attempt"], round=run["round"])
        page.goto(f"/c/{source}?project={second_id}&run={run['id']}")
        answer = panel.get_by_role("textbox", name=question)
        answer.fill("Preserve existing non-empty totals.")
        intake = fill_intake("ticket-after-poll", "Keep the unsent intake task", "poll-draft")
        intake.get_by_label("Dependency keys").fill("totals")
        answer.press("End")
        answer.press("Shift+ArrowLeft")
        answer_selection = answer.evaluate("(el) => [el.selectionStart, el.selectionEnd]")
        writes = []
        reject_poll = True

        def fail_owner_poll(route):
            nonlocal reject_poll
            action = route.request.post_data_json
            if action == {"action": "state"} and reject_poll:
                reject_poll = False
                route.fulfill(status=503, json={"detail": "Temporary owner poll failure"})
                return
            if action != {"action": "state"}:
                writes.append(action)
            route.fallback()

        page.route("**" + path, fail_owner_poll)
        try:
            expect(panel.get_by_role("alert").filter(has_text="Factory status unconfirmed")).to_be_visible(
                timeout=18_000,
            )
            expect(answer).to_have_count(0)
            expect(panel.get_by_role("button", name="Send answer")).to_have_count(0)
            expect(intake).to_have_count(0)
            expect(panel.get_by_role("button", name="Add intake task")).to_have_count(0)
            retry = panel.get_by_role("button", name="Retry refresh")
            expect(retry).to_be_focused()
            with page.expect_response(state_response) as retried:
                retry.press("Enter")
            assert retried.value.ok and not reject_poll and not writes
            expect(answer).to_have_value("Preserve existing non-empty totals.")
            expect(answer).to_be_focused()
            assert answer.evaluate("(el) => [el.selectionStart, el.selectionEnd]") == answer_selection
            expect(intake.get_by_label("Title", exact=True)).to_have_value("Keep the unsent intake task")
            expect(intake.get_by_label("Source reference")).to_have_value("ticket-after-poll")
            expect(intake.get_by_label("Task key")).to_have_value("poll-draft")
            expect(intake.get_by_label("Description")).to_have_value("Preserve existing orders.")
            expect(intake.get_by_label("Dependency keys")).to_have_value("totals")
        finally:
            page.unroute("**" + path, fail_owner_poll)

        hold.update(action="answer", question_id=question_id)
        panel.get_by_role("button", name="Send answer").click()
        expect(answer).to_be_disabled()
        pick(first)
        pick(second)
        expect(answer).to_be_disabled()
        assert len(held) == 1 and held[0][1] is None
        held.pop()[0].continue_()
        hold.clear()
        expect(answer).to_have_count(0)
        accepted = controller.detail(run["id"])
        assert any(event["kind"] == "answer" and
                   event["data"]["answer"] == "Preserve existing non-empty totals." for event in accepted["events"])

        # Use the real owner-scoped bridge with a synthetic account catalog. No provider is called.
        with controller.connect(True) as db:
            current = controller.row(db, "runs", run["id"])
            db.execute("UPDATE runs SET state='needs_you',error=? WHERE id=?",
                       ("Synthetic subscription limit", run["id"]))
            controller.event(db, run["id"], "account_pause", "Synthetic subscription limit",
                             route_id="included", attempt=current["attempt"], round=current["round"],
                             workspace_sha=base, stage="build")
        reject_account_poll = False
        account_writes = []

        def checkpoint_state(route):
            nonlocal reject_account_poll
            action = route.request.post_data_json
            if action.get("action") == "account_resume":
                account_writes.append(action)
                route.abort()
                return
            if action != {"action": "state"}:
                route.fallback()
                return
            if reject_account_poll:
                reject_account_poll = False
                route.fulfill(status=503, json={"detail": "Temporary checkpoint poll failure"})
                return
            response = route.fetch()
            assert response.ok
            payload = response.json()
            payload["accounts"] = {"accounts": [
                {"id": "included", "label": "Fixture subscription", "kind": "subscription",
                 "status": "connected", "limit_status": "reported", "limits": []},
                {"id": "synthetic-paid", "label": "Fixture paid route", "kind": "paid",
                 "status": "available", "limit_status": "reported", "limits": []},
            ]}
            route.fulfill(response=response, json=payload)

        page.route("**" + path, checkpoint_state)
        try:
            page.goto(f"/c/{source}?project={second_id}&run={run['id']}")
            account_picker = panel.get_by_role("combobox", name="Resume using")
            account_picker.click()
            page.get_by_role("option", name="Fixture paid route · Billed", exact=True).click()
            budget = panel.get_by_role("spinbutton", name="Approved spend cap (USD cents)")
            budget.fill("137")
            reject_account_poll = True
            expect(panel.get_by_role("alert").filter(has_text="Factory status unconfirmed")).to_be_visible(
                timeout=18_000,
            )
            expect(account_picker).to_have_count(0)
            expect(budget).to_have_count(0)
            expect(panel.get_by_role("button", name="Approve cap and resume")).to_have_count(0)
            with page.expect_response(state_response) as retried:
                panel.get_by_role("button", name="Retry refresh").click()
            assert retried.value.ok and not reject_account_poll and not account_writes
            expect(account_picker).to_contain_text("Fixture paid route")
            expect(budget).to_have_value("137")
            expect(panel.get_by_role("button", name="Approve cap and resume")).to_be_visible()
            assert not account_writes
        finally:
            page.unroute("**" + path, checkpoint_state)
    finally:
        page.close()


def check_owner_publish(context, origin, output):
    source = chat(context.request, origin, "Review before publishing")
    path = f"/v1/extensions/factory-chat/{source}"
    base_sha, head_sha = "a" * 40, "b" * 40
    project_id, run_id = "7" * 12, "8" * 12
    check = {"name": "Test application", "code": 0}
    diff = "diff --git a/example.py b/example.py\n@@ -1 +1 @@\n-old_value\n+new_value\n"
    review = {"login": "Jomak-x", "base_sha": base_sha, "candidate_sha": head_sha,
              "changed_files": ["example.py"], "truncated": False, "diff": diff}
    run = {"id": run_id, "title": "Check example output", "round": 1, "state": "ready_to_publish",
           "base_sha": base_sha, "candidate_sha": head_sha, "publish_review": review,
           "events": [{"kind": "verification", "message": "Independent checks passed",
                       "data": {"base_sha": base_sha, "candidate_sha": head_sha,
                                "passed": True, "candidate": [check]}}]}
    project = {"id": project_id, "title": "Review example output", "goal": "Check output",
               "revision": 1, "approved_revision": 1, "status": "paused", "mode": "pr",
               "profile": "default", "stack": False, "max_tasks": 1, "max_rounds": 2, "max_minutes": 15,
               "tasks": [{"key": "example", "title": run["title"], "depends": [], "run": run}]}
    writes = []

    def simulate_publisher(route):
        action = route.request.post_data_json
        if action.get("action") != "state":
            writes.append(action)
            assert action == {"action": "publish_as_user", "project_id": project_id,
                              "run_id": run_id, "candidate_sha": head_sha}, action
            del run["publish_review"]
            run.update(state="draft", pr={"number": 42, "url": "https://github.com/example/repo/pull/42",
                       "state": "open", "is_draft": True, "base_sha": base_sha, "commit": head_sha,
                       "author_login": "Jomak-x", "ci_required": True, "ci": "passed",
                       "ci_checks": [{"name": "Application", "app_id": 15368, "state": "passed"}]})
        route.fulfill(json={"backend": "live", "projects": [project]})

    page = context.new_page()
    page.route("**" + path, simulate_publisher)
    try:
        page.goto(f"/c/{source}")
        page.get_by_role("button", name="Review changes", exact=True).click()
        panel = page.get_by_test_id("factory-chat-side-panel")
        publish = panel.get_by_role("button", name="Publish as Jomak-x", exact=True)
        expect(publish).to_have_count(0)
        panel.get_by_text("Review diff", exact=True).press("Enter")
        expect(panel.get_by_label("Candidate diff")).to_contain_text("+new_value")
        expect(publish).to_be_disabled()
        assert not writes

        project["status"] = "active"
        review["candidate_sha"] = "c" * 40
        page.reload()
        expect(panel.get_by_role("heading", name=run["title"])).to_be_visible()
        expect(panel.get_by_text("Review diff", exact=True)).to_have_count(0)
        expect(publish).to_have_count(0)
        assert not writes

        review["candidate_sha"] = head_sha
        page.reload()
        panel.get_by_text("Review diff", exact=True).press("Enter")
        expect(panel.get_by_label("Candidate diff")).to_contain_text("+new_value")
        expect(publish).to_be_enabled()
        screenshot(page, output / "chat-owner-publish.png")
        publish.click()
        expect(panel.get_by_text("Draft PR #42 · By Jomak-x · CI passed", exact=False)).to_be_visible()
        assert len(writes) == 1
    finally:
        page.close()


def check_selected_sendoff_workers(browser, context, origin, output, *, baseline=False):
    source = chat(context.request, origin, "Order validation", labels={"factory_chat_mode": "orbit"})
    project_id, run_id = "1" * 12, "2" * 12
    base_sha, candidate_sha = "a" * 40, "b" * 40
    route_label = "fixture-" + "included-subscription-" * 4 + "builder"
    model = "example/" + "model-with-a-long-identifier-" * 3 + "v2"
    digest = "sha256:" + "d" * 64
    error = "The workspace needs attention. You can take over the saved candidate."
    builder = chat(context.request, origin, "Builder orders",
                   labels={"factory_source_chat": source, "factory_worker_role": "builder"})
    reviewer = chat(context.request, origin, "Reviewer orders",
                    labels={"factory_source_chat": source, "factory_worker_role": "reviewer"})
    builder_path = f"/v1/sessions/{builder}?include_items=false&include_liveness=false&include_usage=false"
    builder_session = context.request.get(builder_path)
    assert builder_session.ok, builder_session.status
    builder_status = {**builder_session.json(), "status": "running"}
    run = {
        "id": run_id, "title": "Validate order totals", "round": 1, "attempt": 0, "state": "build",
        "base_sha": base_sha, "candidate_sha": candidate_sha, "error": error, "processing_ms": 91000,
        "events": [
            {"kind": "account_route", "message": "Selected the approved review route",
             "data": {"route_id": "fixture-review", "role": "reviewer", "round": 0,
                      "attempt": 0, "model": "example/reviewer"}},
            {"kind": "session", "message": "Opened reviewer session",
             "data": {"url": f"/c/{reviewer}", "role": "reviewer", "stage": "review", "round": 0,
                      "attempt": 0, "model": "example/reviewer", "activity": {
                          "total_tokens": 24000, "context_tokens": 20000, "context_window": 100000}}},
            {"kind": "account_route", "message": "Selected the approved model route",
             "data": {"route_id": route_label, "role": "builder", "round": 1, "attempt": 0, "model": model}},
            {"kind": "session", "message": "Opened builder session",
             "created_at": "2026-01-01T12:00:00Z",
             "data": {"url": f"/c/{builder}", "role": "builder", "stage": "build", "round": 1, "attempt": 0,
                      "model": model, "skills": [{"name": "unslop-ui-review", "digest": digest}],
                      "activity": {"total_tokens": 54000, "context_tokens": 50000, "context_window": 100000,
                                   "input_tokens": 50000, "cached_input_tokens": 32000, "output_tokens": 4000,
                                   "tool_calls": 9, "commands": 7, "patches": 2,
                                   "active_tool": "commandExecution"}}},
            {"kind": "verification", "message": "Independent checks passed",
             "data": {"base_sha": base_sha, "candidate_sha": candidate_sha, "passed": True,
                      "candidate": [{"name": "Offline unit check", "code": 0}]}},
            {"kind": "account_budget_grant", "message": "Approved cap increase",
             "data": {"previous_cap_cents": 300, "approved_cap_cents": 500}},
        ],
    }
    project = {"id": project_id, "title": "Validate order totals", "goal": "Check order totals",
               "revision": 1, "approved_revision": 1, "status": "active", "mode": "pr",
               "profile": "default", "stack": False, "max_tasks": 1, "max_rounds": 2, "max_minutes": 15,
               "tasks": [{"key": "orders", "title": run["title"], "depends": [], "run": run}]}

    for width, height in ((1540, 1000), (390, 844), (320, 844)):
        mobile = width < 500
        writes = []

        def factory_state(route):
            action = route.request.post_data_json
            if action["action"] != "state":
                writes.append(action)
            current = {**project, "tasks": [{**project["tasks"][0],
                       "run": {**run, "state": "stopping" if writes else "build"}}]}
            route.fulfill(json={"backend": "live", "projects": [current]})

        with browser.new_context(base_url=origin, storage_state=context.storage_state(),
                                 viewport={"width": width, "height": height},
                                 is_mobile=mobile, has_touch=mobile) as device:
            page = device.new_page()
            page.clock.set_fixed_time("2026-01-01T12:03:35Z")
            page.route(f"**/v1/extensions/factory-chat/{source}", factory_state)
            page.route(f"**{builder_path}", lambda route: route.fulfill(json=builder_status))
            selected = f"/c/{source}?project={project_id}&run={run_id}"
            page.goto(selected)
            panel = page.get_by_test_id("factory-orbit-cockpit")
            expect(panel.get_by_role("heading", name=project["title"])).to_be_visible(timeout=20_000)
            expect(panel.get_by_text("Building", exact=True)).to_be_visible()
            progress = panel.get_by_role("list", name="Run progress")
            expect(progress.locator('[aria-current="step"]')).to_have_text("Build")
            expect(panel.get_by_text(error, exact=True)).to_be_visible()
            expect(panel.get_by_text("Independent checks passed", exact=False)).to_be_visible()
            expect(panel.get_by_text("Approved Neon cap increase from $3 to $5.")).to_be_visible()
            expect(panel.get_by_text("Processing time · 1m 31s")).to_be_visible()
            workers = panel.get_by_role("region", name="Worker sessions")
            builder_row, reviewer_row = (workers.get_by_role("listitem").nth(i) for i in range(2))
            builder_link = builder_row.get_by_role("link", name="Builder · round 2")
            reviewer_link = reviewer_row.get_by_role("link", name="Reviewer", exact=True)
            expect(builder_row.get_by_text("Running", exact=True)).to_be_visible()
            expect(builder_link).to_have_attribute("href", f"/c/{builder}")
            expect(reviewer_link).to_have_attribute("href", f"/c/{reviewer}")
            builder_meter = builder_row.get_by_role("meter", name="Builder context")
            reviewer_meter = reviewer_row.get_by_role("meter", name="Reviewer context")
            expect(builder_meter).to_have_attribute("aria-valuenow", "50")
            expect(builder_meter).to_have_attribute("aria-valuetext", "50,000 / 100,000 context")
            expect(reviewer_meter).to_have_attribute("aria-valuenow", "20")
            expect(builder_row.get_by_text("54,000 tokens", exact=True)).to_be_visible()
            expect(reviewer_row.get_by_text("24,000 tokens", exact=True)).to_be_visible()
            takeover = panel.get_by_role("button", name="Take over", exact=True)
            expect(takeover).to_be_enabled()
            workers.scroll_into_view_if_needed()
            screenshot(page, output / f"sendoff-workers-{width}.png")
            if baseline:
                continue

            summary = builder_row.locator("summary")
            expect(summary).to_have_text("Builder details")
            route = builder_link.get_by_text(route_label, exact=True)
            expect(route).to_be_visible()
            model_text = builder_row.get_by_text(f"{model} · configured", exact=True)
            expect(model_text).to_be_hidden()
            primary_tokens = builder_row.get_by_text("54,000 tokens", exact=True)
            assert route.bounding_box()["y"] < primary_tokens.bounding_box()["y"] < summary.bounding_box()["y"]
            for meter, fraction in ((builder_meter, 0.5), (reviewer_meter, 0.2)):
                assert abs(meter.locator("> div").bounding_box()["width"] -
                           meter.bounding_box()["width"] * fraction) <= 1
            if not mobile:
                assert abs(primary_tokens.bounding_box()["x"] -
                           reviewer_row.get_by_text("24,000 tokens", exact=True).bounding_box()["x"]) <= 1
                assert builder_meter.bounding_box()["x"] > primary_tokens.bounding_box()["x"]
                assert abs(builder_meter.bounding_box()["x"] - reviewer_meter.bounding_box()["x"]) <= 1
                builder_link.focus()
                page.keyboard.press("Tab")
                expect(summary).to_be_focused()
                assert summary.evaluate("(el) => getComputedStyle(el).outlineStyle") != "none"
                page.keyboard.press("Enter")
            else:
                summary.tap()
            expect(model_text).to_be_visible()
            expect(builder_row.get_by_text(digest, exact=True)).to_be_visible()
            expect(builder_row.get_by_text("50,000 input · 32,000 cached input · 4,000 output")).to_be_visible()
            expect(builder_row.get_by_text("Commands 7 · Patches 2 · Subagents started 0")).to_be_visible()
            expect(builder_row.get_by_text("Running a command", exact=True)).to_be_visible()
            for wrapped in (route, model_text):
                assert wrapped.evaluate("(el) => el.scrollWidth <= el.clientWidth + 1")
            assert workers.evaluate("(el) => el.scrollWidth <= el.clientWidth + 1")
            assert panel.evaluate("(el) => el.scrollWidth <= el.clientWidth + 1")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
            if mobile:
                summary.tap()
            else:
                expect(summary).to_be_focused()
                page.keyboard.press("Space")
                expect(summary).to_be_focused()
                page.keyboard.press("Tab")
                expect(reviewer_link).to_be_focused()
            expect(model_text).to_be_hidden()

            checks = panel.get_by_text("Checks and commit", exact=True)
            if mobile:
                checks.tap()
            else:
                checks.press("Enter")
            expect(panel.get_by_text("Offline unit check · Passed", exact=True)).to_be_visible()
            expect(panel.get_by_text(candidate_sha, exact=True)).to_be_visible()

            if mobile:
                reviewer_link.tap()
            else:
                reviewer_link.press("Enter")
            expect(page).to_have_url(f"{origin}/c/{reviewer}")
            page.goto(selected)
            if mobile:
                takeover.tap()
                panel.get_by_role("button", name="Stop worker and take over").tap()
            else:
                takeover.press("Enter")
                panel.get_by_role("button", name="Stop worker and take over").press("Enter")
            expect(panel.get_by_text("Stopping worker", exact=True)).to_be_visible()
            assert writes == [{"action": "takeover", "project_id": project_id, "run_id": run_id}]
        print(f"Verified selected Sendoff workers, disclosure, navigation and takeover at {width} × {height}.")


def check_quiet_orbit_handback(context, origin, output):
    source = chat(context.request, origin, "Quiet Orbit handback", labels={"factory_chat_mode": "orbit"})
    path = f"/v1/extensions/factory-chat/{source}"
    base_sha, head_sha = "a" * 40, "b" * 40
    project_id, run_id = "7" * 12, "8" * 12
    pr_url = "https://github.com/example/repo/pull/42"
    question = "Which rule should apply to a missing order?"
    run = {"id": run_id, "title": "Check example output", "round": 1, "state": "build",
           "base_sha": base_sha, "candidate_sha": head_sha, "events": []}
    project = {"id": project_id, "title": "Review example output", "goal": "Check output",
               "revision": 1, "approved_revision": 1, "status": "active", "mode": "pr",
               "profile": "default", "stack": False, "max_tasks": 1, "max_rounds": 2, "max_minutes": 15,
               "tasks": [{"key": "example", "title": run["title"], "depends": [], "run": run}]}
    writes = []

    def factory_state(route):
        action = route.request.post_data_json
        if action.get("action") != "state":
            writes.append(action)
            assert action == {"action": "publish_as_user", "project_id": project_id,
                              "run_id": run_id, "candidate_sha": head_sha}, action
            del run["publish_review"]
            run.update(state="awaiting_ci", pr={"number": 42, "url": pr_url, "state": "open",
                       "is_draft": True, "base_sha": base_sha, "commit": head_sha,
                       "author_login": "Jomak-x", "ci_required": True, "ci": "pending"})
        route.fulfill(json={"backend": "live", "projects": [project]})

    page = context.new_page()
    page.route("**" + path, factory_state)
    cockpit = page.get_by_test_id("factory-chat-cockpit")
    handback = cockpit.get_by_test_id("factory-orbit-handback")
    panel = page.get_by_test_id("factory-orbit-cockpit")
    chat_url = f"/c/{source}"
    run_url = f"{chat_url}?project={project_id}&run={run_id}"

    def expect_quiet():
        expect(cockpit.get_by_role("button", name="Send offs", exact=True)).to_be_visible()
        expect(handback).to_have_count(0)
        expect(cockpit.get_by_role("button", name=re.compile(r"Check status|Discuss run"))).to_have_count(0)

    try:
        page.goto(chat_url)
        expect_quiet()
        run.update(state="needs_you", events=[{"kind": "question", "message": question,
                   "data": {"question_id": "9" * 12, "question": question}}])
        page.goto(run_url)
        expect_quiet()
        expect(panel.get_by_text(question, exact=True)).to_be_visible()
        expect(cockpit.get_by_text(question, exact=True)).to_have_count(0)

        run.update(state="ready_to_publish", publish_review={"login": "Jomak-x", "base_sha": base_sha,
                   "candidate_sha": head_sha, "changed_files": ["example.py"], "truncated": False,
                   "diff": "diff --git a/example.py b/example.py\n@@ -1 +1 @@\n-old_value\n+new_value\n"},
                   events=[{"kind": "verification", "message": "Independent checks passed",
                            "data": {"base_sha": base_sha, "candidate_sha": head_sha, "passed": True,
                                     "candidate": [{"name": "Test application", "code": 0}]}}])
        page.reload()
        expect_quiet()
        publish = panel.get_by_role("button", name="Publish as Jomak-x", exact=True)
        expect(publish).to_be_enabled()
        publish.click()
        expect(panel.get_by_text("Awaiting required CI", exact=True)).to_be_visible()
        expect_quiet()
        assert len(writes) == 1

        run.update(state="draft")
        page.goto(chat_url)
        expect_quiet()  # A draft URL with pending CI still cannot return.
        run["pr"].update(ci="passed", ci_checks=[{"name": "Application", "app_id": 15368,
                                                "run_id": 17, "state": "passed"}], commit="c" * 40)
        page.reload()
        expect_quiet()  # CI must be attached to the candidate that was reviewed.

        run["pr"]["commit"] = head_sha
        expect(handback.get_by_text("Ready to review", exact=True)).to_be_visible(timeout=15_000)
        expect(handback.get_by_role("link", name="GitHub")).to_have_attribute("href", pr_url)
        expect(handback).to_have_count(1)
        expect(page.get_by_text("Send off ready for review", exact=True)).to_have_count(0)
        page.reload()
        expect(handback).to_have_count(1)
        screenshot(page, output / "orbit-verified-handback.png")
        page.set_viewport_size({"width": 390, "height": 844})
        expect(handback.get_by_role("link", name="GitHub")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
        screenshot(page, output / "orbit-verified-handback-mobile.png")

        run.update(state="stale")
        page.reload()
        expect_quiet()
    finally:
        page.close()


def call_orbit_tool(context, origin, checkout, session, payload):
    script = FIXTURE_PROVIDERS + """
import asyncio
import json
import sys
from omnigent.cli_auth import open_server_client
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.spec.types import AgentSpec
from omnigent.tools.factory_orbit import ORBIT_TOOL, orbit_relay_tools

async def main():
    request = json.load(sys.stdin)
    async with open_server_client(
        request["origin"], bearer_token=request["token"], headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    ) as client:
        schemas = await orbit_relay_tools(request["session"], client)
        result = await execute_tool(tool_name=ORBIT_TOOL, arguments=json.dumps(request["payload"]),
                                    conversation_id=request["session"], server_client=client,
                                    agent_spec=AgentSpec(spec_version=1, name="orbit-smoke-planner"),
                                    effective_harness="codex-native")
    print(json.dumps({"schemas": [schema["name"] for schema in schemas], "result": json.loads(result)}))

asyncio.run(main())
"""
    token = next(cookie["value"] for cookie in context.cookies(origin)
                 if cookie["name"] in {"ap_session", "__Host-ap_session"})
    data = {"origin": origin, "session": session, "payload": payload, "token": token}
    result = subprocess.run([str(checkout / ".venv/bin/python"), "-c", script], cwd=checkout,
                            input=json.dumps(data), capture_output=True, text=True, check=True, timeout=25)
    return json.loads(result.stdout)


def approve_mayhem(page, start, origin, source, draft, *, touch=True):
    endpoint = f"{origin}/v1/extensions/factory-chat/{source}"
    action = {"action": "start_mayhem", "project_id": draft["id"], "revision": draft["revision"]}
    with page.expect_response(lambda reply: reply.url == endpoint and reply.request.method == "POST"
                              and reply.request.post_data_json == action) as approved:
        (start.tap if touch else start.click)()
    response = approved.value
    assert response.ok, response.text()
    project = next(project for project in response.json()["projects"] if project["id"] == draft["id"])
    assert project["approved_revision"] == draft["revision"], project
    expect(start).to_be_hidden()


def check_stale_mayhem_exit(browser, mobile, origin, checkout, width, mode, plan_data):
    source = chat(mobile.request, origin, "Mayhem exit from another browser", labels={"factory_chat_mode": "orbit"})
    path = f"/v1/extensions/factory-chat/{source}"
    url = f"/c/{source}"
    with browser.new_context(base_url=origin, storage_state=mobile.storage_state(),
                             viewport={"width": width, "height": 844}, is_mobile=True, has_touch=True) as other:
        chooser = other.new_page()
        stale = None

        def hold_state(route):
            nonlocal stale
            if route.request.post_data_json == {"action": "state"}:
                if stale is None:
                    first = route.fetch()
                    assert first.ok, first.status
                    stale = first.json()
                route.fulfill(json=stale)
            else:
                route.continue_()

        chooser.route(f"**{path}", hold_state)
        chooser.goto(url)
        selector = chooser.get_by_role("group", name="Orbit mode")
        expect(selector.get_by_role("button", name="Plan", exact=True)).to_have_attribute("aria-pressed", "true")

        assert stale is not None and stale["mayhem_enabled"] is False

        owner = mobile.new_page()
        owner.goto(url)
        mayhem = owner.get_by_role("group", name="Orbit mode").get_by_role("button", name="Mayhem")
        mayhem.tap()
        expect(mayhem).to_have_attribute("aria-pressed", "true")
        staged = call_orbit_tool(mobile, origin, checkout, source, {"mayhem": True, "plan": plan_data})["result"]
        assert staged["state"] == "planning", staged
        owner.get_by_role("button", name="Send offs", exact=True).tap()
        panel = owner.get_by_test_id("factory-orbit-cockpit")
        panel.get_by_role("button", name=plan_data["title"], exact=True).tap()
        start = panel.get_by_role("button", name="Start Mayhem", exact=True)
        approve_mayhem(owner, start, origin, source, staged)
        before = chat_state(mobile.request, origin, source)
        assert before["mayhem_enabled"] is True
        dependent = before["projects"][0]["tasks"][1]["run"]
        assert dependent["state"] == "queued"

        button = selector.get_by_role("button", name=mode.title(), exact=True)
        expect(selector.get_by_role("button", name="Mayhem")).to_have_attribute("aria-pressed", "false")
        with chooser.expect_response(lambda response: response.url == origin + path and
                                     response.request.post_data_json == {"action": "orbit_mode", "mode": mode}) as exit_post:
            button.tap()
        assert exit_post.value.ok, exit_post.value.status
        chooser.unroute(f"**{path}", hold_state)
        expect(chooser.get_by_test_id("factory-orbit-cockpit")).to_be_visible()
        expect(button).to_have_attribute("aria-pressed", "true")
        after = chat_state(other.request, origin, source)
        assert after["mayhem_enabled"] is False
        cancelled = after["projects"][0]["tasks"][1]["run"]
        assert cancelled["id"] == dependent["id"] and cancelled["state"] == "cancelled"
        owner.close()


def check_mayhem(browser, context, origin, checkout, output):
    for width, height in ((1540, 1000), (390, 844), (320, 844)):
        touch = width != 1540
        with browser.new_context(base_url=origin, storage_state=context.storage_state(),
                                 viewport={"width": width, "height": height}, is_mobile=touch, has_touch=touch) as chooser:
            page = chooser.new_page()
            source = chat(chooser.request, origin, "Mayhem order milestones", labels={"factory_chat_mode": "orbit"})
            briefing = "First fix order totals. Then update tags once the totals change has merged."
            seeded = chooser.request.post(
                f"/v1/sessions/{source}/events", headers={"Origin": origin},
                data={"type": "external_assistant_message", "data": {"agent": "fixture", "text": briefing}},
            )
            assert seeded.ok, seeded.text()
            page.goto(f"/c/{source}")
            expect(page.get_by_text(briefing, exact=True)).to_be_visible()
            cockpit = page.get_by_test_id("factory-chat-cockpit")
            selector = cockpit.get_by_role("group", name="Orbit mode")
            panel = page.get_by_test_id("factory-orbit-cockpit")
            names = ["Plan", "Control", "Mayhem"]
            buttons = [selector.get_by_role("button", name=name, exact=True) for name in names]
            plan, control, mayhem = buttons
            send_offs = cockpit.get_by_role("button", name="Send offs", exact=True)

            def activate(button):
                (button.tap if touch else button.click)()

            def dismiss():
                expect(panel).to_be_visible()
                page.keyboard.press("Escape" if touch else ("Meta" if page.evaluate("navigator.platform.startsWith('Mac')") else "Control") + "+Alt+BracketRight")
                expect(panel).to_be_hidden()

            def check_layout():
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
                expect(selector.locator("button")).to_have_text(names)
                for button in (*buttons, send_offs):
                    expect(button).to_be_visible()
                    assert button.evaluate("""node => {
                        const r = node.getBoundingClientRect();
                        return r.left >= 0 && r.right <= innerWidth && r.bottom <= innerHeight &&
                            node.scrollWidth <= node.clientWidth &&
                            node.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2));
                    }"""), (width, button.inner_text())
                boxes = [button.bounding_box() for button in buttons]
                for left, right in zip(boxes, boxes[1:]):
                    assert left["x"] + left["width"] <= right["x"], (width, boxes)
                    assert abs(left["y"] - right["y"]) <= 1, (width, boxes)

            def check_red():
                expect(mayhem).to_have_attribute("aria-pressed", "true")
                assert mayhem.evaluate("""node => {
                    const ctx = document.createElement("canvas").getContext("2d");
                    ctx.fillStyle = getComputedStyle(node).backgroundColor;
                    ctx.fillRect(0, 0, 1, 1);
                    const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
                    return a === 255 && r > 80 && r > 2 * g && r > 2 * b;
                }""")

            def focused(button):
                expect(button).to_be_focused()
                assert button.evaluate("""node => {
                    const style = getComputedStyle(node);
                    return node.matches(":focus-visible") && parseFloat(style.outlineWidth) >= 2 &&
                        style.outlineStyle !== "none";
                }""")

            activate(send_offs)
            dismiss()
            check_layout()
            expect(plan).to_have_attribute("aria-pressed", "true")
            if touch:
                screenshot(page, output / ("before.png" if width == 390 else "mayhem-before-320.png"))
            activate(mayhem)
            check_red()
            page.reload()
            check_red()
            check_layout()
            heading = "Order totals and tags"
            plan_data = {
                "title": heading, "goal": briefing, "tasks": [
                    {"key": "totals", "title": "Fix totals", "description": "Handle empty orders."},
                    {"key": "tags", "title": "Update tags", "description": "Preserve existing tags.",
                     "depends": ["totals"]},
                ],
            }
            draft = call_orbit_tool(chooser, origin, checkout, source, {"mayhem": True, "plan": plan_data})["result"]
            assert draft["state"] == "planning", draft
            activate(send_offs)
            activate(panel.get_by_role("button", name=heading, exact=True))
            start = panel.get_by_role("button", name="Start Mayhem", exact=True)
            expect(start).to_be_visible()
            snapshot = receipt(chooser.request, origin, source)
            assert snapshot["approved_revision"] is None
            assert all(task["run"] is None for task in snapshot["tasks"])
            approve_mayhem(page, start, origin, source, draft, touch=touch)
            snapshot = receipt(chooser.request, origin, source)
            assert snapshot["approved_revision"] == draft["revision"]
            assert snapshot["tasks"][1]["run"]["state"] == "queued"
            assert snapshot["tasks"][1]["run"]["base_sha"] is None
            dismiss()
            mode, choice = ("control", control) if width != 320 else ("plan", plan)
            path = f"/v1/extensions/factory-chat/{source}"
            exit_action = {"action": "orbit_mode", "mode": mode}
            rejected = []
            mode_requests = []
            reject_exit = True
            exit_succeeded = False
            dependent_id = snapshot["tasks"][1]["run"]["id"]

            def intercept_exit(route):
                nonlocal exit_succeeded
                action = route.request.post_data_json
                if action.get("action") == "orbit_mode":
                    mode_requests.append(action)
                if action == exit_action:
                    if reject_exit:
                        rejected.append(route)
                    else:
                        response = route.fetch()
                        exit_succeeded = response.ok
                        route.fulfill(response=response)
                elif exit_succeeded and action == {"action": "state"}:
                    route.fulfill(status=503, json={"detail": "Status refresh unavailable."})
                else:
                    route.continue_()

            page.route(f"**{path}", intercept_exit)
            check_red()
            with page.expect_request(lambda r: r.url == origin + path and r.post_data_json == exit_action):
                activate(choice)
            for button in buttons:
                expect(button).to_have_attribute("aria-disabled", "true")
            check_red()
            page.keyboard.press("Space")
            assert len(rejected) == 1
            rejected.pop().fulfill(status=503, json={"detail": "Exit unavailable. Try again."})
            expect(cockpit.get_by_role("alert")).to_have_text("Exit unavailable. Try again.")
            check_red()
            expect(choice).to_be_focused()
            for button in buttons:
                expect(button).to_be_enabled()
            assert mode_requests == [exit_action], mode_requests
            before_retry = chat_state(chooser.request, origin, source)
            assert before_retry["mayhem_enabled"] is True
            queued = before_retry["projects"][0]["tasks"][1]["run"]
            assert queued["id"] == dependent_id and queued["state"] == "queued"

            reject_exit = False
            with page.expect_response(lambda r: r.url == origin + path and
                                      r.request.post_data_json == exit_action) as exit_post:
                activate(choice)
            assert exit_post.value.ok and exit_post.value.json()["mayhem_enabled"] is False
            expect(panel.get_by_role("alert")).to_contain_text("Status refresh unavailable.")
            expect(panel.get_by_role("button", name="Retry refresh")).to_be_visible()
            after_exit = chat_state(chooser.request, origin, source)
            assert after_exit["mayhem_enabled"] is False
            cancelled = after_exit["projects"][0]["tasks"][1]["run"]
            assert cancelled["id"] == dependent_id and cancelled["state"] == "cancelled"
            expect(choice).to_have_attribute("aria-pressed", "true")
            expect(mayhem).to_have_attribute("aria-pressed", "false")
            dismiss()
            focused(choice)
            page.unroute(f"**{path}", intercept_exit)
            activate(plan)
            expect(plan).to_have_attribute("aria-pressed", "true")
            dismiss()

            plan.focus()
            for button in (control, mayhem):
                page.keyboard.press("Tab")
                focused(button)
            page.keyboard.press("Tab")
            expect(send_offs).to_be_focused()
            for button in (mayhem, control, plan):
                page.keyboard.press("Shift+Tab")
                focused(button)
            for button in (control, mayhem):
                page.keyboard.press("Tab")
                focused(button)
            page.keyboard.press("Space")
            check_red()
            check_layout()
            screenshot(page, output / ("after.png" if width == 390 else f"mayhem-after-{width}.png"))
            page.keyboard.press("Shift+Tab")
            focused(control)
            page.keyboard.press("Enter")
            expect(control).to_have_attribute("aria-pressed", "true")
            dismiss()
            focused(control)
            page.keyboard.press("Shift+Tab")
            focused(plan)
            page.keyboard.press("Enter")
            expect(plan).to_have_attribute("aria-pressed", "true")
            dismiss()
            focused(plan)
            if touch:
                page.close()
                check_stale_mayhem_exit(browser, chooser, origin, checkout, width, mode, plan_data)
            print(f"Mayhem approval, queue, exit, and {'tap' if touch else 'click'} and keyboard selector "
                  f"passed at {width} × {height}.")


def check_orbit(browser, context, origin, checkout, output):
    page = context.new_page()
    page.goto("/")
    picker = page.get_by_role("button", name="Chat mode: Chat")
    try:
        picker.click(timeout=10_000)
    except Exception:
        screenshot(page, output / "orbit-selector-unavailable.png")
        raise
    page.get_by_role("menuitemradio", name="Orbit", exact=True).click()
    expect(page.get_by_role("button", name="Chat mode: Orbit")).to_be_visible()
    screenshot(page, output / "orbit-new-chat.png")

    normal = chat(context.request, origin, "Regular chat")
    project = context.request.post("/v1/projects", headers={"Origin": origin}, data={"name": "Orbit sample"})
    assert project.ok, (project.status, project.text())
    source = chat(context.request, origin, "Orbit totals", project_id=project.json()["id"],
                  labels={"factory_chat_mode": "orbit"})
    page.goto(f"/c/{source}")
    page.get_by_test_id("factory-chat-cockpit").get_by_role("button", name="Send offs").click()
    panel = page.get_by_test_id("factory-orbit-cockpit")
    expect(panel.get_by_role("heading", name="No drafts yet")).to_be_visible()
    expect(panel.get_by_role("button", name="Send off")).to_have_count(0)

    def tool(session, payload):
        return call_orbit_tool(context, origin, checkout, session, payload)

    def current_projects():
        response = context.request.post(
            f"/v1/extensions/factory-chat/{source}",
            headers={"Origin": origin, "X-Omnigent-Factory-Chat": "1"}, data={"action": "state"},
        )
        assert response.ok, response.text()
        return {project["id"]: project for project in response.json()["projects"]}

    regular = tool(normal, {})
    assert regular["schemas"] == [] and "error" in regular["result"]
    plan = {"title": "Fix order totals", "goal": "Handle empty orders while preserving normal totals.", "tasks": [
        {"key": "totals", "title": "Handle missing totals",
         "description": "Check empty orders and preserve non-empty totals."}
    ]}
    created = tool(source, {"plan": plan})
    assert created["schemas"] == ["sys_factory_plan"], created
    draft = created["result"]
    assert draft.get("state") == "planning" and draft.get("revision") == 1, draft
    follow_up_plan = {
        **plan, "title": "Check order formatting", "goal": "**Verify order labels** after the totals change."
    }
    follow_up = tool(source, {"plan": follow_up_plan})["result"]
    assert follow_up["id"] != draft["id"] and follow_up["state"] == "planning"
    expect(panel.get_by_role("button", name="Fix order totals", exact=True)).to_be_visible(timeout=15_000)
    expect(panel.get_by_role("button", name="Check order formatting", exact=True)).to_be_visible()
    screenshot(page, output / "orbit-drafts-list.png")
    panel.get_by_role("button", name="Check order formatting", exact=True).click()
    expect(panel.get_by_role("heading", name=follow_up_plan["title"])).to_be_visible()
    expect(panel.get_by_text("Verify order labels after the totals change.", exact=True)).to_be_visible()
    expect(panel.get_by_role("button", name="Previous draft")).to_be_disabled()
    panel.get_by_role("button", name="Next draft").click()
    expect(panel.get_by_role("heading", name=plan["title"])).to_be_visible()
    expect(panel.get_by_role("button", name="Next draft")).to_be_disabled()
    panel.get_by_role("button", name="Previous draft").click()
    expect(panel.get_by_role("heading", name=follow_up_plan["title"])).to_be_visible()
    panel.get_by_role("button", name="All drafts", exact=True).click()
    panel.get_by_role("button", name="Fix order totals", exact=True).click()
    expect(panel.get_by_role("heading", name=plan["title"])).to_be_visible()
    latest = tool(source, {"project_id": draft["id"]})["result"]["drafts"]
    assert len(latest) == 1 and latest[0]["id"] == draft["id"] and latest[0]["revision"] == 1
    path = f"**/v1/extensions/factory-chat/{source}"
    revised_goal = "Cover empty orders and preserve valid totals."

    def revise_before_send(route):
        if route.request.post_data_json.get("action") == "send":
            updated = tool(source, {"project_id": draft["id"], "revision": 1,
                                    "plan": {**plan, "goal": revised_goal}})
            assert updated["result"]["revision"] == 2, updated
        route.continue_()

    page.route(path, revise_before_send)
    with page.expect_response(lambda response: response.url.endswith(f"/factory-chat/{source}")
                              and response.request.post_data_json.get("action") == "send") as stale:
        panel.get_by_role("button", name="Send off", exact=True).click()
    page.unroute(path, revise_before_send)
    assert stale.value.status == 409, stale.value.text()
    expect(panel.get_by_role("alert")).to_contain_text("current plan revision")
    expect(panel.get_by_text(revised_goal)).to_be_visible(timeout=15_000)
    screenshot(page, output / "orbit-stale-send-off.png")
    control = tool(source, {"view": "control"})["result"]
    assert control["counts"] == {"drafts": 2, "in_flight": 0, "review": 0}, control

    panel.get_by_role("button", name="Edit draft", exact=True).click()
    final_goal = revised_goal + " Verify the saved order total."
    brief = panel.get_by_role("textbox", name="Brief", exact=True)
    expect(brief).to_have_value(revised_goal)
    brief.fill(final_goal)
    panel.get_by_role("button", name="Save draft", exact=True).click()
    expect(panel.get_by_text(final_goal, exact=True)).to_be_visible()
    untouched = tool(source, {"project_id": follow_up["id"]})["result"]["drafts"][0]
    assert untouched["goal"] == follow_up_plan["goal"] and untouched["revision"] == 1
    screenshot(page, output / "orbit-review-plan.png")

    mobile_widths = (320, 390)
    for width in mobile_widths:
        phone_context = browser.new_context(base_url=origin, storage_state=context.storage_state(),
                                             viewport={"width": width, "height": 844}, is_mobile=True, has_touch=True)
        phone = phone_context.new_page()
        phone.goto(f"/c/{source}")
        phone.get_by_test_id("factory-chat-cockpit").get_by_role("button", name="Send offs").tap()
        drawer = phone.get_by_test_id("factory-orbit-cockpit")
        drawer.get_by_role("button", name="Fix order totals", exact=True).tap()
        expect(drawer.get_by_role("button", name="Send off", exact=True)).to_be_visible()
        delete_button = drawer.get_by_role("button", name="Delete draft", exact=True)
        delete_button.tap()
        confirmation = phone.get_by_role("dialog", name="Delete draft?")
        expect(confirmation).to_contain_text(plan["title"])
        confirmation.get_by_role("button", name="Cancel", exact=True).press("Enter")
        expect(confirmation).to_be_hidden()
        expect(delete_button).to_be_focused()
        screenshot(phone, output / f"orbit-mobile-plan-{width}.png")
        phone_context.close()

    panel.get_by_role("button", name="Send off").click()
    expect(page.get_by_test_id("factory-chat-phase")).to_have_text("Ready to review", timeout=45_000)
    composer = page.get_by_test_id("factory-chat-cockpit")
    composer.get_by_role("button", name="Control", exact=True).click()
    expect(composer.get_by_role("button", name=re.compile(r"Check status|Discuss run"))).to_have_count(0)
    panel.get_by_role("button", name=re.compile(r"^Review")).click()
    panel.get_by_role("button", name=re.compile(r"^Fix order totals")).click()
    expect(panel.get_by_role("heading", name="Fix order totals")).to_be_visible()
    cockpit = tool(source, {"view": "control"})["result"]
    assert cockpit["counts"] == {"drafts": 1, "in_flight": 0, "review": 1}, cockpit
    assert cockpit["drafts"][0]["id"] == follow_up["id"]
    returned = tool(source, {"view": "control", "project_id": draft["id"]})["result"]["send_offs"]
    assert len(returned) == 1 and returned[0]["id"] == draft["id"]
    assert returned[0]["runs"][0]["state"] == "draft"
    assert returned[0]["runs"][0]["verification"]["passed"]
    assert returned[0]["runs"][0]["review"]["verdict"] == "accept"
    state = current_projects()[draft["id"]]
    assert state["approved_revision"] == 3 and state["goal"] == final_goal
    run = state["tasks"][0]["run"]
    assert run["pr"]["commit"] == run["candidate_sha"]
    expect(panel.get_by_text("Fixture draft", exact=True)).to_be_visible()
    expect(panel.get_by_role("paragraph").filter(has_text="Reviewer accepted the candidate")).to_be_visible()
    panel.get_by_text("Checks and commit", exact=True).click()
    expect(panel.get_by_text(run["candidate_sha"], exact=True)).to_be_visible()
    screenshot(page, output / "orbit-review-run.png")

    composer.get_by_role("button", name="Plan", exact=True).click()
    panel.get_by_role("button", name="New draft", exact=True).click()
    panel.get_by_role("textbox", name="Title", exact=True).fill("Manual shipping draft")
    panel.get_by_role("textbox", name="Brief", exact=True).fill("Keep shipping labels concise.")
    expect(panel.get_by_text("Run settings", exact=True)).to_be_visible()
    expect(panel.get_by_text("Output", exact=True)).to_be_hidden()
    panel.get_by_role("button", name="Save draft", exact=True).click()
    expect(panel.get_by_role("heading", name="Manual shipping draft")).to_be_visible()
    manual = next(item for item in tool(source, {})["result"]["drafts"]
                  if item["title"] == "Manual shipping draft")
    delete_button = panel.get_by_role("button", name="Delete draft", exact=True)
    delete_button.click()
    confirmation = page.get_by_role("dialog", name="Delete draft?")
    expect(confirmation).to_contain_text("Manual shipping draft")
    edited = tool(source, {"project_id": manual["id"], "revision": manual["revision"], "plan": {
        **plan, "title": manual["title"], "goal": "Cover longer shipping labels."
    }})["result"]
    assert edited["revision"] == manual["revision"] + 1, edited
    confirmation.get_by_role("button", name="Delete draft", exact=True).click()
    expect(confirmation.get_by_role("alert")).to_be_visible()
    confirmation.get_by_role("button", name="Cancel", exact=True).click()
    expect(panel.get_by_text("Cover longer shipping labels.", exact=True)).to_be_visible()
    delete_button.click()
    confirmation.get_by_role("button", name="Delete draft", exact=True).click()
    expect(confirmation).to_be_hidden()
    expect(panel.get_by_role("button", name="Manual shipping draft", exact=True)).to_have_count(0)
    assert {key for key, item in current_projects().items() if item["status"] == "planning"} == {follow_up["id"]}
    panel.get_by_role("button", name="Check order formatting", exact=True).click()
    expect(panel.get_by_role("heading", name="Check order formatting")).to_be_visible()
    panel.get_by_role("button", name="Queue", exact=True).click()

    def check_returned():
        queued_run = current_projects()[follow_up["id"]]["tasks"][0]["run"]
        return queued_run and queued_run["state"] == "draft" and queued_run["pr"]["commit"] == queued_run["candidate_sha"]

    for _ in range(12):
        if check_returned():
            break
        page.wait_for_timeout(1000)
    else:
        raise AssertionError("Queued Send off did not start automatically")

    page.goto("/extensions/jomak.factory-board/home?view=projects")
    board = page.get_by_test_id("factory-board-surface")
    expect(board.get_by_role("heading", name="Orbit sample", exact=True)).to_be_visible()
    expect(board.get_by_role("link", name=plan["title"], exact=True)).to_be_visible()
    screenshot(page, output / "orbit-factory-board.png")
    for width in mobile_widths:
        print(f"Orbit {width}px: touch navigation and keyboard cancellation passed")
    print("Orbit desktop: draft approval to verified candidate and Factory Board passed")


def check_worker_chat_navigation(browser, context, origin, output):
    request = context.request
    source = chat(request, origin, "Order control")
    title = "Check order recovery"
    headers = {"Origin": origin}
    page = context.new_page()
    try:
        page.goto(f"/c/{source}")
        panel = page.get_by_test_id("factory-chat-side-panel")
        draft_plan(page, panel, title, "Single draft PR")
        panel.get_by_role("button", name="Send off").click()
        expect(page.get_by_test_id("factory-chat-phase")).to_contain_text("Draft ready", timeout=40_000)
        sendoff = receipt(request, origin, source)
        run = sendoff["tasks"][0]["run"]
        assert run["candidate_sha"] == run["pr"]["commit"]

        # The scripted demo omits managed workers. Persist their real native session metadata through the API.
        workers = {}
        for role, group in (("builder", sendoff), ("reviewer", sendoff), ("repair", None)):
            labels = {"factory_source_chat": source, "factory_worker_role": role}
            if group:
                labels.update(factory_sendoff_id=group["id"], factory_sendoff_title=group["title"],
                              factory_run_id=run["id"])
            workers[role] = chat(request, origin, f"{role.title()} orders", labels=labels)

        page.goto(f"/c/{source}")
        sidebar = page.get_by_test_id("sidebar-conversation-list")
        tree = sidebar.get_by_role("button", name="Sendoffs", exact=True)
        expect(tree).to_have_attribute("aria-expanded", "false")
        builder = sidebar.get_by_role("link", name="Builder orders", exact=True)
        reviewer = sidebar.get_by_role("link", name="Reviewer orders", exact=True)
        expect(builder).to_have_count(0)
        tree.press("Enter")
        sidebar.get_by_role("button", name=title, exact=True).press("Enter")
        expect(builder).to_have_attribute("href", f"/c/{workers['builder']}")
        expect(reviewer).to_have_count(1)
        sidebar.get_by_role("button", name="Earlier Sendoffs", exact=True).press("Enter")
        expect(sidebar.get_by_role("link", name="Repair orders", exact=True)).to_have_count(1)
        sidebar.get_by_role("link", name=f"Open Sendoff {title}", exact=True).press("Enter")
        expect(page).to_have_url(f"{origin}/c/{source}?project={sendoff['id']}")
        expect(panel.get_by_text("Independent checks passed", exact=False)).to_be_visible()
        reviewer.press("Enter")
        expect(page).to_have_url(f"{origin}/c/{workers['reviewer']}")
        page.reload()
        expect(reviewer).to_have_attribute("aria-current", "page")

        with browser.new_context(base_url=origin, storage_state=context.storage_state(),
                                 viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True) as phone:
            mobile = phone.new_page()
            mobile.goto(f"/c/{source}")
            mobile.get_by_role("button", name="Open sidebar", exact=True).click()
            nav = mobile.get_by_test_id("sidebar-conversation-list")
            nav.get_by_role("button", name="Sendoffs", exact=True).tap()
            nav.get_by_role("button", name=title, exact=True).tap()
            assert mobile.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
            nav.get_by_role("link", name="Builder orders", exact=True).tap()
            expect(mobile).to_have_url(f"{origin}/c/{workers['builder']}")

        project_name = "Order-checks"
        project = request.post("/v1/projects", headers=headers, data={"name": project_name})
        assert project.ok, project.status
        for session in [source, *workers.values()]:
            placed = request.patch(f"/v1/sessions/{session}?include_usage=false", headers=headers,
                                   data={"project_id": project.json()["id"]})
            assert placed.ok, placed.status
        page.goto(f"/projects/{project_name}")
        board = page.locator("main")
        card = board.get_by_test_id("kanban-card")
        expect(card).to_have_count(1)
        expect(card).to_contain_text("Order control")
        board.get_by_role("button", name="Sendoffs", exact=True).press("Enter")
        board.get_by_role("button", name=title, exact=True).press("Enter")
        expect(board.get_by_role("link", name="Reviewer orders", exact=True)).to_have_attribute(
            "href", f"/c/{workers['reviewer']}",
        )
        screenshot(page, output / "sendoff-project-chats.png")
        page.goto(f"/c/{workers['reviewer']}")
        project_sidebar = page.get_by_test_id("sidebar-conversation-list")
        expect(project_sidebar.get_by_role("link", name="Order control", exact=True)).to_be_visible()
        expect(project_sidebar.get_by_role("link", name="Reviewer orders", exact=True)).to_have_attribute(
            "aria-current", "page",
        )
    finally:
        page.close()
    print("Verified authenticated Sendoff chat hierarchy, draft and worker deep links, mobile and project cards.")


def smoke(checkout, output, *, mutations_only=False, work_list_only=False, profile_routing_only=False,
          owner_publish_only=False, orbit_only=False, orbit_routing_only=False, worker_tree_only=False, mayhem_only=False):
    output.mkdir(parents=True, exist_ok=True)
    demo_port, omni_port = free_port(), free_port()
    base = f"http://127.0.0.1:{omni_port}"
    factory_url = f"http://127.0.0.1:{demo_port}"
    owner = "chat-factory-smoke"
    factory_password, login_password = secrets.token_urlsafe(28), secrets.token_urlsafe(28)
    with tempfile.TemporaryDirectory(prefix="factory-chat-smoke-") as temp, contextlib.ExitStack() as stack:
        root = Path(temp)
        data = root / "omni"
        data.mkdir()
        factory_env = {**os.environ, "FACTORY_PASSWORD": factory_password, "FACTORY_DATA": str(root / "factory")}
        factory_env.pop("FACTORY_CONFIG", None)
        omni_env = {
            **os.environ,
            "PYTHONPATH": str(FACTORY_ROOT / "integrations/omnigent/native/src"),
            "OMNIGENT_AUTH_PROVIDER": "accounts",
            "OMNIGENT_ACCOUNTS_BASE_URL": base,
            "OMNIGENT_ACCOUNTS_COOKIE_SECRET": secrets.token_hex(32),
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME": owner,
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD": login_password,
            "OMNIGENT_ADMIN_CREDENTIALS_PATH": str(root / "admin-creds"),
            "OMNIGENT_CONFIG_HOME": str(root / "config"),
            "OMNIGENT_DATA_DIR": str(data),
            "OMNIGENT_WEB_UI_DIST": str(checkout / "omnigent/server/static/web-ui"),
            "OMNIGENT_FACTORY_OWNER": owner,
            "OMNIGENT_FACTORY_PUBLIC_ORIGIN": base,
            "OMNIGENT_FACTORY_API_ORIGIN": factory_url,
            "OMNIGENT_FACTORY_API_USER": "factory",
            "OMNIGENT_FACTORY_API_PASSWORD": factory_password,
        }
        omni_env.pop("OMNIGENT_OIDC_ISSUER", None)
        fixture_app = ["factory.app:app"]
        if profile_routing_only or orbit_routing_only:
            factory_fixture = "orbit_quota_fixture_app" if orbit_routing_only else "fixture_app"
            fixture_app = ["--app-dir", str(Path(__file__).parent), "--factory", f"smoke_profile_builder:{factory_fixture}"]
        factory = stack.enter_context(service(
            [sys.executable, "-m", "uvicorn", *fixture_app, "--host", "127.0.0.1", "--port", str(demo_port)],
            cwd=FACTORY_ROOT, env=factory_env, log=output / "factory-chat.log",
        ))
        readiness(f"{factory_url}/healthz", factory)
        server_code = FIXTURE_PROVIDERS + "import runpy\nrunpy.run_module('omnigent.cli', run_name='__main__')"
        host = stack.enter_context(service(
            [str(checkout / ".venv/bin/python"), "-c", server_code, "server", "--host", "127.0.0.1",
             "--port", str(omni_port), "--database-uri", f"sqlite:///{data / 'chat.db'}",
             "--artifact-location", str(data / "artifacts"), "--no-open"],
            cwd=checkout, env=omni_env, log=output / "omnigent-chat.log",
        ))
        readiness(f"{base}/health", host)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=os.environ.get("FACTORY_CHROMIUM"),
                args=["--no-sandbox"],
            )
            context = browser.new_context(base_url=base, viewport={"width": 1540, "height": 1000})
            request = context.request
            auth = request.post("/auth/login", data={"username": owner, "password": login_password})
            assert auth.ok, auth.status
            if worker_tree_only:
                check_worker_chat_navigation(browser, context, base, output)
                browser.close()
                return
            if orbit_only or mayhem_only:
                check_mayhem(browser, context, base, checkout, output)
            if mayhem_only:
                browser.close()
                return
            if orbit_only:
                check_factory_sign_in(browser, context, base, owner, login_password)
                context.tracing.start(screenshots=True, snapshots=True)
                try:
                    check_selected_sendoff_workers(browser, context, base, output)
                    check_quiet_orbit_handback(context, base, output)
                    check_orbit(browser, context, base, checkout, output)
                except Exception:
                    context.tracing.stop(path=output / "orbit-trace.zip")
                    raise
                context.tracing.stop()
                browser.close()
                return
            if orbit_routing_only:
                from smoke_profile_builder import check_orbit_routing
                check_orbit_routing(browser, context, base, checkout, output)
                browser.close()
                return
            if profile_routing_only:
                from smoke_profile_builder import check_profile_builders
                check_profile_builders(context, base, output)
                browser.close()
                return
            if owner_publish_only:
                check_owner_publish(context, base, output)
                browser.close()
                print("Verified exact candidate review, paused publication, and owner draft receipt.")
                return
            if not mutations_only:
                check_mobile_work_list(browser, context, base)
            if work_list_only:
                browser.close()
                return
            if not mutations_only:
                check_owner_publish(context, base, output)
            check_editor_focus_after_poll(context, base)
            check_async_chat_mutations(context, base, root / "factory")
            if mutations_only:
                browser.close()
                print("Verified held native intake responses and a pending worker answer.")
                return
            source = chat(request, base, "Fix empty order totals")
            page = context.new_page()
            page.goto(f"/c/{source}")
            side = page.get_by_test_id("factory-chat-side-panel")
            draft_plan(page, side, "Fix empty order totals", "Single draft PR")
            assert receipt(request, base, source)["approved_revision"] is None
            side.get_by_role("button", name="Edit plan").click()
            plan = side.get_by_label("Plan", exact=True)
            plan.fill(plan.input_value() + "\nKeep the verifier independent.")
            side.get_by_role("button", name="Save plan").click()
            expect(side.get_by_text("Revision 2", exact=True)).to_be_visible()
            screenshot(page, output / "chat-desktop-plan.png")
            side.get_by_role("button", name="Send off").click()
            expect(page.get_by_test_id("factory-chat-phase")).to_have_text(
                re.compile(r"Draft ready · Verified [0-9a-f]{12}"), timeout=40_000,
            )
            expect(page).to_have_url(re.compile(rf"/c/{source}(?:\?|$)"))
            expect(side.get_by_text("Independent checks passed", exact=False)).to_be_visible()
            state = receipt(request, base, source)
            run = state["tasks"][0]["run"]
            assert state["approved_revision"] == 2
            assert run["candidate_sha"] == run["pr"]["commit"]
            events = run["events"]
            assert any(event["kind"] == "challenge" and event["data"]["reproduction"]["code"] != 0
                       for event in events)
            assert any(event["kind"] == "verification" and event["data"]["passed"]
                       and event["data"]["candidate_sha"] == run["candidate_sha"] for event in events)
            side.get_by_text("Review history", exact=True).click()
            expect(side.get_by_text("Reproduced with preserve non-empty totals").first).to_be_visible()
            screenshot(page, output / "chat-desktop-receipt.png")
            items_path = f"/v1/sessions/{source}/items"
            items_before = request.get(items_path).json()["data"]
            page.get_by_role("button", name="Discuss in chat", exact=True).click()
            page.wait_for_function("""(candidate) => {
                const input = document.querySelector('[data-composer-input]');
                const draft = input?.value ?? input?.textContent ?? "";
                return draft.includes(candidate) && draft.includes("Independent checks passed");
            }""", arg=run["candidate_sha"])
            assert request.get(items_path).json()["data"] == items_before
            screenshot(page, output / "chat-desktop-discuss.png")

            project_page = context.new_page()
            project_page.goto(f"/extensions/jomak.factory-board/home?project={state['id']}")
            project_surface = project_page.get_by_test_id("factory-board-surface")
            expect(project_surface.get_by_role("heading", name=state["title"], exact=True)).to_be_visible()
            project_page.close()
            check_replay_actions(context, state, run, output)

            mobile = browser.new_context(
                base_url=base, storage_state=context.storage_state(),
                viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True,
            )
            phone = mobile.new_page()
            phone.goto(f"/c/{source}")
            expect(phone.get_by_test_id("factory-chat-phase")).to_have_text(
                re.compile(r"Draft ready · Verified [0-9a-f]{12}"),
            )
            cockpit = phone.get_by_test_id("factory-chat-cockpit")
            title = cockpit.get_by_text(state["title"], exact=True)
            phase = cockpit.get_by_test_id("factory-chat-phase")
            discuss = cockpit.get_by_role("button", name="Discuss in chat")
            trigger = cockpit.get_by_role("button", name="Run details")
            for text in (title, phase):
                expect(text).to_be_visible()
                assert text.evaluate("node => node.scrollWidth <= node.clientWidth + 1"), (
                    "The mobile receipt must show its entire title and phase"
                )
            phase_box = phase.bounding_box()
            assert phase_box
            for action in (discuss, trigger):
                expect(action).to_be_visible()
                action_box = action.bounding_box()
                assert action_box and action_box["y"] >= phase_box["y"] + phase_box["height"]
            screenshot(phone, output / "chat-mobile-collapsed-receipt.png")
            trigger.focus()
            trigger.press("Enter")
            drawer = phone.get_by_test_id("factory-chat-drawer")
            settled_mobile_drawer(phone, drawer)
            expect(drawer.get_by_text("Independent checks passed", exact=False)).to_be_visible()
            screenshot(phone, output / "chat-mobile-receipt.png")
            close_button = drawer.get_by_role("button", name="Close", exact=True)
            expect(close_button).to_be_focused()
            phone.keyboard.press("Shift+Tab")
            assert drawer.evaluate("panel => panel.contains(document.activeElement)")
            phone.keyboard.press("Tab")
            expect(close_button).to_be_focused()
            phone.keyboard.press("Escape")
            expect(drawer).to_have_attribute("data-state", "closed")
            expect(trigger).to_be_focused()

            plan_only = chat(request, base, "Plan-only order change")
            phone.goto(f"/c/{plan_only}")
            draft_plan(phone, drawer, "Plan-only order change", "Plan only")
            settled_mobile_drawer(phone, drawer)
            screenshot(phone, output / "chat-mobile-plan.png")
            drawer.get_by_role("button", name="Approve plan").click()
            expect(phone.get_by_test_id("factory-chat-phase")).to_have_text("Plan approved")
            expect(drawer).to_have_attribute("data-state", "closed")
            approved = receipt(request, base, plan_only)
            assert approved["approved_revision"] == 1 and all(task["run"] is None for task in approved["tasks"])
            for mode, run_count in (("Stacked draft PRs", 2), ("Bounded Auto", 3)):
                source_id = chat(request, base, mode)
                page.goto(f"/c/{source_id}")
                draft_plan(page, side, mode, mode)
                side.get_by_role("button", name="Send off").click()
                expect(side.get_by_text("Draft ready", exact=True)).to_have_count(run_count, timeout=50_000)
                project = receipt(request, base, source_id)
                plans = {task["key"]: task["run"] for task in project["tasks"]}
                assert plans["tags"]["pr"]["base"] == plans["totals"]["pr"]["head"]
                assert plans["tags"]["base_sha"] == plans["totals"]["candidate_sha"]
                if mode == "Stacked draft PRs":
                    check_source_keyboard_navigation(context, base, source_id, project)

            check_worker_chat_navigation(browser, context, base, output)
            manual_auto_intake(request, base, page, side)

            collaboration = chat(request, base, "Investigate order changes")
            page.goto(f"/c/{collaboration}")
            page.get_by_role("button", name="Plan work").click()
            side.get_by_role("button", name="Board", exact=True).click()
            board = side.get_by_role("region", name="Collaboration board")
            board.get_by_role("button", name="New task").click()
            board.get_by_label("Task title").fill("Check invoice totals")
            board.get_by_label("What should be investigated?").fill("Record failing and passing invoice examples.")
            board.get_by_role("button", name="Create task").click()
            thread = board.get_by_role("region", name="Task thread")
            expect(thread.get_by_role("heading", name="Check invoice totals")).to_be_visible()
            thread.get_by_label("Reply to task").fill("Use the independent verifier for each example.")
            thread.get_by_role("button", name="Reply", exact=True).click()
            expect(thread.get_by_text("Use the independent verifier for each example.")).to_be_visible()
            screenshot(page, output / "chat-desktop-board.png")
            browser.close()
    print("Actual Omnigent passed same-chat handoff and discussion draft, exact-commit evidence, "
          "all four modes, manual Auto intake, mobile, and board collaboration.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    filters = parser.add_mutually_exclusive_group()
    filters.add_argument("--mutations-only", action="store_true")
    filters.add_argument("--work-list-only", action="store_true")
    filters.add_argument("--profile-routing-only", action="store_true")
    filters.add_argument("--owner-publish-only", action="store_true")
    filters.add_argument("--orbit-only", action="store_true")
    filters.add_argument("--mayhem-only", action="store_true")
    filters.add_argument("--orbit-routing-only", action="store_true")
    filters.add_argument("--worker-tree-only", action="store_true")
    args = parser.parse_args()
    smoke(args.checkout.resolve(), args.output.resolve(), mutations_only=args.mutations_only,
          work_list_only=args.work_list_only, profile_routing_only=args.profile_routing_only,
          owner_publish_only=args.owner_publish_only, orbit_only=args.orbit_only, orbit_routing_only=args.orbit_routing_only,
          worker_tree_only=args.worker_tree_only, mayhem_only=args.mayhem_only)
