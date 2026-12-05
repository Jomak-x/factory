"""Exercise the native board, approval boundary, evidence thread, and pinned scan."""
import argparse
import contextlib
import json
import os
import re
import secrets
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from playwright.sync_api import expect, sync_playwright

from factory.engine import Controller
from factory.gitops import git
from smoke_monitor_run_filter import check_monitor_run_filter
from smoke_monitor_run_sources import check_monitor_run_sources
from smoke_mobile_errors import alert_geometry, detail_text
from smoke_board_health import check_board_health
from smoke_board_source_picker import check_source_picker
from smoke_standalone_controls import check_standalone_controls
from smoke_collaboration_list_status import check_collaboration_list_status
from smoke_run_poll import check_run_poll
from smoke_snapshot_error_layout import check_snapshot_error_layout
from smoke_chat_factory import chat, receipt, screenshot, settled_mobile_drawer
from smoke_real_omnigent import FACTORY_ROOT, free_port, readiness, service


def check_view_switch_layout(context, origin, root, output):
    # Keep a tall queue stable while the authenticated host runs its own worker.
    controller = Controller(root)
    for index in range(8):
        project = controller.create({
            "title": f"Layout fixture project {index + 1}",
            "goal": "Check Factory board navigation",
            "mode": "auto",
            "tasks": [{"key": key, "title": f"Check order {key}", "depends": []}
                      for key in ("totals", "names", "tags")],
        })
        controller.project_action(project["id"], "approve", project["revision"])
    # Stopped runs appear in Runs history and are excluded from Queue.
    controller.project_action(project["id"], "stop")
    snapshot = controller.state()

    def state_fixture(route):
        if route.request.post_data_json.get("operation") == "state":
            route.fulfill(json=snapshot)
        else:
            route.continue_()

    for width, height in ((1540, 1000), (390, 844)):
        phone = width == 390
        with contextlib.closing(context.browser.new_context(
            base_url=origin, storage_state=context.storage_state(),
            viewport={"width": width, "height": height}, is_mobile=phone, has_touch=phone,
        )) as viewport:
            page = viewport.new_page()
            page.route("**/v1/extensions/factory-board", state_fixture)
            page.goto("/extensions/jomak.factory-board/home?view=projects")
            board = page.get_by_test_id("factory-board-surface")
            heading = board.get_by_role("heading", name="Factory board", exact=True)
            nav = board.get_by_role("navigation", name="Factory views")
            queued = board.get_by_role("heading", name="Queued", exact=True).locator("..")
            projects = board.get_by_role("heading", name="Projects", exact=True).locator("..")
            history = board.get_by_role("heading", name="History", exact=True)
            views = (
                ("projects", projects.get_by_role("link", name="Layout fixture project 1", exact=True)),
                ("claims", board.get_by_text("No paths held or waiting", exact=True)),
                ("runs", history.locator("..").get_by_role("link").last),
                ("queue", queued.get_by_role("link").last),
                ("replay", board.get_by_text("No recorded replays.", exact=True)),
                ("health", board.get_by_text(re.compile(r"^\d+ verification receipts$"))),
                ("overview", board.get_by_text("No plans awaiting approval.", exact=True)),
                ("projects", projects.get_by_role("link", name="Layout fixture project 1", exact=True)),
            )
            baseline = None
            for view, content in views:
                tab = nav.get_by_role("button", name=view, exact=True)
                if baseline is not None:
                    tab.click()
                expect(tab).to_have_attribute("aria-current", "page")
                expect(page).to_have_url(re.compile(rf"[?&]view={view}(?:&|$)"))
                expect(content).to_be_visible()
                expect(heading).to_be_in_viewport(ratio=1)
                expect(nav).to_be_in_viewport(ratio=1)
                bounds = [locator.bounding_box() for locator in (heading, nav)]
                if baseline is None or view == "claims":
                    screenshot(page, output / f"board-views-{view}-{width}x{height}.png")
                if baseline is None:
                    baseline = bounds
                for original, current in zip(baseline, bounds):
                    assert original is not None and current is not None
                    assert all(abs(original[key] - current[key]) <= 1 for key in original), (
                        width, view, original, current,
                    )
                assert board.evaluate("""(element, viewportWidth) => {
                    const root = document.scrollingElement;
                    return root.scrollWidth <= viewportWidth + 1 &&
                        root.scrollWidth <= root.clientWidth + 1 &&
                        element.scrollWidth <= element.clientWidth + 1;
                }""", width), (width, view, "horizontal overflow")
                content.scroll_into_view_if_needed()
                expect(content).to_be_in_viewport(ratio=1)
                if view == "queue":
                    expect(history).to_have_count(0)
                    assert board.evaluate("element => element.scrollTop > 0"), (width, view)
                board.evaluate("element => { element.scrollTop = 0; }")
            print(f"Verified all Factory board views at {width}x{height}.")


def check_queue_dependencies(context, root, output):
    # Freeze real controller snapshots so the rendered queue and scheduler see the same run states.
    controller = Controller(root)
    sha = git(controller.repo, "rev-parse", "demo-base")
    cases = (
        ("Mixed stacked parents", True, "draft", "build", "Waiting for Parent B"),
        ("Two open drafts", True, "draft", "draft", "Waiting for one of Parent A or Parent B to merge"),
        ("One stack base", True, "draft", "merged", ""),
        ("Unstacked parents", False, "draft", "build", "Waiting for Parent A, Parent B"),
        ("Merged parents", False, "merged", "merged", ""),
    )
    for title, stack, first, second, wait in cases:
        tasks = [
            {"key": "totals", "title": "Parent A", "depends": []},
            {"key": "names", "title": "Parent B", "depends": []},
            {"key": "tags", "title": "Child", "depends": ["totals", "names"]},
        ]
        project_id = controller.create({"title": title, "goal": title, "mode": "auto",
                                        "stack": stack, "tasks": tasks})["id"]
        controller.project_action(project_id, "approve", 1)
        with controller.connect(True) as db:
            for key, state in (("totals", first), ("names", second)):
                db.execute("UPDATE runs SET state=?,candidate_sha=?,pr=? WHERE project_id=? AND task_key=?",
                           (state, sha, json.dumps({"head": key}), project_id, key))
            project = controller.row(db, "projects", project_id)
            base = controller.dependencies(db, project, tasks[-1])
            assert (base is None) == bool(wait), title
            if stack and not wait:
                assert base == ("totals", sha, [sha]), title

    page = context.new_page()
    try:
        snapshot = controller.state()
        page.route("**/v1/extensions/factory-board", lambda route: route.fulfill(json=snapshot))
        page.goto("/extensions/jomak.factory-board/home?view=queue")
        queue = page.get_by_test_id("factory-board-surface")
        for title, _, _, _, wait in cases:
            row = queue.get_by_role("link", name=re.compile(r"^Child.*" + re.escape(title)))
            expected = title + " · Queued" + (" · " + wait if wait else "")
            expect(row.locator("span").first).to_have_text(expected)
        screenshot(page, output / "queue-dependencies.png")
    finally:
        page.close()


