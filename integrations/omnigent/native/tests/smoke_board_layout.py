"""Exercise the same board navigation on desktop and phone widths."""
import re

from factory.engine import Controller
from playwright.sync_api import expect

VIEWS = ("Overview", "Projects", "Claims", "Runs", "Queue", "Replay", "Health")
BOARD = "/extensions/jomak.factory-board/home"
RECENT = "/extensions/jomak.factory/home"
CLAIM_PATH = "src/orders/" + "order_totals_" * 16 + ".py"


def check_board_layout(context, origin, factory_root, output):
    controller = Controller(factory_root)
    for i in range(16):
        controller.create({
            "title": f"Order management project {i + 1}",
            "goal": "Preserve normal order totals and validate empty orders.",
            "mode": "pr",
        })
    state = controller.state()
    # Keep a held path visible and stable while the fixture polls between view changes.
    state["repository_writers"] = [{"run_id": None, "kind": "board_claim", "paths": [CLAIM_PATH]}]
    results = {}

    for width in (1540, 1100, 390, 320):
        phone = width < 768
        with context.browser.new_context(
            base_url=origin, storage_state=context.storage_state(),
            viewport={"width": width, "height": 840}, is_mobile=phone, has_touch=phone,
        ) as device:
            page = device.new_page()

            def load_state(route):
                if route.request.post_data_json["operation"] == "state":
                    route.fulfill(json=state)
                else:
                    route.continue_()

            page.route("**/v1/extensions/factory-board", load_state)
            page.goto(BOARD)
            surface = page.get_by_test_id("factory-board-surface")
            nav = surface.get_by_role("navigation", name="Factory views")
            heading = surface.get_by_role("heading", name="Factory board", exact=True)
            expect(surface.get_by_role("link", name="Order management project 1", exact=True)).to_be_visible()
            results[width] = {}
            for view in VIEWS:
                tab = nav.get_by_role("button", name=re.compile("^" + view + "$", re.I))
                if phone:
                    tab.tap()
                else:
                    tab.press("Enter")
                expect(tab).to_have_attribute("aria-current", "page")
                if view == "Claims":
                    expect(surface.get_by_text(CLAIM_PATH, exact=True)).to_be_visible()
                    expect(surface.get_by_role("status")).to_have_text("1 held · 0 waiting")
                geometry = surface.evaluate("node => [node.clientWidth, node.scrollWidth, node.clientHeight, node.scrollHeight]")
                results[width][view] = (nav.bounding_box(), heading.bounding_box(), geometry)
                if width in (1540, 390) and view in ("Projects", "Claims"):
                    page.screenshot(path=output / f"board-{width}-{view.lower()}.png", animations="disabled")

            context_query = "&claimsProject=workspace&tag=one&blank=&tag=two"
            claims_url = origin + BOARD + "?view=claims" + context_query + "#claims"
            projects_url = origin + BOARD + "?view=projects" + context_query + "#claims"
            projects_tab = nav.get_by_role("button", name=re.compile("^Projects$", re.I))
            claims_tab = nav.get_by_role("button", name=re.compile("^Claims$", re.I))
            project_link = surface.get_by_role("link", name="Order management project 1", exact=True)

            def check_claims_scope():
                expect(claims_tab).to_have_attribute("aria-current", "page", timeout=15_000)
                expect(surface.get_by_role("combobox", name="Filter claims by project")).to_have_text("Workspace")
                expect(surface.get_by_text(CLAIM_PATH, exact=True)).to_be_visible()

            def switch_tab(tab):
                if phone:
                    tab.tap()
                else:
                    tab.press("Enter")
                    expect(tab).to_be_focused()
                    expect(nav.locator("button:focus-visible")).to_have_count(1)
                expect(tab).to_have_attribute("aria-current", "page")

            page.goto(claims_url)
            check_claims_scope()
            switch_tab(projects_tab)
            expect(project_link).to_be_visible()
            project_url = origin + project_link.get_attribute("href")
            toolbar = (nav.bounding_box(), heading.bounding_box())
            visited_projects_url = page.url
            switch_tab(claims_tab)
            expect(surface.get_by_role("combobox", name="Filter claims by project")).to_be_visible()
            if width in (1540, 320):
                page.screenshot(path=output / f"board-{width}-claims-return.png", animations="disabled")
            assert visited_projects_url == projects_url, visited_projects_url
            expect(page).to_have_url(claims_url)
            check_claims_scope()
            assert (nav.bounding_box(), heading.bounding_box()) == toolbar
            assert surface.evaluate("node => node.scrollWidth <= node.clientWidth"), width

            for move, url, tab in (
                (page.go_back, projects_url, projects_tab),
                (page.go_back, claims_url, claims_tab),
                (page.go_forward, projects_url, projects_tab),
                (page.go_forward, claims_url, claims_tab),
            ):
                move()
                expect(page).to_have_url(url)
                expect(tab).to_have_attribute("aria-current", "page")
                if tab is claims_tab:
                    check_claims_scope()
                else:
                    expect(project_link).to_be_visible()

            selector_url = origin + BOARD + "?view=claims&project=old&run=old&chat=old" + context_query + "#claims"
            page.goto(selector_url)
            check_claims_scope()
            switch_tab(projects_tab)
            expect(page).to_have_url(projects_url)
            expect(project_link).to_be_visible()
            page.go_back()
            expect(page).to_have_url(selector_url)
            check_claims_scope()

            page.goto(project_url)
            project_claims = surface.get_by_role("link", name="Project claims", exact=True)
            expect(project_claims).to_be_visible(timeout=15_000)
            if phone:
                project_claims.tap()
            else:
                project_claims.press("Enter")
            expect(page).to_have_url(origin + BOARD + "?view=claims&claimsProject=ungrouped")
            expect(surface.get_by_role("combobox", name="Filter claims by project")).to_have_text("Ungrouped")
            page.go_back()
            expect(page).to_have_url(project_url)
            expect(project_claims).to_be_visible()

            if not phone:
                board_link = page.get_by_test_id("extension-nav-jomak.factory-board.primary-nav")
                monitor_link = page.get_by_test_id("extension-nav-jomak.factory.primary-nav")
                expect(board_link).to_be_visible()
                expect(monitor_link).to_have_count(0)
                surface.get_by_role("link", name="Recent sessions").press("Enter")
                page.wait_for_url("**" + RECENT)
                monitor = page.get_by_test_id("factory-monitor-surface")
                expect(monitor.get_by_role("heading", name="Recent sessions")).to_be_visible()
                expect(board_link).to_have_attribute("aria-current", "page")
                monitor.get_by_role("link", name="Factory board").press("Enter")
                page.wait_for_url("**" + BOARD)

    with context.browser.new_context(
        base_url=origin, storage_state=context.storage_state(), viewport={"width": 1540, "height": 840},
    ) as monitor_only:
        page = monitor_only.new_page()

        def omit_board(route):
            response = route.fetch()
            catalog = response.json()
            catalog["data"] = [item for item in catalog["data"] if item["id"] != "jomak.factory-board"]
            route.fulfill(response=response, json=catalog)

        page.route("**/v1/extensions", omit_board)
        page.goto(RECENT)
        expect(page.get_by_test_id("extension-nav-jomak.factory.primary-nav")).to_be_visible()
        expect(page.get_by_test_id("extension-nav-jomak.factory-board.primary-nav")).to_have_count(0)

    for width, views in results.items():
        reference = views["Projects"]
        print(f"Factory board at {width}px: Projects and Claims navigation "
              f"{reference[0]['width']:g}px to {views['Claims'][0]['width']:g}px")
        assert reference[2][3] > reference[2][2], (width, "project list should scroll", reference[2])
        for view, (nav, heading, dimensions) in views.items():
            assert (nav, heading) == reference[:2], (width, view, nav, heading, reference[:2])
            assert dimensions[1] <= dimensions[0], (width, view, "horizontal overflow", dimensions)
