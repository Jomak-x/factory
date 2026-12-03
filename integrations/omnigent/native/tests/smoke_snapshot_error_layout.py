"""Exercise long retained identities and service errors in authenticated phone views."""
import re

from playwright.sync_api import expect


def check_snapshot_error_layout(context, origin):
    project_title, run_title = "W" * 100, "M" * 100
    long_error = "SnapshotUnavailable" + "X" * 493
    detail_error = "DetailUnavailable" + "D" * 495
    endpoint = "/v1/extensions/factory-board"

    def operation(name, **fields):
        result = context.request.post(
            endpoint, headers={"Origin": origin, "X-Omnigent-Factory-Board": "1"},
            data={"operation": name, **fields},
        )
        assert result.ok, (name, result.status)
        return result.json()

    project = operation("createProject", body={
        "title": project_title, "goal": "Check order totals", "mode": "pr",
        "tasks": [{"key": "totals", "title": run_title, "description": "Handle empty order totals."}],
    })
    operation("projectAction", id=project["id"], body={"action": "approve", "revision": project["revision"]})
    record = next(row for row in operation("state")["projects"] if row["id"] == project["id"])
    run = record["tasks"][0]["run"]

    def fits(locator):
        return locator.evaluate("""element => {
            const box = element.getBoundingClientRect();
            const range = document.createRange();
            range.selectNodeContents(element);
            const lines = [...range.getClientRects()];
            return {width: element.clientWidth, content: element.scrollWidth, lines: lines.length,
              fits: box.left >= 0 && box.right <= innerWidth + 1 &&
                element.scrollWidth <= element.clientWidth + 1 && lines.length > 1 &&
                lines.every(line => line.left >= box.left - 1 && line.right <= box.right + 1)};
        }""")

    for theme in ("light", "dark"):
        phone = context.browser.new_context(
            base_url=origin, viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True,
            color_scheme=theme, storage_state=context.storage_state(),
        )
        try:
            for extension in ("jomak.factory-board", "jomak.factory"):
                page = phone.new_page()
                failing = None

                def respond(route):
                    if route.request.post_data_json.get("operation") == failing:
                        message = long_error if failing == "state" else detail_error
                        route.fulfill(status=503, json={"detail": message})
                    else:
                        route.continue_()

                page.route("**" + endpoint, respond)
                page.goto(f'/extensions/{extension}/home?view=projects&project={project["id"]}&run={run["id"]}')
                main = page.get_by_test_id("factory-board-surface" if extension.endswith("-board") else "factory-monitor-surface")
                proof = main.get_by_text(re.compile(r"^Independent checks passed"))
                expect(proof).to_be_visible(timeout=45_000)
                healthy_proof = proof.text_content()
                merge = main.get_by_role("button", name="Demo merge", exact=True)
                if extension.endswith("-board"):
                    expect(merge).to_be_visible()
                failing = "state"
                retry = main.get_by_role("button", name="Retry refresh")
                expect(retry).to_be_visible(timeout=15_000)
                retained = (
                    main.locator("p").filter(has_text=re.compile("^" + project_title + "$")),
                    main.get_by_role("heading", name=run_title, exact=True),
                    main.get_by_role("alert"),
                )
                expect(retained[-1]).to_have_text("Factory status unconfirmed. " + long_error)
                bounds = {label: fits(node) for label, node in zip(("project", "run", "alert"), retained)}
                assert all(item["fits"] for item in bounds.values()), (extension, theme, bounds)
                assert main.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
                expect(proof).to_have_count(0)
                expect(merge).to_have_count(0)
                expect(main.get_by_label("Run controls")).to_have_count(0)
                expect(main.get_by_role("button")).to_have_count(1)
                retry.focus()
                expect(retry).to_be_focused()
                failing = None
                with page.expect_request(lambda req: req.url.endswith(endpoint) and
                                         req.post_data_json.get("operation") == "state"):
                    retry.press("Enter")
                expect(retry).to_have_count(0)
                expect(proof).to_have_text(healthy_proof)
                if extension.endswith("-board"):
                    expect(merge).to_be_visible()

                # The neighboring detail-request alert renders in the regular surface.
                failing = "getRun"
                alert = main.get_by_role("alert")
                expect(alert).to_have_text(detail_error, timeout=15_000)
                bounds = fits(alert)
                assert bounds["fits"], (extension, theme, "detail error", bounds)
                expect(proof).to_have_count(0)
                expect(merge).to_have_count(0)
                page.close()
        finally:
            phone.close()
