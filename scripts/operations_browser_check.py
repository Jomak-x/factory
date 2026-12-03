"""Exercise the operation controls against a fresh Factory Demo."""

import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


base_url = os.getenv("FACTORY_BROWSER_URL", "http://127.0.0.1:3094")
output = Path(os.getenv("FACTORY_BROWSER_OUTPUT", "/tmp/factory-browser"))
output.mkdir(parents=True, exist_ok=True)


with sync_playwright() as playwright:
    browser = playwright.chromium.launch(
        executable_path=os.getenv("FACTORY_CHROMIUM") or None,
    )
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    page.goto(base_url)
    page.get_by_role("button", name="Load demo project").click()
    page.get_by_role("button", name="Review and approve").click()
    page.get_by_role("button", name="Approve and start").click()
    queue = page.get_by_role("region", name="Task queue")
    tag_task = queue.locator("article").filter(has_text="Ignore case in order tags")
    expect(tag_task).to_contain_text("Waiting for Handle empty order totals")
    expect(tag_task).to_contain_text("Blocked")

    page.get_by_role("button", name="Handle empty order totals").click()
    drawer = page.locator("#inspector")
    expect(drawer.get_by_text("2/2 checks passed", exact=True)).to_be_visible(timeout=30000)
    expect(drawer.get_by_role("heading", name="Simulated draft PR", exact=False)).to_be_visible()
    expect(drawer.get_by_text("Reviewer challenge", exact=True)).to_have_count(2)
    drawer.get_by_role("button", name="Checks and review").click()
    expect(drawer.get_by_text("Independent verification", exact=True)).to_have_count(3)
    expect(drawer.get_by_text("Task queued", exact=True)).to_have_count(0)
    drawer.get_by_role("button", name="Close").click()
    page.keyboard.press("Escape")

    page.get_by_role("button", name="Pause queue").click()
    expect(page.get_by_role("button", name="Resume queue")).to_be_visible()
    page.get_by_role("button", name="Renew budget").click()
    page.get_by_label("Minutes").fill("4")
    page.get_by_role("dialog").get_by_role("button", name="Renew budget").click()
    expect(page.get_by_text("4 min limit", exact=True)).to_be_visible()
    page.screenshot(path=output / "factory-queue-controls.png")

    page.get_by_role("button", name="Health").click()
    expect(page.get_by_role("heading", name="Verification receipts")).to_be_visible()
    expect(page.get_by_role("heading", name="Stage timing")).to_be_visible()
    expect(page.get_by_role("table").get_by_role("row").nth(1)).to_be_visible()
    page.screenshot(path=output / "factory-health.png")

    page.get_by_role("button", name="Projects", exact=True).click()
    page.get_by_role("button", name="Order processing improvements").click()
    page.get_by_role("button", name="Stop project").click()
    page.get_by_role("dialog").get_by_role("button", name="Stop project").click()
    expect(page.get_by_text("Complete", exact=True)).to_be_visible()
    expect(tag_task).to_contain_text("Cancelled")

    mobile = browser.new_page(viewport={"width": 320, "height": 770}, is_mobile=True, has_touch=True)
    mobile.goto(f"{base_url}/?view=health")
    expect(mobile.get_by_role("heading", name="Verification receipts")).to_be_visible()
    assert mobile.locator("body").evaluate("node => node.scrollWidth") <= 320

    # Check the explicitly requested provider interaction using a browser route stub.
    planner = browser.new_page()
    requests = []
    planner.route("**/api/state", lambda route: route.fulfill(json={
        "backend": "live", "projects": [], "replays": [], "planner_available": True,
        "profiles": [{"id": "default", "title": "Default", "skills": []},
                     {"id": "qa", "title": "QA", "skills": [{"name": "Review", "roles": ["planner"], "digest": "a" * 64}]}],
    }))

    def suggest(route):
        requests.append(route.request.post_data_json)
        route.fulfill(json={"tasks": [{"key": "test-legacy", "title": "Check legacy migration",
                                     "description": "Verify old records still parse.", "depends": []}]})

    planner.route("**/api/plan/suggest", suggest)
    planner.goto(base_url)
    planner.get_by_role("button", name="New project").click()
    planner.get_by_label("Project name").fill("Migration maintenance")
    planner.get_by_label("Goal").fill("Keep legacy results readable.")
    planner.get_by_label("Execution profile").select_option("qa")
    expect(planner.get_by_text("a" * 64)).to_be_visible()
    assert not requests
    planner.get_by_role("button", name="Suggest tasks").click()
    expect(planner.get_by_label("Title", exact=True)).to_have_value("Check legacy migration")
    assert [request["profile"] for request in requests] == ["qa"]
    assert errors == [], errors
    print("Passed: queue blockers, evidence filter, pause, budget renewal, stop, metrics, mobile, and opt-in planner UI.")
