"""Browser verification and review captures against a fresh Factory demo instance."""

import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


base_url = os.getenv("FACTORY_BROWSER_URL", "http://127.0.0.1:3093")
out = Path(os.getenv("FACTORY_BROWSER_OUTPUT", "/tmp/factory-browser"))
out.mkdir(parents=True, exist_ok=True)

with sync_playwright() as playwright:
    browser = playwright.chromium.launch(
        executable_path=os.getenv("FACTORY_CHROMIUM") or None,
    )
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    page.goto(base_url)
    expect(page.get_by_role("heading", name="Factory cockpit")).to_be_visible()
    expect(page.get_by_text("Connected", exact=True)).to_be_visible()
    page.get_by_role("button", name="Review guide").click()
    expect(page.get_by_role("dialog")).to_contain_text("Inspect a run")
    page.get_by_role("button", name="Close", exact=True).click()

    page.get_by_role("button", name="Load demo project").click()
    expect(page.get_by_role("heading", name="Order processing improvements")).to_be_visible()
    page.get_by_role("button", name="Review and approve").click()
    expect(page.get_by_role("dialog")).to_contain_text("Authorize Auto mode")
    page.get_by_role("button", name="Approve and start").click()

    page.get_by_role("button", name="Handle empty order totals").click()
    drawer = page.locator("#inspector")
    expect(drawer.get_by_role("heading", name="Simulated draft PR", exact=False)).to_be_visible(timeout=30000)
    expect(drawer.get_by_text("Reviewer challenge", exact=True)).to_have_count(2)
    expect(drawer.get_by_text("Independent verification", exact=True)).to_have_count(3)
    expect(drawer.get_by_text("2/2 checks passed", exact=True)).to_be_visible()
    expect(drawer.get_by_role("heading", name="Candidate diff")).to_be_visible()
    page.screenshot(path=out / "factory-review.png")
    page.get_by_role("button", name="Demo merge").click()
    page.locator("#dialog").get_by_role("button", name="Demo merge").click()
    expect(drawer.get_by_text("Merged", exact=True).first).to_be_visible()
    drawer.get_by_role("button", name="Close").click()

    page.get_by_role("button", name="Replay lab").click()
    page.get_by_role("button", name="Run demo replay").click()
    expect(page.get_by_role("heading", name="Baseline · 1/2 passed")).to_be_visible()
    expect(page.get_by_role("heading", name="Proposed · 2/2 passed")).to_be_visible()
    page.screenshot(path=out / "factory-replay.png")
    page.get_by_role("button", name="Draft improvement plan").click()
    expect(page.get_by_role("heading", level=1, name="Preserve the verified improvement")).to_be_visible()
    expect(page.get_by_role("button", name="Approve revision")).to_be_visible()

    mobile = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    mobile.goto(base_url)
    expect(mobile.get_by_role("heading", name="Factory cockpit")).to_be_visible()
    assert mobile.locator("body").evaluate("element => element.scrollWidth") <= 390
    mobile.screenshot(path=out / "factory-mobile.png")
    assert errors == [], errors
    print("Passed browser flow: approval, multi-round review, exact-candidate checks, demo merge, replay, and mobile layout.")