def check_standalone_draft_receipts(context, origin, factory_root):
    """Read the same controller-owned standalone draft on each authenticated native route."""
    def board(operation, **params):
        response = context.request.post(f"{origin}/v1/extensions/factory-board",
            headers={"Origin": origin, "X-Omnigent-Factory-Board": "1"},
            data={"operation": operation, **params})
        assert response.ok, (operation, response.status)
        return response.json()

    title = "Standalone receipt regression"
    project = board("createProject", body={"title": title, "goal": "Fix empty orders", "mode": "pr"})
    board("projectAction", id=project["id"], body={"action": "approve", "revision": project["revision"]})
    pages = []
    rows = []
    try:
        for destination in ("jomak.factory", "jomak.factory-board"):
            page = context.new_page()
            pages.append(page)
            page.goto(f"/extensions/{destination}/home")
            row = page.get_by_role("link", name=re.compile(r"^Handle empty order totals.*" + title)).locator("..")
            rows.append(row)
            expect(row.get_by_text(re.compile(r"^Verified commit [0-9a-f]{40}$"))).to_be_visible(timeout=45_000)

        record = next(p for p in board("state")["projects"] if p["id"] == project["id"])
        run = record["tasks"][0]["run"]
        assert record["source_session"] is None and run["state"] == "draft"
        candidate = run["candidate_sha"]
        detail = board("getRun", id=run["id"])
        proof = next(event["data"] for event in reversed(detail["events"]) if event["kind"] == "verification")
        assert candidate == run["pr"]["commit"] == proof["candidate_sha"] and proof["passed"] is True
        for row in rows:
            expect(row.get_by_text("Verified commit " + candidate, exact=True)).to_be_visible()

        controller = Controller(factory_root)
        with controller.connect(True) as db:
            db.execute("UPDATE runs SET pr=json_set(pr,'$.ci','failed') WHERE id=?", (run["id"],))
        for row in rows:
            expect(row.get_by_text("GitHub CI · failed", exact=True)).to_be_visible(timeout=15_000)
            expect(row.get_by_text("Verified commit " + candidate, exact=True)).to_be_visible()

        # Required CI adds a publication gate to the same locally verified candidate.
        with controller.connect(True) as db:
            db.execute("UPDATE runs SET pr=json_set(pr,'$.ci_required',json('true')) WHERE id=?", (run["id"],))
        for row in rows:
            expect(row.get_by_text("GitHub CI · failed", exact=True)).to_be_visible()
            expect(row.get_by_text("Verified commit " + candidate, exact=True)).to_have_count(0, timeout=15_000)
        with controller.connect(True) as db:
            db.execute("""UPDATE runs SET pr=json_set(pr,'$.ci','passed','$.ci_checks',
                json('[{"name":"Orders head","app_id":123,"run_id":456,"state":"passed"}]')) WHERE id=?""",
                (run["id"],))
        for row in rows:
            expect(row.get_by_text("Verified commit " + candidate, exact=True)).to_be_visible(timeout=15_000)
            expect(row.get_by_text("GitHub CI · passed", exact=True)).to_be_visible()

        check_run_poll(context, record, detail)

        # A fresh PR head can reach the list/detail before the controller marks the run stale.
        with controller.connect(True) as db:
            db.execute("UPDATE runs SET pr=json_set(pr,'$.commit',?) WHERE id=?", ("f" * 40, run["id"]))
        for row in rows:
            expect(row.get_by_text(re.compile("^Verified commit"))).to_have_count(0, timeout=15_000)
            expect(row).to_be_visible()
        controller.live = SimpleNamespace(status=lambda pr: pr)
        controller.merge_or_sync(run["id"], "sync")
        assert board("getRun", id=run["id"])["run"]["pr"]["ci"] == "stale"
        for page, row in zip(pages, rows):
            page.reload()
            expect(row).to_be_visible()
            expect(row.get_by_text(re.compile("^Verified commit"))).to_have_count(0)
    finally:
        for page in pages:
            page.close()


def check_surface_targets(context, origin, source, factory_root):
    project = receipt(context.request, origin, source)
    run = project["tasks"][0]["run"]
    other = next(p for p in Controller(factory_root).state()["projects"]
                 if p["id"] != project["id"] and any(t.get("run") for t in p["tasks"]))
    other_run = next(t["run"] for t in other["tasks"] if t.get("run"))
    for extension in ("jomak.factory", "jomak.factory-board"):
        path = "/extensions/" + extension + "/home"
        page = context.new_page()
        try:
            for query, message in (
                (f"view=projects&project={'0' * 12}", "Selected project unavailable"),
                (f"project={project['id']}&run={other_run['id']}", "Selected run unavailable"),
                ("run=bogus", "Selected run unavailable"),
                (f"view=overview&project={project['id']}&chat=other-chat", "Selected chat unavailable"),
                (f"project=&run={run['id']}", "Selected project unavailable"),
            ):
                page.goto(path + "?" + query)
                surface = page.locator('[data-testid^="factory-"][data-testid$="-surface"]')
                expect(surface.get_by_text(message, exact=True)).to_be_visible()
                expect(surface.get_by_text(re.compile("^Verified commit"))).to_have_count(0)
                expect(surface.get_by_role("link", name="Source chat", exact=True)).to_have_count(0)
                expect(surface.get_by_role("button")).to_have_count(0)
                expect(surface.get_by_role("link", name="Back to overview")).to_have_attribute("href", path)
            surface.get_by_role("link", name="Back to overview").click()
            expect(surface.get_by_role("heading", name="Draft receipts", exact=True)).to_be_visible()
            page.goto(f"{path}?project={project['id']}&run={run['id']}")
            # The demo task and its project share a title. Scope the heading to the selected run.
            heading = surface.get_by_text("Draft ready", exact=True).locator("..").get_by_role(
                "heading", name=run["title"], exact=True)
            expect(heading).to_be_visible()
            link = f"/c/{source}?project={project['id']}&run={run['id']}"
            expect(surface.locator(f'a[href="{link}"]').first).to_be_visible()
        finally:
            page.close()


def check_lagging_chat_receipt(context, origin, source, factory_root):
    project = receipt(context.request, origin, source)
    run = project["tasks"][0]["run"]
    controller = Controller(factory_root)
    with controller.connect(True) as db:
        db.execute("UPDATE runs SET pr=json_set(pr,'$.ci','passed') WHERE id=?", (run["id"],))
    url = f"/v1/extensions/factory-chat/{source}"
    response = context.request.post(url, data={"action": "state"},
        headers={"Origin": origin, "X-Omnigent-Factory-Chat": "1"})
    assert response.ok, response.status
    # Freeze a real, previously green response while the board continues to poll the controller.
    earlier = response.json()
    with controller.connect(True) as db:
        db.execute("UPDATE runs SET pr=json_set(pr,'$.ci','failed') WHERE id=?", (run["id"],))
    link = f'/extensions/jomak.factory-board/home?view=projects&project={project["id"]}&run={run["id"]}'
    pages, rows = [], []
    try:
        for destination in ("jomak.factory", "jomak.factory-board"):
            page = context.new_page()
            pages.append(page)
            page.route("**" + url, lambda route: route.fulfill(json=earlier))
            page.goto(f"/extensions/{destination}/home")
            row = page.locator(f'a[href="{link}"]').locator("..")
            rows.append(row)
            expect(row.get_by_text("Verified commit " + run["candidate_sha"], exact=True)).to_be_visible()
            expect(row.get_by_text("GitHub CI · failed", exact=True)).to_be_visible()
        alternate = next(event["data"]["candidate_sha"] for event in controller.detail(run["id"])["events"]
                         if event["kind"] == "verification" and event["data"]["candidate_sha"] != run["candidate_sha"])
        with controller.connect(True) as db:
            db.execute("UPDATE runs SET candidate_sha=?,pr=json_set(pr,'$.commit',?) WHERE id=?",
                       (alternate, alternate, run["id"]))
        for row in rows:
            expect(row.get_by_text(re.compile("^Verified commit"))).to_have_count(0, timeout=15_000)
            expect(row.get_by_text(re.compile("^GitHub CI"))).to_have_count(0)
            expect(row).to_be_visible()
    finally:
        for page in pages:
            page.close()


