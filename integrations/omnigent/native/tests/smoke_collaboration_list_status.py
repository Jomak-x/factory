"""Distinguish a failed collaboration list poll from a current task-specific read."""
import re

from playwright.sync_api import expect

from smoke_chat_factory import chat


def check_collaboration_list_status(context, origin, pinned):
    source = chat(context.request, origin, "Claim state report")
    path = f"/v1/extensions/factory-chat/{source}/board"

    def act(action, **fields):
        response = context.request.post(path, headers={"Origin": origin, "X-Omnigent-Factory-Chat": "1"},
                                        data={"action": action, **fields})
        assert response.ok, (action, response.status)
        return response.json()

    title = "Inspect synthetic orders"
    task = act("create", title=title, description="Check totals")["task"]
    task_id = task["id"]
    act("start_swarm", commit=pinned, scopes=["src"])
    for width in (390, 1540):
        page = context.new_page()
        page.set_viewport_size({"width": width, "height": 844})
        failure = None

        def intercept(route):
            body = route.request.post_data_json
            if failure and body.get("action") == "state" and not body.get("task_id"):
                route.fulfill(status=failure, json={"detail": f"Collaboration list returned {failure}"})
            else:
                route.continue_()

        try:
            act("claim", task_id=task_id, role="investigator")
            claimed = next(t for t in act("state")["tasks"] if t["id"] == task_id)
            page.route("**" + path, intercept)
            page.goto("/extensions/jomak.factory-board/home?chat=" + source)
            board = page.get_by_role("region", name="Collaboration board")
            row = board.get_by_role("button", name=re.compile(title))
            heading = board.get_by_role("heading", name="Claimed · 1", exact=True)
            reports = board.get_by_role("region", name="Investigations")
            expect(heading).to_be_visible(timeout=15_000)
            expect(reports.locator("summary")).to_contain_text("Complete", timeout=20_000)
            board.get_by_role("button", name="New task", exact=True).click()
            announcement = board.get_by_label("What should be investigated?")
            announcement.fill("Unsent investigation detail")
            failure = 503
            act("release", task_id=task_id, fence=claimed["claim"]["fence"])
            released = next(t for t in act("state")["tasks"] if t["id"] == task_id)
            assert released["state"] == "ready" and released["claim"] is None
            expect(board.get_by_role("alert")).to_contain_text("Collaboration list returned 503", timeout=12_000)
            expect(heading).to_have_count(0)
            expect(row).to_contain_text("Status unconfirmed")
            expect(reports).to_have_count(0)
            expect(announcement).to_have_value("Unsent investigation detail")
            row.press("Enter")
            dialog = page.get_by_role("dialog", name="Task detail")
            expect(dialog.get_by_role("button", name="Claim task")).to_be_visible()
            editor = dialog.get_by_placeholder("Reply to task…")
            editor.fill("Unsent task reply")
            retry = dialog.get_by_role("button", name="Retry board list")
            expect(retry).to_be_visible()
            failure = None
            with page.expect_request(lambda req: req.url.endswith(path) and
                                     req.post_data_json.get("action") == "state" and
                                     not req.post_data_json.get("task_id")):
                retry.press("Enter")
            expect(retry).to_have_count(0)
            expect(editor).to_have_value("Unsent task reply")
            expect(editor).to_be_focused()
            page.keyboard.press("Escape")
            expect(row).to_be_focused()
            expect(row).to_contain_text("Ready")
            expect(reports.locator("summary")).to_contain_text("Complete")
            expect(announcement).to_have_value("Unsent investigation detail")
            row.press("Enter")
            failure = 403
            expect(page.get_by_role("alert")).to_contain_text("Collaboration list returned 403", timeout=12_000)
            expect(dialog).to_have_count(0)
            expect(row).to_have_count(0)
            failure = None
            expect(row).to_be_visible(timeout=12_000)
            row.press("Enter")
            expect(editor).to_have_value("")
            page.keyboard.press("Escape")
            board.get_by_role("button", name="New task", exact=True).click()
            expect(announcement).to_have_value("")
        finally:
            page.close()
