"""Exercise partially populated native PR cache entries in an authenticated Chromium session."""
from playwright.sync_api import expect


def check_pr_observations(page, source, project, url, head, base):
    path = "/c/" + source
    # A real browser navigation creates a fresh document. Seed the app's actual query client
    # on another route, then navigate within the app so the source chat sees existing reads.
    def navigate(destination):
        page.evaluate("""path => {
          history.pushState({}, "", path);
          dispatchEvent(new PopStateEvent("popstate"));
        }""", destination)

    def seed(records):
        page.evaluate("""({session, url, records}) => {
          const element = document.querySelector("main") ?? document.querySelector("#root > *");
          const key = Object.keys(element).find(name => name.startsWith("__reactFiber$"));
          let fiber = element[key];
          while (fiber && typeof fiber.memoizedProps?.client?.setQueryData !== "function")
            fiber = fiber.return;
          if (!fiber) throw Error("The authenticated app has no mounted QueryClientProvider");
          const client = fiber.memoizedProps.client;
          const keys = [["github-info", session], ["pr-page-github-info", session, url],
                        ["github-info", session, url], ["pr-page-github-info", session]];
          const now = Date.now();
          keys.forEach((key, index) => {
            const entry = records[index];
            client.setQueryData(key, {pr: entry ? {url, ...entry.pr} : null},
                                {updatedAt: now + (entry?.time ?? 0)});
          });
        }""", {"session": source, "url": url, "records": records})

    def read(time, **pr):
        return {"time": time, "pr": pr}

    matched = read(4, head_sha=head, base_sha=base)
    changed_head = read(1, head_sha="1" * 40)
    changed_base = read(1, base_sha="2" * 40)
    head_only, base_only = read(2, head_sha=head), read(2, base_sha=base)
    verified = "Draft ready · Verified " + head[:12]
    changed = "PR changed after verification"
    phase = page.get_by_test_id("factory-chat-phase")
    activity = page.locator('[aria-label="Factory activity"]')
    for records, expected in (
        ([changed_head, base_only], changed),
        ([base_only, changed_head], changed),
        ([changed_base, head_only], changed),
        ([head_only, changed_base], changed),
        ([changed_head, base_only, read(3, url=url + "1", head_sha=head)], changed),
        ([changed_head, base_only, matched], verified),
        ([changed_base, head_only, matched], verified),
        ([matched, read(4, head_sha="1" * 40)], changed),
        ([read(1, url=url + "1", head_sha="1" * 40), base_only], verified),
    ):
        seed(records)
        navigate(path)
        expect(phase).to_have_text(expected)
        for label in ("Open review", "Discuss in chat"):
            control = activity.get_by_role("button", name=label, exact=True)
            if expected == changed:
                expect(control).to_have_count(0)
            else:
                expect(control).to_be_visible()

    run = project["tasks"][0]["run"]
    listing = {**project, "source_session": source}
    state = {"backend": "live", "projects": [listing], "replays": []}
    board_api = "**/v1/extensions/factory-board"
    page.route(board_api, lambda route: route.fulfill(json=state))
    try:
        for extension in ("jomak.factory", "jomak.factory-board"):
            seed([changed_head, base_only])
            navigate("/extensions/" + extension + "/home?view=overview")
            link = page.locator(f'a[href*="view=projects&project={project["id"]}&run={run["id"]}"]').first
            expect(link).to_be_visible()
            row = link.locator("..")
            claim = row.get_by_text("Verified commit " + head, exact=True)
            # A valid later exact observation must restore this very row before withdrawal.
            seed([changed_head, base_only, matched])
            expect(claim).to_be_visible()
            seed([head_only, changed_base])
            expect(claim).to_have_count(0)
    finally:
        page.unroute(board_api)