def check_task_detail_retry(context, origin, width):
    request = context.request
    source = chat(request, origin, "Task detail refresh fixture")
    path = f"/v1/extensions/factory-chat/{source}/board"
    headers = {"Origin": origin, "X-Omnigent-Factory-Chat": "1"}

    def board_action(action, **fields):
        response = request.post(path, headers=headers, data={"action": action, **fields})
        assert response.ok, (response.status, response.text())
        return response.json()

    first, second = [
        board_action("create", title=title, description="Read the current task receipt.")["task"]
        for title in ("Task with a failing detail read", "Independent task details")
    ]
    original_note = "Previously verified evidence"
    board_action("reply", task_id=first["id"], message=original_note)
    page = context.new_page()
    page.set_viewport_size({"width": width, "height": 844})
    modes = {first["id"]: 503}
    held = []
    held_replies = []
    writes = []
    hold_reply = False
    denied_status = 404 if width == 390 else 403
    denied_message = detail_text("Unavailable", 512) if width == 390 else "Fixture task read 403"

    def intercept(route):
        data = route.request.post_data_json
        if data["action"] == "state" and data.get("task_id") in modes:
            mode = modes[data["task_id"]]
            if mode == "hold":
                held.append(route)
            else:
                message = denied_message if mode == denied_status else f"Fixture task read {mode}"
                route.fulfill(status=mode, json={"detail": message})
        else:
            if data["action"] != "state":
                writes.append(data)
            if data["action"] == "reply" and hold_reply:
                held_replies.append(route)
                return
            route.continue_()

    try:
        page.route("**" + path, intercept)
        page.goto(f"/extensions/jomak.factory-board/home?chat={source}")
        surface = page.get_by_test_id("factory-board-surface")
        rows = [surface.get_by_role("button", name=re.compile(re.escape(task["title"]))) for task in (first, second)]
        dialog = page.get_by_role("dialog", name="Task detail")
        alert = dialog.get_by_role("alert")
        retry = dialog.get_by_role("button", name="Retry", exact=True)
        task_details = dialog.get_by_role("region", name="Selected task details")
        reply = dialog.get_by_role("textbox", name="Reply to task")

        def unavailable(retain_editor=False):
            expect(dialog.get_by_text(original_note, exact=True)).to_have_count(0)
            expect(dialog.get_by_text(first["description"], exact=True)).to_have_count(0)
            expect(dialog.get_by_role("button", name="Plan in this chat", exact=True)).to_have_count(0)
            expect(dialog.get_by_role("button", name="Claim task", exact=True)).to_have_count(0)
            if retain_editor:
                expect(reply).to_have_attribute("data-continuity-fixture", "same editor")
                expect(dialog.get_by_role("button", name="Reply", exact=True)).to_be_disabled()
            else:
                expect(reply).to_have_count(0)

        def keyboard_retry():
            for _ in range(6):
                if retry.evaluate("(node) => node === document.activeElement"):
                    break
                page.keyboard.press("Tab")
            expect(retry).to_be_focused()
            page.keyboard.press("Enter")

        rows[0].press("Enter")
        expect(alert).to_contain_text("Fixture task read 503", timeout=12_000)
        unavailable()
        expect(retry).to_be_enabled()
        del modes[first["id"]]
        keyboard_retry()
        expect(dialog.get_by_role("heading", name=first["title"], exact=True)).to_be_visible()
        expect(task_details).to_be_focused()

        expect(dialog.get_by_role("button", name="Plan in this chat", exact=True)).to_be_enabled()
        expect(dialog.get_by_role("button", name="Claim task", exact=True)).to_be_enabled()
        reply.fill("first")
        reply.evaluate("(node) => node.dataset.continuityFixture = 'same editor'")
        modes[first["id"]] = 503
        expect(alert).to_contain_text("Fixture task read 503", timeout=12_000)
        unavailable(retain_editor=True)
        expect(reply).to_be_focused()
        expect(reply).to_have_value("first")
        assert reply.evaluate("(node) => [node.selectionStart, node.selectionEnd]") == [5, 5]
        reply.evaluate("(node) => node.form.requestSubmit()")
        del modes[first["id"]]
        retry.press("Enter")
        expect(dialog.get_by_text(original_note, exact=True)).to_be_visible()
        expect(reply).to_have_attribute("data-continuity-fixture", "same editor")
        expect(reply).to_be_focused()
        page.keyboard.type(" second")
        expect(reply).to_have_value("first second")
        assert not writes

        hold_reply = True
        dialog.get_by_role("button", name="Reply", exact=True).click()
        expect(dialog.get_by_role("button", name="Loading Reply", exact=True)).to_be_disabled()
        assert len(held_replies) == 1
        held_replies.pop().fulfill(status=409, json={"detail": "This task's reply could not be saved"})
        expect(alert).to_have_text("This task's reply could not be saved")
        expect(page.get_by_text("This task's reply could not be saved", exact=True)).to_have_count(1)
        expect(reply).to_have_value("first second")
        modes[first["id"]] = 503
        expect(alert).to_contain_text("Fixture task read 503", timeout=12_000)
        unavailable(retain_editor=True)
        del modes[first["id"]]
        retry.click()
        expect(reply).to_be_focused()
        dialog.get_by_role("button", name="Reply", exact=True).click()
        expect(dialog.get_by_role("button", name="Loading Reply", exact=True)).to_be_disabled()
        assert len(held_replies) == 1
        assert writes[-2]["request_id"] == writes[-1]["request_id"]
        page.keyboard.press("Escape")
        expect(rows[0]).to_be_focused()
        modes[second["id"]] = "hold"
        rows[1].press("Enter")
        expect(dialog.get_by_role("status")).to_have_text("Loading task details…")
        assert len(held) == 1
        pending = held.pop()
        empty = pending.fetch()
        assert empty.ok
        pending.fulfill(response=empty, json={**empty.json(), "thread": None})
        del modes[second["id"]]
        hold_reply = False
        held_replies.pop().fulfill(status=409, json={"detail": "Late error from the other task"})
        expect(dialog.get_by_role("status")).to_have_text("Task details are unavailable.")
        expect(alert).to_have_count(0)
        page.keyboard.press("Escape")
        expect(rows[1]).to_be_focused()

        rows[0].press("Enter")
        expect(reply).to_have_value("first second")
        modes[first["id"]] = denied_status
        expect(alert).to_have_text(denied_message, timeout=12_000)
        if width == 390:
            bounds = alert_geometry(alert, denied_message)
            assert bounds["wraps"] and bounds["fits"], bounds
        unavailable()
        with page.expect_response(lambda response: response.url.endswith(path) and response.status == 503,
                                  timeout=12_000):
            modes[first["id"]] = 503
        expect(alert).to_have_text(denied_message)
        unavailable()
        del modes[first["id"]]
        expect(reply).to_have_value("", timeout=12_000)
        page.keyboard.press("Escape")
        expect(rows[0]).to_be_focused()
    finally:
        for route in held + held_replies:
            route.abort()
        page.close()


