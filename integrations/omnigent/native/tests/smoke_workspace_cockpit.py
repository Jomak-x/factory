"""Check workspace activity, private chat context, and navigation on the compiled host."""
import re

from playwright.sync_api import expect


COCKPIT = "/extensions/jomak.factory-board/cockpit"
WORKSPACE_PROMPT = "What needs my attention across my projects?"
CONTEXT_HEADING = "Current Cockpit activity"


def check_workspace_cockpit(browser, context, origin, create_chat, projects, output):
    # An owner-authenticated browser and actual Omnigent session/permission APIs.
    # Stub only the message event, so the check needs no provider or quota.
    page = context.new_page()
    try:
        for number, (name, title) in enumerate((
            ("Order service", "Review missing totals"),
            ("Warehouse tools", "Check shipment labels"),
        ), start=1):
            response = context.request.post("/v1/projects", headers={"Origin": origin}, data={"name": name})
            assert response.ok, response.status
            source = create_chat(title, project_id=response.json()["id"])
            projects[source] = [{
                "id": str(number) * 12, "title": title, "goal": "Verify the fixture result",
                "status": "planning", "approved_revision": None,
                "source_session": source, "tasks": [],
            }]
        # A Factory record with a source Omnigent cannot authorize must stay out of the page and prompt.
        projects["e" * 32] = [{
            "id": "e" * 12, "title": "Inaccessible plan", "goal": "Do not include this plan",
            "status": "planning", "approved_revision": None, "source_session": "e" * 32, "tasks": [],
        }]
        page.goto(COCKPIT)
        cockpit = page.get_by_test_id("factory-cockpit")
        expect(page.get_by_role("link", name="Cockpit", exact=True)).to_have_attribute("aria-current", "page")
        expect(cockpit.get_by_role("link", name="Factory board", exact=True)).to_be_visible()
        expect(cockpit.get_by_text("Review missing totals", exact=True)).to_be_visible()
        expect(cockpit.get_by_text("Check shipment labels", exact=True)).to_be_visible()
        expect(cockpit.get_by_text("Inaccessible plan", exact=True)).to_have_count(0)
        cockpit.get_by_role("combobox", name="Filter by project").click()
        page.get_by_role("option", name="Order service", exact=True).click()
        expect(cockpit.get_by_text("Check shipment labels", exact=True)).to_have_count(0)
        cockpit.get_by_role("button", name="Start workspace chat", exact=True).click()
        page.wait_for_function("""prompt => [...document.querySelectorAll('textarea, [contenteditable]')]
            .some(node => (node.value ?? node.textContent).includes(prompt))""", arg=WORKSPACE_PROMPT)
        expect(page.get_by_text(CONTEXT_HEADING, exact=False)).to_have_count(0)

        workspace = create_chat("Cockpit", labels={"factory_chat_mode": "orbit", "factory_cockpit": "workspace"})
        events = []

        def receive_event(route):
            payload = route.request.post_data_json
            if route.request.method == "POST" and payload.get("type") == "message":
                events.append(payload)
                route.fulfill(json={"queued": True})
            else:
                route.continue_()

        page.route(f"**/v1/sessions/{workspace}/events", receive_event)
        page.goto(COCKPIT)
        pane = cockpit.get_by_role("region", name="Workspace chat")
        expect(pane.get_by_role("link", name="Open chat", exact=True)).to_have_attribute("href", f"/c/{workspace}")
        expect(pane.get_by_test_id("side-chat-input")).to_be_visible()
        page.screenshot(path=output / "omnigent-workspace-cockpit.png", animations="disabled")
        pane.get_by_test_id("side-chat-input").fill("Which project needs review?")
        with page.expect_response(f"**/v1/sessions/{workspace}/events"):
            pane.get_by_test_id("side-chat-send").click()
        assert len(events) == 1
        message = str(events[0]["data"])
        assert all(value in message for value in ("Which project needs review?", CONTEXT_HEADING,
                                                  "Review missing totals", "Check shipment labels"))
        assert "Inaccessible plan" not in message

        with browser.new_context(base_url=origin, storage_state=context.storage_state(),
                                 viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True) as phone:
            mobile = phone.new_page()
            mobile.goto(COCKPIT)
            surface = mobile.get_by_test_id("factory-cockpit")
            expect(surface.get_by_text("Review missing totals", exact=True)).to_be_visible()
            mobile.screenshot(path=output / "omnigent-workspace-cockpit-mobile.png", animations="disabled")
            surface.get_by_role("button", name="Chat", exact=True).click()
            expect(surface.get_by_test_id("side-chat-input")).to_be_visible()
            assert mobile.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")

        # Sharing after the pane has mounted must prevent the next context-bearing send.
        page.reload()
        expect(pane.get_by_test_id("side-chat-input")).to_be_visible()
        page.route(f"**/v1/sessions/{workspace}/permissions*", lambda route: route.fulfill(json={
            "permissions": [{"user_id": "fixture-recipient", "level": 1}], "next_cursor": None,
        }))
        pane.get_by_test_id("side-chat-input").fill("This activity should stay private")
        pane.get_by_test_id("side-chat-send").click()
        expect(pane.get_by_test_id("side-chat-command-notice")).to_contain_text("private chat")
        expect(pane.get_by_test_id("side-chat-input")).to_have_value(re.compile("stay private"))
        assert len(events) == 1
    finally:
        page.close()
    print("Cockpit showed project activity and sent workspace context only in the private chat.", flush=True)
