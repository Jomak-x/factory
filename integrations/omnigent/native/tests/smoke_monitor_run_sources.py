"""Distinguish otherwise identical runs by their originating chat in the native monitor."""
from urllib.parse import urlencode

from playwright.sync_api import expect

from smoke_chat_factory import chat


def check_monitor_run_sources(context, origin, output):
    task_title = "Check invoice totals"
    project_title = "Invoice totals"
    titles = ("Audit" + "W" * 96, "Release coordination")
    fixtures = []
    for title in titles:
        source = chat(context.request, origin, title)
        path = f"/v1/extensions/factory-chat/{source}"
        headers = {"Origin": origin, "X-Omnigent-Factory-Chat": "1"}
        staged = context.request.post(path, headers=headers, data={"action": "stage", "plan": {
            "title": project_title, "goal": "Verify invoice totals", "mode": "pr",
            "tasks": [{"key": "totals", "title": task_title, "description": "Check existing orders."}],
        }})
        assert staged.ok, (staged.status, staged.text())
        project = staged.json()["projects"][0]
        sent = context.request.post(path, headers=headers, data={
            "action": "send", "project_id": project["id"], "revision": project["revision"],
        })
        assert sent.ok, (sent.status, sent.text())
        run = sent.json()["projects"][0]["tasks"][0]["run"]
        fixtures.append((source, "/c/" + source + "?" + urlencode({"project": project["id"], "run": run["id"]})))
    # The host already knows two chats with this title. Its exact ID must distinguish the run link.
    chat(context.request, origin, titles[1])
    page = context.new_page()
    try:
        page.set_viewport_size({"width": 390, "height": 844})
        monitor_path = "/extensions/jomak.factory/home"
        page.goto(monitor_path)
        monitor = page.get_by_test_id("factory-monitor-surface")
        for title, (source, target) in zip(titles, fixtures):
            expected = f"Source chat · {title}" + (f" · {source}" if title == titles[1] else "")
            link = monitor.get_by_role("link", name=expected, exact=True)
            expect(link).to_have_attribute("href", target, timeout=15_000)
            expect(link).to_have_text(expected)
            row = link.locator("..")
            expect(row).to_contain_text(project_title)
            expect(row).to_contain_text(task_title)
            assert link.evaluate("""(el, mustWrap) => {
                const text = document.createRange();
                text.selectNodeContents(el);
                const lines = [...text.getClientRects()];
                const row = el.parentElement.getBoundingClientRect();
                const box = el.getBoundingClientRect();
                return (!mustWrap || lines.length > 1) && el.scrollWidth <= el.clientWidth + 1 &&
                    row.left >= -1 && row.right <= innerWidth + 1 && lines.every(line =>
                        line.left >= box.left - 1 && line.right <= box.right + 1 &&
                        line.top >= box.top - 1 && line.bottom <= box.bottom + 1);
            }""", title == titles[0])
            link.focus()
            if title == titles[0]:
                page.screenshot(path=output / "monitor-run-sources-mobile.png", animations="disabled")
            link.press("Enter")
            expect(page).to_have_url(origin + target)
            page.go_back()
            expect(monitor).to_be_visible()

        # The board snapshot still identifies chats outside the recent sessions list.
        source, target = fixtures[0]

        def omit_source(route):
            response = route.fetch()
            payload = response.json()
            payload["data"] = [session for session in payload["data"] if session["id"] != source]
            route.fulfill(response=response, json=payload)

        page.route("**/v1/sessions?limit=12&**", omit_source)
        page.reload(wait_until="domcontentloaded")
        link = monitor.locator(f'a[href="{target}"]')
        expect(monitor.get_by_role("link", name=f"Source chat · {titles[1]} · {fixtures[1][0]}")).to_be_visible()
        expect(link).to_have_accessible_name("Source chat · " + titles[0])

        # With neither title source available, the link still identifies the correct chat.
        def omit_source_info(route):
            if route.request.post_data_json.get("operation") != "state":
                route.continue_()
                return
            response = route.fetch()
            payload = response.json()
            payload.get("source_chat_info", {}).pop(source, None)
            route.fulfill(response=response, json=payload)

        page.route("**/v1/extensions/factory-board", omit_source_info)
        page.reload(wait_until="domcontentloaded")
        expect(link).to_have_accessible_name("Source chat · " + source)
        expect(link).to_have_text("Source chat · " + source)
        page.goto("/extensions/jomak.factory-board/home")
        board_link = page.get_by_test_id("factory-board-surface").locator(f'a[href="{target}"]')
        expect(board_link).to_have_accessible_name("Source chat")
        print("Verified monitor run origins, exact keyboard destinations, and 390px link bounds.", flush=True)
    finally:
        page.close()