def check_task_detail_wrapping(context, origin, width):
    source = chat(context.request, origin, "Board task wrapping fixture")
    board_path = f"/v1/extensions/factory-chat/{source}/board"
    headers = {"Origin": origin, "X-Omnigent-Factory-Chat": "1"}

    def act(action, **fields):
        response = context.request.post(board_path, headers=headers, data={"action": action, **fields})
        assert response.ok, (response.status, response.text())
        return response.json()["task"]

    parent_title = "Collab" + "W" * 94
    child_title = "Audit the dependency before publishing the shipment reconciliation run"
    evidence = "artifacts/shipment-reconciliation/" + "f" * 185 + "/integration-replay.json"
    parent = act("create", title=parent_title, description="Record the reproduction.")
    act("create", title=child_title, description="Follow the investigation.", depends=[parent["id"]])
    claim = act("claim", task_id=parent["id"], role="investigator")["claim"]
    act("handoff", task_id=parent["id"], fence=claim["fence"], outcome="ready",
        summary="Recorded a reproducible run.", evidence=[{"kind": "reproduction", "reference": evidence}])

    def check_bounds(locator, *, wraps=False):
        metrics = locator.evaluate("""(element) => {
            const scroller = element.closest(".overflow-y-auto");
            const boundary = scroller.getBoundingClientRect();
            const box = element.getBoundingClientRect();
            const text = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
            const lines = [];
            for (let node = text.nextNode(); node; node = text.nextNode()) {
                const range = document.createRange();
                range.selectNodeContents(node);
                lines.push(...Array.from(range.getClientRects()).filter(rect => rect.width > 0));
            }
            return {
                viewport: document.documentElement.clientWidth,
                scroller: [boundary.left, boundary.right, scroller.clientWidth, scroller.scrollWidth],
                box: [box.left, box.right, box.top, box.bottom],
                text: [Math.min(...lines.map(rect => rect.left)), Math.max(...lines.map(rect => rect.right)),
                       Math.min(...lines.map(rect => rect.top)), Math.max(...lines.map(rect => rect.bottom))],
                lineCount: new Set(lines.map(rect => Math.round(rect.top))).size,
            };
        }""")
        left, right, client, scroll = metrics["scroller"]
        box_left, box_right, box_top, box_bottom = metrics["box"]
        text_left, text_right, text_top, text_bottom = metrics["text"]
        assert scroll <= client + 1 and left >= -1 and right <= metrics["viewport"] + 1, (width, metrics)
        assert left - 1 <= box_left <= text_left + 1 and text_right <= box_right + 1 <= right + 2, (width, metrics)
        assert text_top >= box_top - 1 and text_bottom <= box_bottom + 1, (width, metrics)
        if wraps:
            assert metrics["lineCount"] > 1, (width, metrics)

    page = context.new_page()
    page.set_viewport_size({"width": width, "height": 844})
    try:
        page.goto(f"/extensions/jomak.factory-board/home?chat={source}")
        surface = page.get_by_test_id("factory-board-surface")
        child = surface.get_by_role("button", name=re.compile(re.escape(child_title)))
        child.press("Enter")
        dialog = page.get_by_role("dialog", name="Task detail")
        dependency = dialog.get_by_role("button", name=f"Waiting for {parent_title}", exact=True)
        expect(dependency).to_be_enabled()
        check_bounds(dependency, wraps=True)
        check_bounds(dialog.get_by_role("heading", name=child_title, exact=True))

        for _ in range(6):
            if dependency.evaluate("(node) => node === document.activeElement"):
                break
            page.keyboard.press("Tab")
        expect(dependency).to_be_focused()
        page.keyboard.press("Enter")
        heading = dialog.get_by_role("heading", name=parent_title, exact=True)
        expect(heading).to_be_visible()
        check_bounds(heading, wraps=True)
        check_bounds(dialog.get_by_text(evidence), wraps=True)
        page.keyboard.press("Escape")
        expect(child).to_be_focused()
    finally:
        page.close()


def check_moving_task_focus(page, request, origin, source, title, output, viewport):
    row = page.locator("li button").filter(has_text=title)
    dialog = page.get_by_role("dialog", name="Task detail")
    board = page.get_by_role("region", name="Collaboration board")
    url = f"/v1/extensions/factory-chat/{source}/board"
    headers = {"Origin": origin, "X-Omnigent-Factory-Chat": "1"}

    expect(row).to_contain_text("Ready")
    row.press("Enter")
    dialog.get_by_role("button", name="Claim task", exact=True).press("Enter")
    expect(row).to_contain_text("Claimed")
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    expect(row).to_be_focused()
    screenshot(page, output / f"claimed-row-focus-{viewport}.png")

    row.press("Enter")
    expect(dialog.get_by_text(re.compile("holds this task until"))).to_be_visible()
    state = request.post(url, headers=headers, data={"action": "state"})
    assert state.ok
    task = next(t for t in state.json()["tasks"] if t["title"] == title)
    released = request.post(url, headers=headers, data={
        "action": "release", "task_id": task["id"], "fence": task["claim"]["fence"],
    })
    assert released.ok
    expect(row).to_contain_text("Ready", timeout=12_000)
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    expect(row).to_be_focused()

    # The same row can move again on a poll after focus was restored.
    reclaimed = request.post(url, headers=headers, data={
        "action": "claim", "task_id": task["id"], "role": task["role"],
    })
    assert reclaimed.ok
    expect(row).to_contain_text("Claimed", timeout=12_000)
    expect(row).to_be_focused()

    # A later snapshot can also omit the task altogether.
    row.press("Enter")
    expect(dialog.get_by_role("heading", name=title, exact=True)).to_be_visible()

    def without_row(route):
        if route.request.post_data_json != {"action": "state"}:
            route.continue_()
            return
        response = route.fetch()
        data = response.json()
        data["tasks"] = [t for t in data["tasks"] if t["id"] != task["id"]]
        route.fulfill(response=response, json=data)

    page.route("**" + url, without_row)
    try:
        expect(row).to_have_count(0, timeout=12_000)
        page.keyboard.press("Escape")
        expect(dialog).to_have_count(0)
        expect(board).to_be_focused()
    finally:
        page.unroute("**" + url, without_row)


def check_pending_replies(context, origin):
    source = chat(context.request, origin, "Pending board replies")
    api = f"/v1/extensions/factory-chat/{source}/board"
    titles = ["First reply task", "Second reply task"]
    for title in titles:
        created = context.request.post(api, headers={"Origin": origin, "X-Omnigent-Factory-Chat": "1"},
            data={"action": "create", "title": title, "description": "Check reply delivery.", "depends": []})
        assert created.ok, created.status

    page = context.new_page()
    held = []
    requests = []
    hold = False

    def intercept(route):
        body = route.request.post_data_json
        if body["action"] == "reply":
            requests.append(body["request_id"])
            if hold:
                held.append(route)
                return
        route.continue_()

    try:
        page.route("**" + api, intercept)
        page.goto("/extensions/jomak.factory-board/home?chat=" + source)
        surface = page.get_by_test_id("factory-board-surface")
        surface.get_by_role("button", name=re.compile(titles[0])).click()
        thread = page.get_by_label("Task thread")
        editor = thread.get_by_role("textbox", name="Reply to task")
        send = thread.locator('button[type="submit"]')

        def held_send(text):
            nonlocal hold
            editor.fill(text)
            hold = True
            with page.expect_request(lambda req: req.url.endswith(api) and req.post_data_json["action"] == "reply"):
                send.click()
            expect(send).to_be_disabled()

        def release(fail=False):
            nonlocal hold
            hold = False
            route = held.pop()
            response = route.fetch()
            assert response.ok, response.status
            if fail:
                # The controller accepted the note, but the client could not confirm delivery.
                route.fulfill(status=503, json={"detail": "Reply confirmation unavailable"})
            else:
                route.fulfill(response=response)

        held_send("First reply")
        editor.fill("Second reply")
        release()
        expect(thread.get_by_text("First reply", exact=True)).to_be_visible()
        expect(editor).to_have_value("Second reply")
        send.click()
        expect(thread.get_by_text("Second reply", exact=True)).to_be_visible()
        expect(editor).to_have_value("")

        held_send("Deliberately repeated reply")
        editor.fill("Editing")
        editor.fill("Deliberately repeated reply")
        release()
        expect(send).to_be_enabled()
        expect(editor).to_have_value("Deliberately repeated reply")
        send.click()
        expect(thread.get_by_text("Deliberately repeated reply", exact=True)).to_have_count(2)
        expect(editor).to_have_value("")
        assert requests[-2] != requests[-1]

        held_send("Retry once")
        release(fail=True)
        expect(page.get_by_role("dialog", name="Task detail").get_by_role("alert")).to_have_text(
            "Reply confirmation unavailable"
        )
        expect(editor).to_have_value("Retry once")
        send.click()
        expect(editor).to_have_value("")
        expect(thread.get_by_text("Retry once", exact=True)).to_have_count(1)
        assert requests[-2] == requests[-1]

        held_send("Still belongs to the first task")
        page.keyboard.press("Escape")
        surface.get_by_role("button", name=re.compile(titles[1])).click()
        expect(thread.get_by_role("heading", name=titles[1], exact=True)).to_be_visible()
        editor.fill("Unsent on the second task")
        release()
        expect(send).to_be_enabled()
        expect(editor).to_have_value("Unsent on the second task")
        send.click()
        expect(thread.get_by_text("Unsent on the second task", exact=True)).to_be_visible()
        expect(editor).to_have_value("")
    finally:
        page.close()


