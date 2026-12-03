"""Check independently arriving owner-authorized list and selected-run responses."""
from copy import deepcopy
import re

from playwright.sync_api import expect


def check_run_poll(context, project, detail):
    listed = deepcopy(project)
    run = listed["tasks"][0]["run"]
    current = deepcopy(detail)
    stale_note = "Previous detail observation"
    current["events"].append({"kind": "note", "message": stale_note, "data": {}})
    frozen = False
    waiting = []

    def serve(route):
        operation = route.request.post_data_json["operation"]
        if operation == "state":
            route.fulfill(json={"backend": "demo", "projects": [listed], "replays": []})
        elif operation == "getRun" and frozen:
            waiting.append(route)
        elif operation == "getRun":
            route.fulfill(json=current)
        else:
            route.continue_()

    pages, selected = [], []
    try:
        for extension in ("jomak.factory-board", "jomak.factory"):
            page = context.new_page()
            pages.append(page)
            page.route("**/v1/extensions/factory-board", serve)
            page.goto(f'/extensions/{extension}/home?project={project["id"]}&run={run["id"]}')
            panel = page.get_by_role("heading", name=run["title"], exact=True).last.locator("..")
            selected.append(panel)
            expect(panel.get_by_text("Draft ready", exact=True)).to_be_visible()
            expect(panel.get_by_text(stale_note, exact=True)).to_be_visible()
            expect(panel.get_by_text(re.compile("^Independent checks passed"))).to_be_visible()

        # Keep the old detail pending across an actual state poll on both destinations.
        frozen = True
        run["state"] = "merged"
        for panel in selected:
            expect(panel.get_by_text("Merged", exact=True)).to_be_visible(timeout=14_000)
            expect(panel.get_by_text(stale_note, exact=True)).to_have_count(0)
            expect(panel.get_by_text(re.compile("^Independent checks passed"))).to_have_count(0)
            expect(panel.get_by_role("button", name="Demo merge", exact=True)).to_have_count(0)
        assert waiting
        frozen = False
        for route in waiting:
            route.fulfill(json=current)
        waiting.clear()

        # The old same-state detail still has the wrong base, candidate and published head.
        run["state"] = "draft"
        run.update(base_sha="8" * 40, candidate_sha="9" * 40)
        run["pr"].update(commit=run["candidate_sha"], base_sha=run["base_sha"])
        for panel in selected:
            expect(panel.get_by_text("Draft ready", exact=True)).to_be_visible(timeout=14_000)
            expect(panel.get_by_text(stale_note, exact=True)).to_have_count(0)
            expect(panel.get_by_text(re.compile("^Independent checks passed"))).to_have_count(0)
        expect(selected[0].get_by_label("Run controls")).to_have_count(0)

        # A detail with the same run id must also belong to the selected project.
        current["run"] = {**deepcopy(run), "project_id": "f" * 12}
        current["events"] = [{"kind": "verification", "message": "Current independent check",
                              "data": {"passed": True, "base_sha": run["base_sha"],
                                       "candidate_sha": run["candidate_sha"]}}]
        with pages[0].expect_response(lambda r: r.url.endswith("/factory-board") and
                                      r.request.post_data_json.get("operation") == "getRun", timeout=14_000):
            pass
        expect(selected[0].get_by_text("Current independent check")).to_have_count(0)
        current["run"]["project_id"] = project["id"]
        for panel in selected:
            expect(panel.get_by_text("Current independent check")).to_be_visible(timeout=14_000)
            expect(panel.get_by_text(re.compile("^Independent checks passed"))).to_contain_text(run["candidate_sha"])
        expect(selected[0].get_by_role("button", name="Demo merge", exact=True)).to_be_visible()

        # A new successful run from the same GitHub App is still a distinct required check receipt.
        check = {"name": "Orders", "app_id": 123, "run_id": 456, "state": "passed"}
        run["pr"].update(ci_required=True, ci="passed", ci_checks=[check])
        current["run"] = deepcopy(run)
        overview = context.new_page()
        pages.append(overview)
        overview.route("**/v1/extensions/factory-board", serve)
        overview.goto("/extensions/jomak.factory-board/home")
        claim = overview.get_by_text("Verified commit " + run["candidate_sha"], exact=True)
        expect(claim).to_be_visible()
        run["pr"]["ci_checks"] = [{**check, "run_id": 457}]
        for panel in selected:
            expect(panel.get_by_text("Current independent check")).to_have_count(0, timeout=14_000)
        expect(claim).to_have_count(0, timeout=14_000)
        expect(overview.get_by_text("GitHub CI · refreshing", exact=True)).to_be_visible()
        current["run"] = deepcopy(run)
        for panel in selected:
            expect(panel.get_by_text("Current independent check")).to_be_visible(timeout=14_000)
        expect(claim).to_be_visible(timeout=14_000)

        run.update(state="taken_over", attempt=run["attempt"] + 1)
        current["run"] = {**deepcopy(run), "attempt": run["attempt"] - 1}
        current["events"] = [{"kind": "taken_over", "message": "Earlier handback",
                              "data": {"workspace": "/prior-attempt-workspace"}}]
        expect(selected[0].get_by_text("Handed back", exact=True)).to_be_visible(timeout=14_000)
        expect(selected[0].get_by_label("Run controls")).to_have_count(0)
        expect(selected[0].get_by_text("/prior-attempt-workspace")).to_have_count(0)
        current["run"] = deepcopy(run)
        current["events"][0]["data"]["workspace"] = "/current-attempt-workspace"
        expect(selected[0].get_by_text("/current-attempt-workspace", exact=True)).to_be_visible(timeout=14_000)
        expect(selected[0].get_by_role("button", name="Verify edited workspace")).to_be_visible()
    finally:
        for route in waiting:
            route.abort()
        for page in pages:
            page.close()
