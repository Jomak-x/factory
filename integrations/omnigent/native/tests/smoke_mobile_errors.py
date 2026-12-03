"""Mobile text geometry for errors returned to native Factory controls."""
from playwright.sync_api import expect


def detail_text(prefix, length):
    return prefix + "x" * (length - len(prefix))


def alert_geometry(alert, message):
    expect(alert).to_have_text(message, timeout=15_000)
    return alert.evaluate("""node => {
      const range = document.createRange();
      range.selectNodeContents(node);
      const lines = [...range.getClientRects()].filter(rect => rect.width > 0);
      return {
        wraps: lines.length > 1,
        fits: node.scrollWidth <= node.clientWidth + 1 &&
          lines.every(rect => rect.left >= -1 && rect.right <= innerWidth + 1),
        right: Math.max(...lines.map(rect => rect.right)),
        width: innerWidth
      };
    }""")


def check_source_errors(context, source):
    page = context.new_page()
    page.set_viewport_size({"width": 390, "height": 844})
    review = detail_text("Review", 300)
    command = detail_text("Sync", 512)
    try:
        def fail_sync(route):
            if route.request.post_data_json["action"] == "sync":
                route.fulfill(status=409, json={"detail": command})
            else:
                route.continue_()

        page.route(f"**/v1/extensions/factory-chat/{source}", fail_sync)
        page.route(f"**/v1/sessions/{source}/resources/github?*", lambda route:
                   route.fulfill(status=409, json={"detail": review}))
        page.goto("/c/" + source)
        activity = page.locator('[aria-label="Factory activity"]')
        activity.get_by_role("button", name="Open review", exact=True).click()
        review_bounds = alert_geometry(activity.get_by_role("alert"), review)
        activity.get_by_role("button", name="Run details", exact=True).click()
        drawer = page.get_by_test_id("factory-chat-drawer")
        drawer.get_by_role("button", name="Refresh CI", exact=True).click()
        command_bounds = alert_geometry(drawer.get_by_role("alert").filter(has_text=command), command)
        for kind, bounds in (("review", review_bounds), ("sync", command_bounds)):
            assert bounds["wraps"] and bounds["fits"], (kind, review_bounds, command_bounds)
    finally:
        page.close()