def check_board_write_navigation(context, origin, pinned):
    source = chat(context.request, origin, "Pending board forms")
    api = f"/v1/extensions/factory-chat/{source}/board"
    page = context.new_page()

    @contextlib.contextmanager
    def delay(action):
        held = []
        def intercept(route):
            if route.request.post_data_json["action"] == action and not held:
                held.append(route)
            else:
                route.continue_()
        page.route("**" + api, intercept)
        try:
            yield
            assert len(held) == 1, action
            response = held[0].fetch()
            assert response.ok, (action, response.status)
            held[0].fulfill(response=response)
        finally:
            page.unroute("**" + api, intercept)

    try:
        path = "/extensions/jomak.factory-board/home?chat=" + source
        page.goto(path)
        board = page.get_by_role("region", name="Collaboration board")
        new = board.get_by_role("button", name="New task", exact=True)
        investigate = board.get_by_role("button", name="Investigate", exact=True)
        title = board.get_by_label("Task title")
        description = board.get_by_label("What should be investigated?")
        create = board.locator('form button[type="submit"]')
        thread = page.get_by_label("Task thread")
        dialog = page.get_by_role("dialog", name="Task detail")
        new.click()
        title.fill("First saved task")
        description.fill("Original description")
        with delay("create"):
            create.click()
            title.fill("Revised task")
            description.fill("Revised description")
        expect(create).to_be_enabled()
        expect(title).to_have_value("Revised task")
        expect(description).to_have_value("Revised description")
        expect(dialog).to_have_count(0)
        create.click()
        expect(thread.get_by_role("heading", name="Revised task")).to_be_visible()
        page.keyboard.press("Escape")

        first = board.get_by_role("button", name=re.compile("^First saved task"))
        revised = board.get_by_role("button", name=re.compile("^Revised task"))
        first.click()
        with delay("stage_task"):
            thread.get_by_role("button", name="Plan in this chat").click()
            page.keyboard.press("Escape")
            revised.click()
            thread.get_by_label("Reply to task").fill("Continue on this task")
        expect(thread.locator('button[type="submit"]')).to_be_enabled()
        expect(thread.get_by_role("heading", name="Revised task")).to_be_visible()
        expect(thread.get_by_label("Reply to task")).to_have_value("Continue on this task")
        expect(page).to_have_url(origin + path)
        page.keyboard.press("Escape")

        investigate.click()
        board.get_by_label("Pinned commit").fill(pinned)
        scopes = board.get_by_label("Repository paths")
        scopes.fill(".")
        with delay("start_swarm"):
            create.click()
            scopes.fill("src")
        expect(create).to_be_enabled()
        expect(scopes).to_have_value("src")
        reports = board.get_by_label("Investigations").locator("summary")
        expect(reports.filter(has_text="Complete").first).to_be_visible(timeout=15_000)
        with delay("start_swarm"):
            create.click()
            new.click()
            title.fill("Keep this task form")
            description.fill("A new form entered before the investigation returned")
        expect(create).to_be_enabled()
        expect(title).to_have_value("Keep this task form")
        expect(description).to_have_value("A new form entered before the investigation returned")
        new.click()

        report = reports.filter(has_text=re.compile(r"Complete.+1 findings")).first
        report.click(timeout=15_000)
        with delay("approve_finding"):
            board.get_by_role("button", name="Approve as task").first.click()
            revised.click()
            thread.get_by_label("Reply to task").fill("Still on the selected task")
        expect(thread.locator('button[type="submit"]')).to_be_enabled()
        expect(thread.get_by_role("heading", name="Revised task")).to_be_visible()
        expect(thread.get_by_label("Reply to task")).to_have_value("Still on the selected task")
    finally:
        page.close()


def check_reply_on_snapshot_error(context, source, task_title, width):
    page = context.new_page()
    page.set_viewport_size({"width": width, "height": 844})
    thread_path = f"/v1/extensions/factory-chat/{source}/board"
    outer_status = None
    held = []
    sent = []
    hold_reply = False

    def board_snapshot(route):
        if route.request.post_data_json["operation"] == "state" and outer_status:
            route.fulfill(status=outer_status, json={"detail": f"Fixture snapshot {outer_status}"})
        else:
            route.continue_()

    def reply_request(route):
        data = route.request.post_data_json
        if data["action"] == "reply":
            sent.append(data)
            if hold_reply:
                held.append((route, route.fetch()))
                return
        route.continue_()

    try:
        page.route("**/v1/extensions/factory-board", board_snapshot)
        page.route("**" + thread_path, reply_request)
        page.goto(f"/extensions/jomak.factory-board/home?chat={source}")
        surface = page.get_by_test_id("factory-board-surface")
        row = surface.get_by_role("button", name=re.compile(re.escape(task_title) + r".*Complete"))
        detail = page.get_by_role("dialog", name="Task detail")
        note = detail.get_by_role("textbox", name="Reply to task")
        verified = surface.get_by_text(re.compile(r"^Verified commit [0-9a-f]{40}$"))
        retry = surface.get_by_role("button", name="Retry refresh")

        def outage(status, retained=True):
            nonlocal outer_status
            outer_status = status
            target = detail if retained else surface
            expect(target.get_by_role("alert")).to_contain_text(f"Fixture snapshot {status}", timeout=12_000)
            if retained:
                expect(detail).to_have_attribute("data-continuity-fixture", "dialog")
                expect(detail.get_by_role("heading", name=task_title, exact=True)).to_be_visible()
                expect(note).to_have_attribute("data-continuity-fixture", "editor")
            else:
                expect(detail).to_have_count(0)
            expect(verified).to_have_count(0)

        def recover(retained=True):
            nonlocal outer_status
            outer_status = None
            if retained:
                modal_retry = detail.get_by_role("button", name="Retry refresh")
                modal_retry.focus()
                page.keyboard.press("Enter")
                expect(modal_retry).to_have_count(0, timeout=12_000)
                expect(detail.get_by_role("region", name="Selected task details")).to_be_focused()
                expect(detail).to_have_attribute("data-continuity-fixture", "dialog")
                expect(note).to_have_attribute("data-continuity-fixture", "editor")
            else:
                retry.click()
                expect(verified).to_be_visible(timeout=12_000)
                row.click()

        def mark_dialog():
            detail.evaluate("(node) => node.dataset.continuityFixture = 'dialog'")
            note.evaluate("(node) => node.dataset.continuityFixture = 'editor'")

        expect(verified).to_be_visible(timeout=15_000)
        row.evaluate("(node) => node.dataset.continuityFixture = 'opener'")
        row.focus()
        page.keyboard.press("Enter")
        mark_dialog()
        note.fill("Keep this reply")
        note.evaluate("(node) => node.setSelectionRange(5, 9)")
        outage(503)
        expect(note).to_be_focused()
        assert note.evaluate("(node) => [node.selectionStart, node.selectionEnd]") == [5, 9]
        expect(detail.get_by_role("button", name="Reply", exact=True)).to_be_disabled()
        note.evaluate("(node) => node.form.requestSubmit()")
        assert not sent
        note.fill("Keep this edited reply")
        recover()
        expect(note).to_have_value("Keep this edited reply")
        page.keyboard.press("Escape")
        expect(detail).to_have_count(0)
        expect(row).to_have_attribute("data-continuity-fixture", "opener")
        expect(row).to_be_focused()
        expect(verified).to_be_visible()
        assert not sent
        if width < 768:
            page.keyboard.press("Enter")
            mark_dialog()
            outage(503)
            page.keyboard.press("Escape")
            expect(detail).to_have_count(0)
            expect(retry).to_be_focused()
            outer_status = None
            page.keyboard.press("Enter")
            expect(row).to_be_focused(timeout=12_000)
            expect(row).to_have_attribute("data-continuity-fixture", "opener")
            return

        # Acknowledge the submitted revision while the snapshot is unavailable.
        page.keyboard.press("Enter")
        mark_dialog()
        button = detail.get_by_role("button", name="Reply", exact=True)
        hold_reply = True
        button.click()
        expect(detail.get_by_role("button", name="Loading Reply", exact=True)).to_be_disabled()
        outage(503)
        assert len(held) == 1 and held[0][1].ok
        reply_route, saved = held.pop()
        hold_reply = False
        reply_route.fulfill(response=saved)
        recover()
        expect(note).to_have_value("")
        expect(detail.get_by_text("Keep this edited reply", exact=True)).to_have_count(1)

        # A lost acknowledgement leaves the draft retryable with its original key.
        note.fill("Retry with the same request key")
        hold_reply = True
        button.click()
        expect(detail.get_by_role("button", name="Loading Reply", exact=True)).to_be_disabled()
        outage(503)
        assert len(held) == 1 and held[0][1].ok
        reply_route, _ = held.pop()
        hold_reply = False
        reply_route.fulfill(status=502, json={"detail": "Fixture lost acknowledgement"})
        recover()
        expect(note).to_have_value("Retry with the same request key")
        button.click()
        expect(note).to_have_value("")
        assert sent[-1]["request_id"] == sent[-2]["request_id"]
        expect(detail.get_by_text("Retry with the same request key", exact=True)).to_have_count(1)

        note.fill("Discard after owner denial")
        outage(403, retained=False)
        outer_status = 503
        retry.click()
        outage(503, retained=False)
        recover(retained=False)
        expect(note).to_have_value("")
    finally:
        for route, _ in held:
            route.abort()
        page.close()


