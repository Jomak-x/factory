"""Follow repository claims through the authenticated Board and real scheduler."""
import re
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from factory.engine import Controller
from playwright.sync_api import expect

from smoke_board_layout import BOARD
from smoke_chat_factory import chat, receipt, screenshot


def check_board_claims(context, origin, factory_root, output):
    controller = Controller(factory_root)
    request = context.request
    owner_title = "Correct empty order totals"
    archive_title = "Reserve archive exports"
    waiting_title = "Normalize customer initials"
    archive_path = "tests/" + "order_archive_export_" * 11 + ".py"
    wanted = ["orders.py", "Src/Orders/line.py", archive_path, "src/quality.py"]
    all_claims = BOARD + "?view=claims"
    stale_url = "/factory?view=claims&tag=one&blank=&tag=two&project=stale&run=stale&chat=stale#claims"
    stale_query = stale_url.split("?", 1)[1].removesuffix("#claims")

    def post(path, data, *, board=False):
        header = "X-Omnigent-Factory-Board" if board else "X-Omnigent-Factory-Chat"
        response = request.post(path, headers={"Origin": origin, header: "1"}, data=data)
        assert response.ok, (path, data, response.status, response.text())
        return response.json()

    def board(operation, **params):
        return post("/v1/extensions/factory-board", {"operation": operation, **params}, board=True)

    def plan(title, key, paths):
        return {"title": title + " plan", "goal": "Keep the approved edit scope.", "mode": "pr",
                "tasks": [{"key": key, "title": title, "write_paths": paths, "depends": [],
                           "description": "Validate the existing order behavior."}]}

    def start_chat_plan(project_name, title, key, paths):
        response = request.post("/v1/projects", headers={"Origin": origin}, data={"name": project_name})
        assert response.ok, response.text()
        native_id = response.json()["id"]
        source = chat(request, origin, title + " chat", project_id=native_id)
        url = f"/v1/extensions/factory-chat/{source}"
        project = post(url, {"action": "stage", "plan": plan(title, key, paths)})["projects"][0]
        post(url, {"action": "send", "project_id": project["id"], "revision": project["revision"]})
        return native_id, source, receipt(request, origin, source)

    def run_link(project, run):
        return BOARD + f"?view=projects&project={project['id']}&run={run['id']}"

    def take_over(run, action):
        assert controller.step(), run
        assert controller.run_record(run["id"])["run"]["base_sha"], run
        action()
        assert controller.step(), run
        assert controller.run_record(run["id"])["run"]["repository_reserved"], run

    def claims(page):
        return page.get_by_role("region", name="Edit claims", exact=True)

    def row(page, project, run):
        return claims(page).locator(f'section > ul > li:has(> div > a[href="{run_link(project, run)}"])')

    def check_project_history(page, *, touch=False, released=False):
        region = claims(page)
        picker = region.get_by_role("combobox", name="Filter claims by project")
        clear = region.get_by_role("button", name="Clear project filter", exact=True)
        summary = region.get_by_text(re.compile(r"^Recent releases"))
        surface = page.get_by_test_id("factory-board-surface")

        def activate(control):
            if touch:
                control.tap()
            else:
                control.press("Enter")

        def choose(title):
            current = picker.inner_text()
            activate(picker)
            option = page.get_by_role("option", name=title, exact=True)
            if touch:
                option.tap()
            else:
                expect(page.get_by_role("option", name=current, exact=True)).to_be_focused()
                page.keyboard.press("Home")
                for item in page.get_by_role("option").all():
                    expect(item).to_be_focused()
                    if item.inner_text() == title:
                        break
                    page.keyboard.press("ArrowDown")
                expect(option).to_be_focused()
                page.keyboard.press("Enter")
            expect(picker).to_be_focused()

        def state(title, scope, counts, visible, history=()):
            suffix = f"&claimsProject={scope}" if scope else ""
            expect(page).to_have_url(f"{origin}{BOARD}?{stale_query}{suffix}#claims")
            expect(picker).to_have_text(title)
            expect(clear).to_have_count(int(bool(scope)))
            expect(region.get_by_role("status")).to_have_text(counts)
            for claim_row, is_visible in zip(active_rows, visible, strict=True):
                expect(claim_row).to_have_count(int(is_visible))
                if is_visible:
                    expect(claim_row).to_be_visible()
            if history:
                expect(summary).to_have_text(f"Recent releases {len(history)}")
                if not summary.evaluate("node => node.parentElement.open"):
                    activate(summary)
                for release_title in (owner_title, archive_title):
                    expect(region.get_by_role("link", name=release_title, exact=True)).to_have_count(
                        int(release_title in history))
            else:
                expect(summary).to_have_count(0)
            picker.scroll_into_view_if_needed()
            assert picker.bounding_box() == picker_box, (scope, picker.bounding_box(), picker_box)
            assert surface.evaluate("node => node.scrollWidth <= node.clientWidth"), page.viewport_size
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), page.viewport_size

        def all_projects():
            state("All projects", None, "0 held · 0 waiting" if released else "2 held · 1 waiting",
                  (False, False, False) if released else (True, True, True),
                  (owner_title, archive_title) if released else ())

        def fulfillment():
            state("Fulfillment", native_id, "0 held · 1 waiting", (False, False, True))

        def archive_project():
            state("Archive", archive_id, "0 held · 0 waiting" if released else "1 held · 0 waiting",
                  (False, not released, False), (archive_title,) if released else ())

        page.goto(stale_url)
        expect(picker).to_have_text("All projects")
        picker_box = picker.bounding_box()
        active_rows = (row(page, holder, owner), row(page, archive, archived), row(page, project, waiting))
        all_projects()
        if not released:
            choose("Fulfillment")
            fulfillment()
        choose("Archive")
        archive_project()
        page.go_back()
        (all_projects if released else fulfillment)()
        page.go_forward()
        archive_project()
        activate(clear)
        expect(picker).to_be_focused()
        all_projects()
        page.go_back()
        archive_project()
        page.go_forward()
        all_projects()
        choose("Archive")
        archive_project()
        choose("All projects")
        all_projects()

    page = context.new_page()
    page.set_default_timeout(12_000)
    try:
        holder = board("createProject", body=plan(owner_title, "totals", ["ORDERS.PY", "src/orders"]))
        board("projectAction", id=holder["id"], body={"action": "approve", "revision": holder["revision"]})
        holder = next(p for p in board("state")["projects"] if p["id"] == holder["id"])
        owner = holder["tasks"][0]["run"]
        take_over(owner, lambda: board("runAction", id=owner["id"], body={"action": "takeover"}))

        archive_id, archive_source, archive = start_chat_plan("Archive", archive_title, "tags", [archive_path])
        archived = archive["tasks"][0]["run"]
        archive_url = f"/v1/extensions/factory-chat/{archive_source}"
        take_over(archived, lambda: post(archive_url, {"action": "takeover", "project_id": archive["id"],
                                                       "run_id": archived["id"]}))
        native_id, source, project = start_chat_plan("Fulfillment", waiting_title, "names", wanted)
        waiting = project["tasks"][0]["run"]
        assert waiting["repository_blocked_paths"] == wanted[:3], waiting
        assert not controller.step(), "The conflicting build must remain idle while the two owners hold its paths"

        page.goto(all_claims)
        waiting_row = row(page, project, waiting)
        expect(waiting_row.get_by_text("Waiting", exact=True)).to_be_visible()
        screenshot(page, output / "claims-conflict-desktop.png")
        expect(row(page, holder, owner).get_by_text("Handed back", exact=True)).to_be_visible()
        expect(row(page, archive, archived).get_by_text("Handed back", exact=True)).to_be_visible()
        requested = waiting_row.get_by_role("list", name="Requested paths", exact=True)
        for path in wanted[:3]:
            expect(requested.get_by_text(path, exact=True)).to_be_visible()
        expect(requested.get_by_text(wanted[3], exact=True)).to_have_count(0)
        first_blocker = waiting_row.get_by_role("link", name=owner_title, exact=True)
        second_blocker = waiting_row.get_by_role("link", name=archive_title, exact=True)
        expect(first_blocker).to_have_attribute("href", run_link(holder, owner))
        expect(second_blocker).to_have_attribute("href", run_link(archive, archived))

        history_page = context.new_page()
        try:
            check_project_history(history_page)
        finally:
            history_page.close()

        picker = claims(page).get_by_role("combobox", name="Filter claims by project")
        picker.press("Enter")
        page.get_by_role("option", name="Fulfillment", exact=True).press("Enter")
        expect(page).to_have_url(origin + all_claims + f"&claimsProject={native_id}")
        page.reload()
        expect(picker).to_have_text("Fulfillment")
        expect(row(page, holder, owner)).to_have_count(0)
        expect(row(page, archive, archived)).to_have_count(0)
        expect(first_blocker).to_be_visible()
        expect(second_blocker).to_be_visible()

        for width in (390, 320):
            with context.browser.new_context(base_url=origin, storage_state=context.storage_state(),
                    viewport={"width": width, "height": 844}, is_mobile=True, has_touch=True) as mobile:
                phone = mobile.new_page()
                if width == 320:
                    check_project_history(phone, touch=True)
                phone.goto(all_claims)
                phone_picker = claims(phone).get_by_role("combobox", name="Filter claims by project")
                phone_picker.tap()
                phone.get_by_role("option", name="Fulfillment", exact=True).tap()
                expect(row(phone, project, waiting).get_by_text(archive_path, exact=True)).to_be_visible()
                surface = phone.get_by_test_id("factory-board-surface")
                assert surface.evaluate("node => node.scrollWidth <= node.clientWidth"), width
                screenshot(phone, output / f"claims-conflict-{width}.png")

        # Follow the owner link from the filtered waiter to exercise both release confirmations.
        first_blocker.press("Enter")
        controls = page.get_by_role("region", name="Run controls", exact=True)
        release = controls.get_by_role("button", name="Release editing access", exact=True)
        release.press("Enter")
        controls.get_by_role("button", name="Back", exact=True).press("Enter")
        assert controller.run_record(owner["id"])["run"]["repository_reserved"]
        release.press("Enter")
        controls.get_by_role("button", name="Confirm release editing access", exact=True).press("Enter")
        expect(release).to_have_count(0)
        page.go_back()
        expect(first_blocker).to_have_count(0, timeout=12_000)
        expect(second_blocker).to_be_visible()
        expect(requested.get_by_role("listitem")).to_have_count(1)
        assert not controller.step(), "Releasing only one of two blocking claims cannot promote the waiter"

        second_blocker.press("Enter")
        archive_chat = f"/c/{archive_source}?project={archive['id']}&run={archived['id']}"
        page.locator(f'a[href="{archive_chat}"]').first.press("Enter")
        page.get_by_role("button", name="Release editing access", exact=True).press("Enter")
        expect(page.get_by_role("button", name="Release editing access", exact=True)).to_have_count(0)
        page.goto(all_claims)
        expect(claims(page).get_by_text("No paths held or waiting", exact=True)).to_be_visible()
        expect(waiting_row).to_have_count(0)
        page.get_by_text(re.compile(r"^Recent releases")).press("Enter")
        expect(claims(page).get_by_text("Released editing access", exact=True)).to_have_count(2)
        check_project_history(page, released=True)
        with context.browser.new_context(base_url=origin, storage_state=context.storage_state(),
                viewport={"width": 320, "height": 844}, is_mobile=True, has_touch=True) as mobile:
            check_project_history(mobile.new_page(), touch=True, released=True)
        print("Verified Claims selection, Clear, All projects and Back/Forward at 1540px keyboard and 320px touch.")


        # Hold the actual build stage after it acquires the lease, then let it complete normally.
        assert controller.step()
        started, finish = Event(), Event()
        advance = controller.advance

        def wait_before_build(run, *args):
            assert run["id"] == waiting["id"] and run["state"] == "build", run
            started.set()
            assert finish.wait(30), "The browser did not finish checking the held claim"
            return advance(run, *args)

        with patch.object(controller, "advance", wait_before_build), ThreadPoolExecutor(max_workers=1) as executor:
            build = executor.submit(controller.step)
            try:
                assert started.wait(4), "The released build did not start"
                expect(waiting_row.get_by_text("Editing", exact=True)).to_be_visible(timeout=12_000)
                assert controller.state()["repository_writers"] == [
                    {"kind": "builder", "run_id": waiting["id"], "paths": wanted}]
                screenshot(page, output / "claims-promoted-desktop.png")
            finally:
                finish.set()
            assert build.result(timeout=10)
        for _ in range(10):
            if not controller.step():
                break
        run = receipt(request, origin, source)["tasks"][0]["run"]
        assert run["state"] == "draft" and run["pr"]["commit"] == run["candidate_sha"], run
        assert any(event["kind"] == "verification" and event["data"]["passed"] is True
                   and event["data"]["candidate_sha"] == run["candidate_sha"]
                   for event in controller.run_record(run["id"])["events"])
        assert not controller.state()["repository_writers"]
        expect(waiting_row).to_have_count(0, timeout=12_000)

        # A manually claimed builder from a collaboration task has a workspace-wide claim.
        task_board = archive_url + "/board"
        manual_task = post(task_board, {"action": "create", "title": "Inspect export correctness",
                                       "description": "Reproduce the export behavior."})["task"]
        task = {"task_id": manual_task["id"]}
        investigator = post(task_board, {"action": "claim", "role": "investigator", **task})["task"]["claim"]
        post(task_board, {"action": "handoff", "fence": investigator["fence"], "outcome": "ready",
                          "summary": "Reproduced the archived export failure.", **task,
                          "evidence": [{"kind": "reproduction", "reference": "Archived export is missing a total"}]})
        manual = post(task_board, {"action": "claim", "role": "builder", **task})["task"]["claim"]
        _, _, blocked = start_chat_plan("Reporting", "Normalize reporting tags", "tags", ["orders.py"])
        blocked_run = blocked["tasks"][0]["run"]
        assert not controller.step()
        workspace = claims(page).get_by_role("region", name="Workspace", exact=True)
        expect(workspace.get_by_text("Board builder", exact=True)).to_be_visible(timeout=12_000)
        expect(workspace.get_by_text("Whole repository", exact=True)).to_be_visible()
        blocked_row = row(page, blocked, blocked_run)
        expect(blocked_row.get_by_text("Board builder", exact=True)).to_be_visible()
        expect(blocked_row.get_by_role("link", name="Board builder")).to_have_count(0)
        stale = request.post(task_board, headers={"Origin": origin, "X-Omnigent-Factory-Chat": "1"},
                             data={"action": "release", "fence": investigator["fence"], **task})
        assert stale.status == 409, stale.text()
        assert not controller.step(), "A stale collaboration fence must not release the repository"
        post(task_board, {"action": "release", "fence": manual["fence"], **task})
        expect(workspace).to_have_count(0, timeout=12_000)
        expect(blocked_row).to_have_count(0)
        assert controller.step(), "Releasing the manual claim must admit the waiting build"
        print("Verified real path contention, cross-project filters, release, and promotion to a verified local draft.")
        print("Verified the workspace-wide collaboration claim and rejected a stale release fence.")
    finally:
        page.close()
        controller.telemetry.close()
