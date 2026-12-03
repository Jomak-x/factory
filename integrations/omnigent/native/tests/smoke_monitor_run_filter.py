"""Find one run among similar projects on the authenticated native monitor."""
from urllib.parse import urlencode

from playwright.sync_api import expect

from factory.engine import Controller
from smoke_chat_factory import chat


def check_monitor_run_filter(context, origin, factory_root, output):
    controller = Controller(factory_root)
    target = None

    def seed(project_title, source, tasks):
        project = controller.create({
            "title": project_title, "goal": "Check the release backlog", "mode": "auto",
            "max_tasks": len(tasks), "tasks": [
                {"key": key, "title": title, "description": "Review this check", "depends": []}
                for key, title in zip(("totals", "tags", "names"), tasks)
            ],
        }, source)
        controller.project_action(project["id"], "approve", 1)
        controller.project_action(project["id"], "pause")
        return next(p for p in controller.state()["projects"] if p["id"] == project["id"])

    for chat_title, project_title in (("Harbor launch", "Checkout release"), ("Payroll close", "Totals release"),
                                      ("Partner launch", "Retail release"), ("May close", "Invoices release")):
        source = chat(context.request, origin, chat_title)
        project = seed(project_title, source, ["Check totals", "Check tags", "Review invoices"])
        if chat_title == "Harbor launch":
            run = project["tasks"][0]["run"]
            target = (source, project["id"], run["id"])
    source, project_id, run_id = target
    href = "/c/" + source + "?" + urlencode({"project": project_id, "run": run_id})
    task_link = "/extensions/jomak.factory-board/home?" + urlencode({
        "view": "projects", "project": project_id, "run": run_id,
    })
    for width in (1540, 390):
        page = context.new_page()
        page.set_viewport_size({"width": width, "height": 844})
        target_state = "build"

        def step_worker(route):
            if route.request.post_data_json.get("operation") != "state":
                route.continue_()
                return
            response = route.fetch()
            assert response.ok
            snapshot = response.json()
            project = next(p for p in snapshot["projects"] if p["id"] == project_id)
            # Step two synthetic workers independently in the actual authenticated snapshot.
            for task in project["tasks"]:
                if task["key"] in ("totals", "tags"):
                    task["run"]["state"] = target_state if task["key"] == "totals" else "build"
            route.fulfill(response=response, json=snapshot)

        page.route("**/v1/extensions/factory-board", step_worker)
        try:
            path = "/extensions/jomak.factory/home?view=overview"
            page.goto(path)
            monitor = page.get_by_test_id("factory-monitor-surface")
            actual = monitor.locator(f'a[href="{href}"]')
            expect(actual).to_be_visible()
            field = monitor.get_by_role("searchbox", name="Filter runs")
            expect(field).to_be_visible()
            field.press_sequentially("  hArBoR   totals ")
            count = monitor.get_by_role("status").filter(has_text="1 matching run")
            expect(count).to_be_visible()
            task = monitor.locator(f'a[href="{task_link}"]')
            expect(task).to_contain_text("Check totals")
            expect(task).to_contain_text("Building")
            target_state = "awaiting_ci"
            expect(task).to_contain_text("Awaiting required CI", timeout=15_000)
            expect(field).to_have_value("  hArBoR   totals ")
            expect(field).to_be_focused()
            expect(actual).to_have_attribute("href", href)
            field.fill("Harbor")
            expect(monitor.get_by_role("link").filter(has_text="Building")).to_be_visible()
            expect(task).to_contain_text("Awaiting required CI")
            field.fill("Harbor totals")
            expect(actual).to_have_accessible_name("Source chat · Harbor launch")
            expect(monitor.get_by_role("link", name="Source chat · Payroll close", exact=True)).to_have_count(0)
            assert field.evaluate("el => el.getBoundingClientRect().right <= innerWidth")
            page.screenshot(path=output / f"monitor-filter-{width}.png", animations="disabled")
            actual.press("Enter")
            expect(page).to_have_url(origin + href)
            page.go_back()
            expect(field).to_have_value("Harbor totals")
            expect(count).to_be_visible()
            page.reload()
            expect(count).to_be_visible()
            field.fill("Checkout release")
            expect(monitor.get_by_role("status").filter(has_text="3 matching runs")).to_be_visible()
            field.fill(run_id)
            expect(actual).to_be_visible()
            expect(count).to_be_visible()
            if width == 390:
                field.fill("Late shipment")
                expect(monitor.get_by_text("No matching runs.", exact=True)).to_be_visible()
                seed("Late shipment", source, ["Check addresses"])
                expect(count).to_be_visible(timeout=15_000)
            field.fill("no-run-with-this-label")
            expect(monitor.get_by_text("No matching runs.", exact=True)).to_be_visible()
            expect(actual).to_have_count(0)
            monitor.get_by_role("button", name="Clear run filter").press("Enter")
            expect(field).to_be_focused()
            expect(field).to_have_value("")
            expect(page).to_have_url(origin + path)
            expect(actual).to_be_visible()
            expect(monitor.get_by_role("link", name="Source chat · Payroll close", exact=True).first).to_be_visible()
        finally:
            page.close()
    print("Verified monitor filtering, CI transitions, current source links, keyboard clearing and navigation.", flush=True)
