"""Exercise partially populated native PR cache entries in an authenticated Chromium session."""
from playwright.sync_api import expect


def check_pr_observations(page, source, project, url, head, base, other_source):
    path = "/c/" + source
    run = {**project["tasks"][0]["run"], "project_id": project["id"]}
    catalog = page.request.get("/v1/extensions")
    assert catalog.ok, f"Extension catalog returned {catalog.status}"
    enabled = {entry["id"] for entry in catalog.json()["data"] if entry["status"] == "enabled"}
    assert "jomak.factory-board" in enabled, "Native Factory board is missing from the catalog"
    board_extensions = [name for name in ("jomak.factory", "jomak.factory-board") if name in enabled]
    # A real browser navigation creates a fresh document. Seed the app's actual query client
    # on another route, then navigate within the app so the source chat sees existing reads.
    def navigate(destination):
        page.evaluate("""path => {
          history.pushState({}, "", path);
          dispatchEvent(new PopStateEvent("popstate"));
        }""", destination)

    def seed(records, owner=source, clock=None):
        latest = page.evaluate("""({session, url, records, clock}) => {
          const element = document.querySelector("main") ?? document.querySelector("#root > *");
          const key = Object.keys(element).find(name => name.startsWith("__reactFiber$"));
          let fiber = element[key];
          while (fiber && typeof fiber.memoizedProps?.client?.setQueryData !== "function")
            fiber = fiber.return;
          if (!fiber) throw Error("The authenticated app has no mounted QueryClientProvider");
          const client = fiber.memoizedProps.client;
          const keys = [["github-info", session], ["pr-page-github-info", session, url],
                        ["github-info", session, url], ["pr-page-github-info", session]];
          const now = clock ?? Date.now();
          keys.forEach((key, index) => {
            const entry = records[index];
            client.setQueryData(key, {pr: entry ? {url, ...entry.pr} : null},
                                {updatedAt: now + (entry?.time ?? 0)});
          });
          return now + Math.max(0, ...records.map(entry => entry?.time ?? 0));
        }""", {"session": owner, "url": url, "records": records, "clock": clock})
        # The next wall-clock read must follow these synthetic observations. An explicit
        # clock still allows tests to replay older or equal timestamps within a case.
        page.wait_for_function("written => Date.now() > written", arg=latest, polling=5)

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
    def check_discussion(pr_label, ci):
        # A discussion appends evidence to the operator's own unsent composer text.
        composer = page.locator("[data-composer-input]:visible").first
        original = "Question I edited before discussing " + pr_label
        composer.fill(original)
        items_path = f"/v1/sessions/{source}/items"
        before = page.request.get(items_path)
        assert before.ok
        activity.get_by_role("button", name="Discuss in chat", exact=True).click()
        expected_lines = [
            original, f"Project ID: {project['id']}", f"Run ID: {run['id']}",
            f"Verified base {base}", f"Verified commit {head}",
            "Independent checks passed: Fixture orders check",
            f"{pr_label}: {url}", f"GitHub CI: {ci}",
        ]
        if run["pr"].get("ci_required"):
            expected_lines.append("Required GitHub checks passed: Fixture orders check (App 123, run 456)")
        page.wait_for_function("""lines => {
            const box = document.querySelector('[data-composer-input]');
            const text = box?.value ?? box?.innerText ?? "";
            return lines.every(line => text.split(/\\r?\\n/).includes(line));
        }""", arg=expected_lines)
        after = page.request.get(items_path)
        assert after.ok and after.json()["data"] == before.json()["data"]

    navigate(path)
    expect(phase).to_have_text(verified)
    check_discussion("Draft PR", "passed")

    for records, expected in (
        ([changed_head, base_only], changed),
        ([base_only, changed_head], changed),
        ([changed_base, head_only], changed),
        ([head_only, changed_base], changed),
        ([changed_head, base_only, read(3, url=url + "1", head_sha=head)], changed),
        ([changed_head, base_only, matched], verified),
        ([changed_base, head_only, matched], verified),
        ([matched, read(4, head_sha="1" * 40)], changed),
        ([read(1, url=url + "1", head_sha="1" * 40), base_only, read(3, head_sha=head)], verified),
    ):
        seed(records)
        navigate(path)
        expect(phase).to_have_text(expected)
        picker_row = page.locator(f'#factory-work-{source}-{project["id"]}-{run["id"]}')
        if not picker_row.is_visible():
            page.locator("summary").filter(has_text="Factory work").click()
        expect(picker_row).to_be_visible()
        expect(picker_row).to_contain_text(changed if expected == changed else "Draft ready")
        for label in ("Open review", "Discuss in chat"):
            control = activity.get_by_role("button", name=label, exact=True)
            if expected == changed:
                expect(control).to_have_count(0)
            else:
                expect(control).to_be_visible()

    # Replacing the same key cannot forget a move; older full reads and other identities
    # cannot repair it. Equal-time disagreements remain ambiguous until a later confirmation.
    for field, expected_sha in (("head_sha", head), ("base_sha", base)):
        anchor = page.evaluate("Date.now()")
        seed([None, None, read(10, **{field: "c" * 40})], clock=anchor)
        expect(phase).to_have_text(changed)
        seed([None, None, read(12, state="OPEN", is_draft=True)], clock=anchor)
        seed([read(8, head_sha=head, base_sha=base)], clock=anchor)
        seed([read(15, head_sha=head, base_sha=base)], owner=other_source, clock=anchor)
        seed([read(16, url=url + "1", head_sha=head, base_sha=base)], clock=anchor)
        expect(phase).to_have_text(changed)
        seed([None, None, read(10, **{field: expected_sha})], clock=anchor)
        expect(phase).to_have_text(changed)
        seed([None, None, read(20, **{field: expected_sha})], clock=anchor)
        expect(phase).to_have_text(verified)

    def native_cache(operation):
        return page.evaluate("""({source, operation}) => {
          const element = document.querySelector("main") ?? document.querySelector("#root > *");
          let fiber = element[Object.keys(element).find(name => name.startsWith("__reactFiber$"))];
          while (fiber && !fiber.memoizedProps?.client?.setQueryData) fiber = fiber.return;
          const client = fiber.memoizedProps.client;
          const key = ["github-info", source];
          if (operation === "refetch-source" || operation === "refetch-board") {
            const queryKey = operation === "refetch-source" ? ["factory-chat",source] : ["factory-board-state"];
            return client.invalidateQueries({queryKey, exact:true});
          }
          if (operation === "click-on-poll-error") {
            const button = Array.from(document.querySelectorAll("button")).find(b => b.textContent.trim() === "Discuss in chat");
            const stop = client.getQueryCache().subscribe(event => {
              if (event.type === "updated" && event.action.type === "error" &&
                  event.query.queryKey[0] === "factory-chat" && event.query.queryKey[1] === source) {
                stop();
                button.click();
              }
            });
            return;
          }
          if (operation === "refetch-pr") {
            const data = client.getQueryData(key);
            return client.fetchQuery({queryKey:key, queryFn:async () => data, staleTime:0});
          }
          const retainedTime = operation.preserveTime
            ? {updatedAt:client.getQueryState(key).dataUpdatedAt} : undefined;
          client.setQueryData(key, old => ({...old, pr: {...old.pr, ...operation}}), retainedTime);
        }""", {"source": source, "operation": operation})

    # Native metadata writes may carry an obsolete full snapshot from their own key.
    # Changing draft status observes that one field. Only a real later read confirms the SHA.
    seed([read(1, state="OPEN", is_draft=True, head_sha=head, base_sha=base),
          read(2, head_sha="e" * 40)])
    expect(phase).to_have_text(changed)
    native_cache({"labels": [{"name":"bug"}]})
    expect(phase).to_have_text(changed)
    native_cache({"is_draft": False})
    expect(phase).to_have_text("PR marked ready")
    native_cache({"is_draft": True})
    expect(phase).to_have_text(changed)
    native_cache({"labels": [], "preserveTime": True})
    expect(phase).to_have_text(changed)
    native_cache("refetch-pr")
    expect(phase).to_have_text(verified)

    # The source owner has advanced the candidate while a previously green state poll fails.
    # Exercise the native click handler at the instant the failure enters the cache.
    source_run = project["tasks"][0]["run"]
    saved = dict(source_run)
    state_api = f"**/v1/extensions/factory-chat/{source}"
    moved_head = "4" * 40
    navigate(path + f"?project={project['id']}&run={source_run['id']}")
    expect(phase).to_have_text(verified)
    composer = page.locator("[data-composer-input]:visible").first
    composer.fill("Keep my current question")
    failed = True
    def poll(route):
        if failed and route.request.post_data_json["action"] == "state":
            route.fulfill(status=503, json={"detail": "Source temporarily unavailable"})
        else:
            route.continue_()
    page.route(state_api, poll)
    try:
        source_run.update(candidate_sha=moved_head, pr={**saved["pr"], "commit":moved_head})
        if saved["pr"].get("ci_required"):
            source_run["pr"].update(ci="pending", ci_checks=[])
        native_cache("click-on-poll-error")
        native_cache("refetch-source")
        expect(phase).to_have_text("Factory status unconfirmed")
        for label in ("Discuss in chat", "Open review"):
            expect(activity.get_by_role("button", name=label, exact=True)).to_have_count(0)
        expect(activity.get_by_role("link", name="Open separate review chat")).to_have_count(0)
        assert composer.evaluate("box => box.value ?? box.innerText") == "Keep my current question"
        activity.get_by_role("button", name="Run details", exact=True).click()
        panel = page.get_by_test_id("factory-chat-side-panel")
        expect(panel.get_by_text("Independent checks passed", exact=False)).to_have_count(0)
        expect(panel.get_by_role("alert")).to_contain_text("Source temporarily unavailable")
        expect(panel.get_by_role("heading", name=source_run["title"], exact=True)).to_be_visible()
        failed = False
        panel.get_by_role("button", name="Retry refresh", exact=True).click()
        expect(phase).to_have_text("PR changed after verification")
        # The last native PR read still identifies the old head. Refresh it independently.
        seed([read(1, state="OPEN", is_draft=True, head_sha=moved_head, base_sha=base)])
        expect(phase).to_have_text("Draft ready")
        expect(activity.get_by_role("button", name="Discuss in chat", exact=True)).to_have_count(0)
        last = saved["events"][-1]
        source_run["events"] = [*saved["events"], {**last, "data":{**last["data"], "candidate_sha":moved_head}}]
        native_cache("refetch-source")
        if saved["pr"].get("ci_required"):
            expect(phase).to_have_text("Draft ready")
            expect(activity.get_by_role("button", name="Discuss in chat", exact=True)).to_have_count(0)
            new_checks = [{**check, "run_id": 457} for check in saved["pr"]["ci_checks"]]
            source_run["pr"].update(ci="passed", ci_checks=new_checks)
            native_cache("refetch-source")
        expect(phase).to_have_text("Draft ready · Verified " + moved_head[:12])
        expect(activity.get_by_role("button", name="Discuss in chat", exact=True)).to_be_visible()
        panel.get_by_role("button", name="Close Factory plan", exact=True).click()
    finally:
        source_run.update(saved)
        page.unroute(state_api)
    page.goto(path)
    expect(phase).to_have_text(verified)

    listing = {**project, "source_session": source}
    state = {"backend": "live", "projects": [listing], "replays": []}
    board_api = "**/v1/extensions/factory-board"
    board_failed = False
    def board_read(route):
        operation = route.request.post_data_json["operation"]
        if operation == "state" and board_failed:
            route.fulfill(status=503, json={"detail": "Board temporarily unavailable"})
        elif operation == "getRun":
            route.fulfill(json={"run": run, "events": run["events"]})
        else:
            route.fulfill(json=state)
    page.route(board_api, board_read)
    try:
        for extension in board_extensions:
            seed([changed_head, base_only])
            navigate("/extensions/" + extension + "/home?view=overview")
            link = page.locator(f'a[href*="view=projects&project={project["id"]}&run={run["id"]}"]').first
            expect(link).to_be_visible()
            expect(link).to_contain_text(changed)
            row = link.locator("..")
            claim = row.get_by_text("Verified commit " + head, exact=True)
            # A valid later exact observation must restore this very row before withdrawal.
            seed([changed_head, base_only, matched])
            expect(claim).to_be_visible()
            expect(link).to_contain_text("Draft ready")
            seed([head_only, changed_base])
            expect(claim).to_have_count(0)
            expect(link).to_contain_text(changed)

            seed([changed_head, base_only])
            navigate(f'/extensions/{extension}/home?project={project["id"]}&run={run["id"]}')
            selected = page.get_by_role("heading", name=run["title"], exact=True).last.locator("..")
            expect(selected.get_by_text(changed, exact=True)).to_be_visible()
            seed([changed_head, base_only, matched])
            expect(selected.get_by_text("Draft ready", exact=True)).to_be_visible()
        for extension in board_extensions:
            target = f'/extensions/{extension}/home?project={project["id"]}&run={run["id"]}'
            navigate(target)
            claim = page.get_by_text("Verified commit " + head, exact=True)
            expect(claim).to_be_visible()
            board_failed = True
            native_cache("refetch-board")
            expect(page.get_by_role("alert")).to_contain_text("Factory status unconfirmed")
            expect(page.get_by_role("heading", name=run["title"], exact=True)).to_be_visible()
            expect(claim).to_have_count(0)
            expect(page.get_by_role("button", name="Replay candidates", exact=True)).to_have_count(0)
            board_failed = False
            page.get_by_role("button", name="Retry refresh", exact=True).click()
            expect(claim).to_be_visible()
            assert page.url.endswith(target)
        # The owner observes closure independently of revisions, even when another read
        # supplies the exact verified SHAs or overwrites the original key without a state.
        navigate(path)
        statuses = (
            ("CLOSED", False, "PR closed", "The pull request is closed."),
            ("MERGED", False, "PR merged", "The pull request is merged."),
            ("OPEN", False, "PR marked ready", "The pull request is marked ready for review."),
        )
        for state_value, draft, label, _ in statuses:
            seed([read(1, state=state_value, is_draft=draft), matched])
            expect(phase).to_have_text(label)
            seed([read(2, head_sha=head), read(3, base_sha=base), read(4, state="OPEN", is_draft=True, url=url+"1")])
            expect(phase).to_have_text(label)
            expect(picker_row).to_contain_text(label)
            for action in ("Open review", "Discuss in chat"):
                expect(activity.get_by_role("button", name=action, exact=True)).to_have_count(0)
            expect(activity.get_by_role("link", name="Open separate review chat")).to_have_count(0)
            for extension in board_extensions:
                navigate(f'/extensions/{extension}/home?project={project["id"]}&run={run["id"]}')
                selected = page.get_by_role("heading", name=run["title"], exact=True).last.locator("..")
                expect(selected.get_by_text(label, exact=True)).to_be_visible()
                expect(link).to_contain_text(label)
                expect(link.locator("..").get_by_text("Verified commit " + head)).to_have_count(0)
            navigate(path)
            seed([read(4, state="OPEN", head_sha=head, base_sha=base)])
            expect(phase).to_have_text("PR marked ready")
            seed([read(5, is_draft=True, head_sha=head, base_sha=base)])
            expect(phase).to_have_text(verified)
            expect(activity.get_by_role("button", name="Open review", exact=True)).to_be_visible()

        # The review fetch itself can be the first observation of closure. Preserve the
        # authenticated host response and replace only the forge lifecycle in this fixture.
        pr_api = f"**/v1/sessions/{source}/resources/github?*"
        for state_value, draft, label, message in statuses:
            page.goto(path)
            expect(phase).to_have_text(verified)
            def terminal_read(route):
                response = route.fetch()
                assert response.ok
                info = response.json()
                assert info["pr"]["head_sha"] == head and info["pr"]["base_sha"] == base
                info["pr"].update(state=state_value, is_draft=draft)
                route.fulfill(response=response, json=info)
            page.route(pr_api, terminal_read)
            try:
                activity.get_by_role("button", name="Open review", exact=True).click()
                expect(activity.get_by_text(message, exact=True)).to_be_visible(timeout=25_000)
                expect(phase).to_have_text(label)
                expect(page.get_by_role("tablist", name="Pull request", exact=True)).to_have_count(0)
                expect(activity.get_by_role("link", name="Open separate review chat")).to_have_count(0)
            finally:
                page.unroute(pr_api)
        # Direct proof failures close review and discussion, including the fallback link.
        for replacement, expected in (
            ({"head_sha": "c" * 40}, changed), ({"base_sha": "d" * 40}, changed),
            ({"head_sha": None}, "PR revision unconfirmed"), ({"base_sha": None}, "PR revision unconfirmed"),
            ({"url": url + "1"}, "PR revision unconfirmed"), (None, "PR revision unconfirmed"),
        ):
            page.goto(path)
            expect(phase).to_have_text(verified)
            def incomplete_read(route):
                response = route.fetch()
                assert response.ok
                info = response.json()
                info["pr"] = {**info["pr"], **replacement} if replacement is not None else None
                route.fulfill(response=response, json=info)
            page.route(pr_api, incomplete_read)
            try:
                activity.get_by_role("button", name="Open review", exact=True).click()
                expect(activity.get_by_role("alert")).to_be_visible(timeout=25_000)
                expect(phase).to_have_text(expected)
                seed([None, None, read(3, state="OPEN", is_draft=True)])
                expect(phase).to_have_text(expected)
                expect(activity.get_by_role("button", name="Discuss in chat")).to_have_count(0)
                expect(activity.get_by_role("link", name="Open separate review chat")).to_have_count(0)
                expect(page.get_by_role("tablist", name="Pull request", exact=True)).to_have_count(0)
                seed([read(5, state="OPEN", is_draft=True, head_sha=head, base_sha=base)])
                expect(phase).to_have_text(verified)
                expect(activity.get_by_role("button", name="Open review", exact=True)).to_be_visible()
            finally:
                page.unroute(pr_api)
        # A successful PR response cannot navigate after the owner's latest verification fails.
        page.goto(path)
        expect(phase).to_have_text(verified)
        pending = []
        events = project["tasks"][0]["run"]["events"]
        previous_events = list(events)
        def hold_review(route):
            pending.append(route)
            page.evaluate("window.factoryPendingReview = true")
        page.route(pr_api, hold_review)
        try:
            with page.expect_request(lambda request: "/resources/github?" in request.url):
                activity.get_by_role("button", name="Open review", exact=True).click()
            page.wait_for_function("window.factoryPendingReview === true")
            previous = events[-1]
            events.append({**previous, "data": {**previous["data"], "passed": False}})
            native_cache("refetch-source")
            expect(activity.get_by_role("button", name="Open review", exact=True)).to_have_count(0)
            expect(activity.get_by_role("button", name="Discuss in chat", exact=True)).to_have_count(0)
            for route in pending:
                response = route.fetch()
                assert response.ok and response.json()["pr"]["head_sha"] == head
                route.fulfill(response=response)
            expect(activity.get_by_text("Factory verification changed.", exact=True)).to_be_visible()
            expect(page.get_by_role("tablist", name="Pull request", exact=True)).to_have_count(0)
        finally:
            events[:] = previous_events
            page.unroute(pr_api)
        # A response started against one required run cannot navigate using a later green run.
        source_run = project["tasks"][0]["run"]
        prior_pr = source_run["pr"]
        rule = {"name": "Orders head", "app_id": 123, "run_id": 456, "state": "passed"}
        source_run["pr"] = {**prior_pr, "ci_required": True, "ci": "passed", "ci_checks": [rule]}
        page.goto(path)
        expect(phase).to_have_text(verified)
        activity.get_by_role("button", name="Run details", exact=True).click()
        panel = page.get_by_test_id("factory-chat-side-panel")
        pr_line = panel.locator("p").filter(has_text="Draft PR #42")
        current = "Draft PR #42 · CI passed · Orders head (passed)"
        expect(pr_line).to_have_text(current)
        for moved in (changed_head, changed_base):
            seed([moved])
            expect(phase).to_have_text(changed)
            expect(pr_line).to_have_text("Draft PR #42")
            expect(panel.get_by_text("Previous candidate passed independent checks", exact=False)).to_be_visible()
            seed([matched])
            expect(pr_line).to_have_text(current)
        panel.get_by_role("button", name="Close Factory plan").click()
        pending.clear()
        page.route(pr_api, hold_review)
        try:
            with page.expect_request(lambda request: "/resources/github?" in request.url):
                activity.get_by_role("button", name="Open review", exact=True).click()
            page.wait_for_function("window.factoryPendingReview === true")
            source_run["pr"]["ci_checks"] = [{**rule, "run_id": 457}]
            native_cache("refetch-source")
            for route in pending:
                response = route.fetch()
                assert response.ok and response.json()["pr"]["head_sha"] == head
                route.fulfill(response=response)
            expect(activity.get_by_text("Factory verification changed.", exact=True)).to_be_visible()
            expect(page.get_by_role("tablist", name="Pull request", exact=True)).to_have_count(0)
        finally:
            source_run["pr"] = prior_pr
            page.unroute(pr_api)
        # A standalone project can learn the same fact from the controller's GitHub Sync.
        listing["source_session"] = None
        run["pr"]["is_draft"] = False
        try:
            for extension in board_extensions:
                page.goto(f'/extensions/{extension}/home?project={project["id"]}&run={run["id"]}')
                selected = page.get_by_role("heading", name=run["title"], exact=True).last.locator("..")
                expect(selected.get_by_text("PR marked ready", exact=True)).to_be_visible()
                expect(link).to_contain_text("PR marked ready")
                expect(link.locator("..").get_by_text("Verified commit " + head)).to_have_count(0)
        finally:
            listing["source_session"] = source
            run["pr"]["is_draft"] = True
        # A merged run is history. A later read of the same PR may legitimately see a new base.
        source_run = project["tasks"][0]["run"]
        original_pr = source_run["pr"]
        try:
            # A terminal PR receipt can arrive before the controller updates the run state.
            source_run["pr"] = {**original_pr, "state": "merged"}
            page.goto(path)
            expect(phase).to_have_text("PR merged")
            expect(activity.get_by_role("button", name="Open review", exact=True)).to_have_count(0)
            expect(activity.get_by_role("link", name="Open separate review chat")).to_have_count(0)
            for entry in (source_run, run):
                entry.update(state="merged", pr={**original_pr, "state": "merged",
                                                    "ci": {"status": "completed", "conclusion": "failure"}})
            merged_ci_label = "failure"
            if original_pr.get("ci_required"):
                page.goto(path)
                expect(phase).to_have_text("Merged")
                expect(activity.get_by_role("button", name="Discuss in chat", exact=True)).to_have_count(0)
                for entry in (source_run, run):
                    entry["pr"] = {**original_pr, "state": "merged"}
                merged_ci_label = "passed"
            page.goto(path)
            expect(phase).to_contain_text("Merged")
            seed([changed_base, head_only])
            expect(phase).to_have_text("Merged")
            page.locator("summary").filter(has_text="Factory work").click()
            expect(picker_row).to_contain_text("Merged")
            activity.get_by_role("button", name="Run details", exact=True).click()
            panel = page.get_by_test_id("factory-chat-side-panel")
            expect(panel.get_by_text("Merged", exact=True)).to_be_visible()
            for records, expected in (
                ([changed_base, head_only], "Merged"),
                ([changed_base, head_only, matched], "Merged · Verified " + head[:12]),
            ):
                seed(records)
                expect(phase).to_have_text(expected)
                for scope in (activity, panel):
                    expect(scope.get_by_role("button", name="Open review", exact=True)).to_have_count(0)
                    expect(scope.get_by_role("link", name="Open separate review chat")).to_have_count(0)
            check_discussion("Merged PR", merged_ci_label)
            seed([changed_base, head_only])
            expect(activity.get_by_role("button", name="Discuss in chat", exact=True)).to_have_count(0)
            for extension in board_extensions:
                navigate(f'/extensions/{extension}/home?project={project["id"]}&run={run["id"]}')
                selected = page.get_by_role("heading", name=run["title"], exact=True).last.locator("..")
                expect(selected.get_by_text("Merged", exact=True)).to_be_visible()
                expect(link).to_contain_text("Merged")
        finally:
            for entry in (source_run, run):
                entry.update(state="draft", pr=original_pr)
        page.goto(path)
        expect(phase).to_have_text(verified)
        seed([changed_base, head_only])
        expect(phase).to_have_text(changed)
        seed([changed_base, head_only, matched])
        expect(activity.get_by_role("button", name="Open review", exact=True)).to_be_visible()
    finally:
        page.unroute(board_api)