def check_form_drafts_on_snapshot_error(context, origin, task_title, pinned, case="both"):
    page = context.new_page()
    headers = {"Origin": origin, "X-Omnigent-Factory-Chat": "1"}
    source = chat(context.request, origin, "Board form refresh fixture")
    thread_path = f"/v1/extensions/factory-chat/{source}/board"
    seed = context.request.post(thread_path, headers=headers, data={
        "action": "create", "title": task_title, "description": "Existing dependency for this test.",
    })
    assert seed.ok, (seed.status, seed.text())
    outer_status = None
    scoped_status = None
    held_action = None
    held = []
    sent = []

    def board_snapshot(route):
        if outer_status and route.request.post_data_json["operation"] == "state":
            route.fulfill(status=outer_status, json={"detail": f"Fixture snapshot {outer_status}"})
        else:
            route.continue_()

    def collaboration_request(route):
        body = route.request.post_data_json
        if body["action"] == "state" and scoped_status:
            route.fulfill(status=scoped_status, json={"detail": "Fixture chat scope denied"})
            return
        if body["action"] in {"create", "start_swarm"}:
            sent.append(body)
            if body["action"] == held_action:
                held.append((route, route.fetch()))
                return
        route.continue_()

    try:
        page.route("**/v1/extensions/factory-board", board_snapshot)
        page.route("**" + thread_path, collaboration_request)
        page.goto(f"/extensions/jomak.factory-board/home?chat={source}")
        surface = page.get_by_test_id("factory-board-surface")
        board = surface.get_by_role("region", name="Collaboration board")
        new = board.get_by_role("button", name="New task", exact=True)
        investigate = board.get_by_role("button", name="Investigate", exact=True)
        title = board.get_by_role("textbox", name="Task title", exact=True)
        description = board.get_by_role("textbox", name="What should be investigated?", exact=True)
        commit = board.get_by_label("Pinned commit")
        scopes = board.get_by_label("Repository paths")
        dependency = board.get_by_role("checkbox", name=task_title, exact=True)
        verified = surface.get_by_text(re.compile(r"^Verified commit [0-9a-f]{40}$"))
        retry = surface.get_by_role("button", name="Retry refresh")

        def outage():
            nonlocal outer_status
            outer_status = 503
            expect(surface.get_by_role("alert")).to_contain_text("Fixture snapshot 503", timeout=12_000)
            expect(board).to_have_count(0)
            expect(verified).to_have_count(0)

        def recover():
            nonlocal outer_status
            outer_status = None
            retry.click()
            expect(verified).to_be_visible(timeout=12_000)

        def release(acknowledged):
            nonlocal held_action
            assert len(held) == 1 and held[0][1].ok
            route, response = held.pop()
            held_action = None
            if acknowledged:
                route.fulfill(response=response)
            else:
                route.fulfill(status=502, json={"detail": "Fixture lost acknowledgement"})

        expect(verified).to_be_visible(timeout=15_000)
        if case != "investigation":
            new.click()
            title.fill("Retain this task title")
            description.fill("Retain the description across a failed refresh.")
            board.get_by_text("Dependencies", exact=True).click()
            dependency.check()
            outage()
            recover()
            expect(title).to_have_value("Retain this task title")
            expect(description).to_have_value("Retain the description across a failed refresh.")
            expect(dependency).to_be_checked()

            held_action = "create"
            board.get_by_role("button", name="Create task", exact=True).click()
            expect(board.get_by_role("button", name="Loading Create task", exact=True)).to_be_disabled()
            outage()
            release(False)
            recover()
            expect(title).to_have_value("Retain this task title")
            board.get_by_role("button", name="Create task", exact=True).click()
            detail = page.get_by_role("dialog", name="Task detail")
            expect(detail.get_by_role("heading", name="Retain this task title")).to_be_visible()
            assert sent[-1] == sent[-2]
            tasks = context.request.post(thread_path, headers=headers, data={"action": "state"}).json()["tasks"]
            assert [task["title"] for task in tasks].count("Retain this task title") == 1
            page.keyboard.press("Escape")
            new.click()
            expect(title).to_have_value("")

        if case != "task":
            investigate.click()
            commit.fill(pinned)
            scopes.fill("src, .")
            outage()
            recover()
            expect(commit).to_have_value(pinned)
            expect(scopes).to_have_value("src, .")

            held_action = "start_swarm"
            board.get_by_role("button", name="Start investigation", exact=True).click()
            expect(board.get_by_role("button", name="Loading Start investigation", exact=True)).to_be_disabled()
            outage()
            release(True)
            recover()
            expect(scopes).to_have_value(".")
            reports = board.get_by_label("Investigations").locator("summary")
            expect(reports.filter(has_text="Complete")).to_have_count(1, timeout=15_000)

        if case == "both":
            scopes.fill("Do not restore A after denial")
            new.click()
            title.fill("Private draft for source A")
            description.fill("Private description")
            different = chat(context.request, origin, "Independent Board draft scope")
            response = context.request.post(f"/v1/extensions/factory-chat/{different}/board", headers=headers, data={
                "action": "create", "title": "Independent task", "description": "Give this scope its own list.",
            })
            assert response.ok, (response.status, response.text())
            picker = surface.get_by_role("combobox", name="Source chat")
            picker.click()
            page.get_by_role("option", name=different, exact=True).click(timeout=12_000)
            new.click()
            expect(title).to_have_value("")
            title.fill("Leave source B untouched")
            picker.click()
            page.get_by_role("option", name=re.compile(re.escape(source))).click()
            new.click()
            expect(title).to_have_value("Private draft for source A")

            scoped_status = 403
            expect(surface.get_by_role("alert")).to_contain_text("Fixture chat scope denied", timeout=12_000)
            expect(title).to_have_count(0)
            with page.expect_response(lambda receipt: receipt.url.endswith(thread_path) and receipt.status == 503):
                scoped_status = 503
            expect(surface.get_by_role("alert")).to_contain_text("Fixture chat scope denied")
            scoped_status = None
            new.click(timeout=12_000)
            expect(title).to_have_value("")
            investigate.click()
            expect(scopes).to_have_value(".")
            picker.click()
            page.get_by_role("option", name=different, exact=True).click()
            new.click()
            expect(title).to_have_value("Leave source B untouched")
    finally:
        for route, _ in held:
            route.abort()
        page.close()


