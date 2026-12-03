"""Check worker Health during an isolated metrics outage in the authenticated Board."""
from playwright.sync_api import expect


def check_board_health(context):
    page = context.new_page()
    active = True
    outage = False
    last_error = "Previous synthetic worker error"
    outage_detail = "Synthetic metrics service outage"

    def board_read(route):
        if route.request.post_data_json["operation"] != "metrics":
            route.continue_()
        elif outage:
            route.fulfill(status=503, json={"detail": outage_detail})
        else:
            response = route.fetch()
            assert response.ok, response.status
            metrics = response.json()
            if active:
                metrics["worker"].update(active=True, last_error=last_error)
                metrics["checks"]["receipts"] = 17
            else:
                assert not metrics["worker"]["active"]
            route.fulfill(response=response, json=metrics)

    def is_metrics(response, status):
        return (response.url.endswith("/v1/extensions/factory-board") and
                response.status == status and response.request.post_data_json["operation"] == "metrics")

    page.route("**/v1/extensions/factory-board", board_read)
    board = page.get_by_test_id("factory-board-surface")
    retry = board.get_by_role("button", name="Retry health")
    alert = board.get_by_role("alert").filter(has_text=outage_detail)

    def check_unavailable():
        for text in ("Executing a stage", "Idle", "17 verification receipts"):
            expect(board.get_by_text(text, exact=True)).to_have_count(0)
        expect(board).not_to_contain_text(last_error)
        expect(alert).to_be_visible()
        expect(retry).to_be_visible()
        expect(board.get_by_role("navigation", name="Factory views")).to_be_visible()

    def recover():
        nonlocal outage
        retry.focus()
        expect(retry).to_be_focused()
        with page.expect_response(lambda response: is_metrics(response, 200)):
            outage = False
            retry.press("Enter")
        expect(board.get_by_text("Idle", exact=True)).to_be_visible()
        expect(board.get_by_text("0 verification receipts", exact=True)).to_be_visible()
        expect(board).not_to_contain_text(last_error)
        expect(alert).to_have_count(0)

    try:
        page.goto("/extensions/jomak.factory-board/home?view=health")
        expect(board.get_by_text("Executing a stage", exact=True)).to_be_visible()
        expect(board.get_by_text("17 verification receipts", exact=True)).to_be_visible()
        expect(board).to_contain_text(last_error)
        with page.expect_response(lambda response: is_metrics(response, 503), timeout=15000):
            active = False
            outage = True
        check_unavailable()
        recover()

        outage = True
        page.reload()
        check_unavailable()
        board.get_by_role("button", name="projects", exact=True).click()
        expect(board.get_by_role("heading", name="Projects", exact=True)).to_be_visible()
        expect(alert).to_have_count(0)
        board.get_by_role("button", name="health", exact=True).click()
        check_unavailable()
        recover()
    finally:
        page.close()