def check_source_selection_across_poll(context, origin, source, task_title, output):
    page = context.new_page()
    try:
        page.goto("/extensions/jomak.factory-board/home")
        surface = page.get_by_test_id("factory-board-surface")
        picker = surface.get_by_role("combobox", name="Source chat")
        expect(picker).to_contain_text(source)
        surface.get_by_role("button", name=re.compile(re.escape(task_title) + r".*Complete")).click()
        dialog = page.get_by_role("dialog", name="Task detail")
        reply = dialog.get_by_role("textbox", name="Reply to task")
        draft = "This reply belongs to the first source chat."
        reply.fill(draft)

        task_only = chat(context.request, origin, "A chat with a collaboration task and no project")
        task_headers = {"Origin": origin, "X-Omnigent-Factory-Chat": "1"}
        task_path = f"/v1/extensions/factory-chat/{task_only}"
        task_title_only = "Task available without a Factory project"
        created = context.request.post(task_path + "/board", headers=task_headers, data={
            "action": "create", "title": task_title_only, "description": "Record independent evidence.",
        })
        assert created.ok, (created.status, created.text())
        assert context.request.post(task_path, headers=task_headers, data={"action": "state"}).json()["projects"] == []

        newer_title = "Newer project in a separate owned chat"
        newer = chat(context.request, origin, "Second source chat")
        staged = context.request.post(f"/v1/extensions/factory-chat/{newer}",
            headers={"Origin": origin, "X-Omnigent-Factory-Chat": "1"},
            data={"action": "stage", "plan": {"title": newer_title, "goal": newer_title, "mode": "plan"}})
        assert staged.ok, (staged.status, staged.text())
        # The new project link proves the live board polled the reordered controller snapshot.
        expect(surface.locator("a").filter(has_text=newer_title)).to_have_count(1, timeout=12_000)
        expect(dialog.get_by_role("heading", name=task_title, exact=True)).to_be_visible()
        expect(reply).to_have_value(draft)
        screenshot(page, output / "reply-after-new-source.png")

        page.keyboard.press("Escape")
        expect(picker).to_contain_text(source)
        picker.click()
        page.get_by_role("option", name=re.compile(re.escape(newer_title))).click()
        expect(page).to_have_url(re.compile(rf"[?&]chat={newer}$"))
        expect(picker).to_contain_text(newer)
        expect(surface.get_by_text("Create the first task for this chat.")).to_be_visible()
        page.reload()
        expect(picker).to_contain_text(newer)

        picker.click()
        page.get_by_role("option", name=task_only, exact=True).click()
        expect(page).to_have_url(re.compile(rf"[?&]chat={task_only}$"))
        task_row = surface.get_by_role("button", name=re.compile(re.escape(task_title_only) + r".*Ready"))
        expect(task_row).to_be_visible()
        page.reload()
        expect(task_row).to_be_visible()

        deleted = context.request.delete(f"/v1/sessions/{task_only}", headers={"Origin": origin})
        assert deleted.ok, (deleted.status, deleted.text())
        expect(surface.get_by_role("alert")).to_contain_text("Factory is unavailable for this chat", timeout=12_000)
        expect(task_row).to_have_count(0)
        page.goto("/extensions/jomak.factory-board/home")
        expect(picker).to_contain_text(newer)
        picker.click()
        expect(page.get_by_role("option", name=task_only, exact=True)).to_have_count(0)
    finally:
        page.close()


def smoke(checkout, output, *, poll_draft_only=False, form_draft_only=None, task_detail_only=False, monitor_sources_only=False,
          monitor_filter_only=False, view_switch_only=False):
    output.mkdir(parents=True, exist_ok=True)
    factory_port, host_port = free_port(), free_port()
    origin = f"http://127.0.0.1:{host_port}"
    factory_origin = f"http://127.0.0.1:{factory_port}"
    owner = "chat-board-smoke"
    login_password, api_password = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    with tempfile.TemporaryDirectory(prefix="factory-board-smoke-") as tmp, contextlib.ExitStack() as stack:
        root = Path(tmp)
        data = root / "host"
        data.mkdir()
        factory_env = {**os.environ, "FACTORY_PASSWORD": api_password, "FACTORY_DATA": str(root / "factory")}
        factory_env.pop("FACTORY_CONFIG", None)
        host_env = {
            **os.environ,
            "PYTHONPATH": str(FACTORY_ROOT / "integrations/omnigent/native/src"),
            "OMNIGENT_AUTH_PROVIDER": "accounts",
            "OMNIGENT_ACCOUNTS_BASE_URL": origin,
            "OMNIGENT_ACCOUNTS_COOKIE_SECRET": secrets.token_hex(32),
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME": owner,
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD": login_password,
            "OMNIGENT_ADMIN_CREDENTIALS_PATH": str(root / "admin-creds"),
            "OMNIGENT_CONFIG_HOME": str(root / "config"),
            "OMNIGENT_DATA_DIR": str(data),
            "OMNIGENT_WEB_UI_DIST": str(checkout / "omnigent/server/static/web-ui"),
            "OMNIGENT_FACTORY_OWNER": owner,
            "OMNIGENT_FACTORY_PUBLIC_ORIGIN": origin,
            "OMNIGENT_FACTORY_API_ORIGIN": factory_origin,
            "OMNIGENT_FACTORY_API_USER": "factory",
            "OMNIGENT_FACTORY_API_PASSWORD": api_password,
        }
        host_env.pop("OMNIGENT_OIDC_ISSUER", None)
        factory = stack.enter_context(service(
            [sys.executable, "-m", "uvicorn", "factory.app:app", "--host", "127.0.0.1",
             "--port", str(factory_port)],
            cwd=FACTORY_ROOT, env=factory_env, log=output / "factory-board.log",
        ))
        readiness(factory_origin + "/healthz", factory)
        repo = root / "factory/repository"
        (repo / "src").mkdir()
        (repo / "src/quality.py").write_text("# TODO: normalize order export names\nEXPORT_NAMES = {}\n")
        git(repo, "add", "src")
        git(repo, "commit", "-m", "Add pinned board investigation fixture")
        git(repo, "branch", "-f", "demo-base", "HEAD")
        pinned = git(repo, "rev-parse", "HEAD")
        host = stack.enter_context(service(
            [str(checkout / ".venv/bin/python"), "-m", "omnigent.cli", "server", "--host", "127.0.0.1",
             "--port", str(host_port), "--database-uri", f"sqlite:///{data / 'chat.db'}",
             "--artifact-location", str(data / "artifacts"), "--no-open"],
            cwd=checkout, env=host_env, log=output / "omnigent-board.log",
        ))
        readiness(origin + "/health", host)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=os.environ.get("FACTORY_CHROMIUM"), args=["--no-sandbox"],
            )
            context = browser.new_context(base_url=origin, viewport={"width": 1540, "height": 1000})
            request = context.request
            sign_in = request.post("/auth/login", data={"username": owner, "password": login_password})
            assert sign_in.ok, sign_in.status
            if view_switch_only or not (monitor_filter_only or monitor_sources_only or task_detail_only
                                        or poll_draft_only or form_draft_only):
                check_view_switch_layout(context, origin, root / "view-switch-cases", output)
            if view_switch_only:
                browser.close()
                return
            if monitor_filter_only:
                check_monitor_run_filter(context, origin, root / "factory", output)
                browser.close()
                return
            if monitor_sources_only:
                check_monitor_run_sources(context, origin, output)
                browser.close()
                return
            if not (task_detail_only or poll_draft_only or form_draft_only):
                check_board_health(context)
            if task_detail_only or not (poll_draft_only or form_draft_only):
                for width in (390, 1540):
                    check_task_detail_wrapping(context, origin, width)
                for width in (1540, 390):
                    check_task_detail_retry(context, origin, width)
            if task_detail_only:
                browser.close()
                print("Verified task detail wrapping, loading, draft protection and keyboard Retry at desktop and phone widths.")
                return
            if not (poll_draft_only or form_draft_only):
                check_pending_replies(context, origin)
                check_board_write_navigation(context, origin, pinned)
                check_queue_dependencies(context, root / "queue-cases", output)
                check_standalone_controls(context, root / "standalone-cases")
                check_source_picker(context, origin)
            source = chat(request, origin, "Order totals collaboration")
            page = context.new_page()
            page.goto(f"/c/{source}")
            page.get_by_role("button", name="Plan work").click(timeout=20_000)
            panel = page.get_by_test_id("factory-chat-side-panel")
            panel.get_by_role("button", name="Board", exact=True).click()
            board = panel.get_by_label("Collaboration board", exact=True)
            board.get_by_role("button", name="New task").click()
            title = "Fix empty order totals"
            board.get_by_label("Task title").fill(title)
            board.get_by_label("What should be investigated?").fill("Preserve non-empty totals.")
            board.get_by_role("button", name="Create task").click()
            thread = board.get_by_label("Task thread")
            expect(thread.get_by_role("heading", name=title)).to_be_visible()
            thread.get_by_label("Reply to task").fill("Keep the independent verifier separate.")
            thread.get_by_role("button", name="Reply").click()
            expect(thread.get_by_text("Keep the independent verifier separate.")).to_be_visible()
            thread.get_by_role("button", name="Plan in this chat").click()
            expect(panel.get_by_role("button", name="Send off")).to_be_visible()
            staged = receipt(request, origin, source)
            assert staged["approved_revision"] is None
            assert staged["chat_snapshot"]["base_sha"] == pinned
            assert staged["tasks"][0]["run"] is None
            panel.get_by_role("button", name="Send off").click()
            expect(page.get_by_test_id("factory-chat-phase")).to_have_text(
                re.compile(r"Draft ready · Verified [0-9a-f]{12}"), timeout=40_000,
            )
            panel.get_by_role("button", name="Board", exact=True).click()
            board.get_by_role("button", name=re.compile(r"Fix empty order totals.*Complete")).click(timeout=15_000)
            expect(thread.get_by_text("Reviewer accepted the verified draft commit")).to_be_visible()
            expect(thread.get_by_text("Changes requested", exact=True)).to_have_count(2)
            screenshot(page, output / "chat-board-evidence.png")
            proof = request.post(f"/v1/extensions/factory-chat/{source}/board",
                                 headers={"Origin": origin, "X-Omnigent-Factory-Chat": "1"},
                                 data={"action": "state"}).json()
            run = receipt(request, origin, source)["tasks"][0]["run"]
            assert proof["tasks"][0]["candidate"] == run["pr"]["commit"]
            assert run["pr"]["commit"] == run["candidate_sha"]
            if not poll_draft_only:
                check_form_drafts_on_snapshot_error(context, origin, title, pinned, form_draft_only or "both")
            if form_draft_only:
                browser.close()
                print("Verified Board form fields, request identity, acknowledgement, and scope across failed refreshes.")
                return
            check_reply_on_snapshot_error(context, source, title, 1540)
            check_reply_on_snapshot_error(context, source, title, 390)
            if poll_draft_only:
                browser.close()
                print("Verified draft retention, request identity and proof withdrawal after Board poll failures.")
                return
            check_source_selection_across_poll(context, origin, source, title, output)

            board.get_by_role("button", name="Investigate", exact=True).click()
            expect(board.get_by_label("Pinned commit")).to_have_value(pinned)
            board.get_by_label("Repository paths").fill("., src")
            board.get_by_role("button", name="Start investigation").click()
            report = board.get_by_label("Investigations").locator("summary").filter(
                has_text=re.compile(r"Complete.+1 findings"))
            report.click(timeout=15_000)
            expect(board.get_by_text("src/quality.py:1", exact=True)).to_be_visible()
            approval_page = context.new_page()
            approval_page.goto(f"/extensions/jomak.factory-board/home?chat={source}")
            approval_page.get_by_label("Investigations").locator("summary").filter(
                has_text=re.compile(r"Complete.+1 findings")).press("Enter")
            approve = approval_page.get_by_role("button", name="Approve as task", exact=True)
            approve.press("Enter")
            approved_dialog = approval_page.get_by_role("dialog", name="Task detail")
            expect(approved_dialog.get_by_role("heading", name="Review an explicit TODO comment")).to_be_visible()
            approval_page.keyboard.press("Escape")
            expect(approval_page.get_by_role("button", name="Open task", exact=True)).to_be_focused()
            approval_page.close()
            board.get_by_role("button", name="Open task", exact=True).click()
            expect(thread.get_by_role("heading", name="Review an explicit TODO comment")).to_be_visible()

            mobile = browser.new_context(base_url=origin, storage_state=context.storage_state(),
                                         viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            phone = mobile.new_page()
            phone.goto(f"/c/{source}")
            phone.get_by_role("button", name="Run details").click(timeout=20_000)
            drawer = phone.get_by_test_id("factory-chat-drawer")
            settled_mobile_drawer(phone, drawer)
            drawer.get_by_role("button", name="Board", exact=True).click()
            expect(drawer.get_by_role("button", name=re.compile(r"Fix empty order totals.*Complete"))).to_be_visible()
            screenshot(phone, output / "chat-board-mobile.png")
            for board_page in (page, phone):
                board_page.goto(f"/extensions/jomak.factory-board/home?chat={source}")
                row = board_page.get_by_role("button", name=re.compile(r"Fix empty order totals.*Complete"))
                finding = board_page.get_by_label("Investigations").locator("summary").filter(
                    has_text=re.compile(r"Complete.+1 findings"))
                finding.press("Enter")
                open_finding = board_page.get_by_role("button", name="Open task", exact=True)
                dialog = board_page.get_by_role("dialog", name="Task detail")
                for trigger, title in ((row, "Fix empty order totals"),
                                       (open_finding, "Review an explicit TODO comment")):
                    trigger.focus()
                    trigger.press("Enter")
                    expect(dialog.get_by_role("heading", name=title)).to_be_visible()
                    if board_page is phone:
                        close = dialog.get_by_role("button", name="Close", exact=True)
                        expect(close).to_be_focused()
                        board_page.keyboard.press("Shift+Tab")
                        assert dialog.evaluate("panel => panel.contains(document.activeElement)")
                        board_page.keyboard.press("Tab")
                        expect(close).to_be_focused()
                    board_page.keyboard.press("Escape")
                    expect(dialog).to_have_count(0)
                    expect(trigger).to_be_focused()
                viewport = "mobile" if board_page is phone else "desktop"
                screenshot(board_page, output / f"finding-focus-{viewport}.png")

                new_task = board_page.get_by_role("button", name="New task", exact=True)
                new_task.press("Enter")
                name = f"Check focus after creating a task on {viewport}"
                board_page.get_by_label("Task title").fill(name)
                board_page.get_by_label("What should be investigated?").fill("Follow the completed dependency.")
                board_page.locator("summary").filter(has_text="Dependencies").press("Enter")
                board_page.get_by_role("checkbox", name="Fix empty order totals").check()
                board_page.get_by_role("button", name="Create task", exact=True).press("Enter")
                expect(dialog.get_by_role("heading", name=name)).to_be_visible()
                dialog.get_by_role("button", name="Fix empty order totals", exact=True).press("Enter")
                expect(dialog.get_by_role("heading", name="Fix empty order totals")).to_be_visible()
                board_page.keyboard.press("Escape")
                expect(dialog).to_have_count(0)
                expect(new_task).to_be_focused()
                check_moving_task_focus(board_page, request, origin, source, name, output, viewport)
            check_standalone_draft_receipts(context, origin, root / "factory")
            check_surface_targets(context, origin, source, root / "factory")
            check_collaboration_list_status(context, origin, pinned)
            check_lagging_chat_receipt(context, origin, source, root / "factory")
            check_snapshot_error_layout(context, origin)
            check_monitor_run_filter(context, origin, root / "factory", output)
            check_monitor_run_sources(context, origin, output)
            browser.close()
    print("Verified actual Omnigent board, approval, exact candidate handoffs, pinned scan, and phone layout.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--output", type=Path, default=Path("/tmp/factory-chat-board"))
    parser.add_argument("--poll-draft-only", action="store_true")
    parser.add_argument("--form-draft-only", choices=("task", "investigation", "both"))
    parser.add_argument("--task-detail-only", action="store_true")
    parser.add_argument("--monitor-filter-only", action="store_true")
    parser.add_argument("--monitor-sources-only", action="store_true")
    parser.add_argument("--view-switch-only", action="store_true")
    args = parser.parse_args()
    smoke(args.checkout.resolve(), args.output.resolve(),
          poll_draft_only=args.poll_draft_only, form_draft_only=args.form_draft_only,
          task_detail_only=args.task_detail_only, monitor_sources_only=args.monitor_sources_only,
          monitor_filter_only=args.monitor_filter_only, view_switch_only=args.view_switch_only)
