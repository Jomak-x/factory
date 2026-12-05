"""Verify Factory PR attachment in a real Omnigent chat with a read-only forge fixture."""
import argparse
from base64 import b64encode
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from threading import Thread
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from playwright.sync_api import expect, sync_playwright

from smoke_mobile_errors import check_source_errors
from smoke_workspace_cockpit import check_workspace_cockpit
from smoke_pr_observations import check_pr_observations
from smoke_real_omnigent import free_port, readiness, service

ROOT = Path(__file__).resolve().parents[4]
REPOSITORY = "fixture/orders"
TITLE = "Fix empty orders in the review fixture"
PR_URL = f"https://github.com/{REPOSITORY}/pull/42"
HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40
FACTORY_TITLE = "Verify empty order totals from the original chat"
GH_SOURCE = r'''
import json
import sys

args = sys.argv[1:]
pr = {
    "number": 42, "title": "Fix empty orders in the review fixture",
    "url": "https://github.com/fixture/orders/pull/42", "state": "OPEN", "isDraft": True,
    "author": {"login": "factory-fixture"},
    "baseRefName": "main", "headRefName": "factory/fix-orders",
    "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "baseRefOid": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    "headRepository": {"name": "orders"}, "headRepositoryOwner": {"login": "fixture"},
    "body": "Independent checks passed on the exact candidate.", "statusCheckRollup": [{
        "name": "Fixture orders check", "status": "COMPLETED", "conclusion": "SUCCESS",
    }],
    "comments": [], "reviews": [], "reviewRequests": [], "latestReviews": [], "labels": [],
    "mergeStateStatus": "CLEAN", "autoMergeRequest": None,
}
files = [{"filename": "orders.py", "status": "modified", "additions": 1, "deletions": 1, "changes": 2,
          "patch": "@@ -1 +1 @@\n-return None\n+return 0"}]
if args[:2] == ["auth", "status"]:
    print(json.dumps({"hosts": {"github.com": [{"login": "factory-fixture", "state": "success", "active": True}]}}))
elif args[:2] == ["pr", "view"] and "--json" in args:
    if "-R" not in args or args[args.index("-R") + 1] not in ("fixture/orders", "github.com/fixture/orders"):
        sys.exit(1)
    fields = args[args.index("--json") + 1].split(",")
    print(json.dumps({key: pr[key] for key in fields if key in pr}))
elif args[:2] == ["pr", "diff"]:
    if "--name-only" in args:
        print("orders.py")
    else:
        print("diff --git a/orders.py b/orders.py\n--- a/orders.py\n+++ b/orders.py\n" + files[0]["patch"])
elif args and args[0] == "api":
    methods = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg in ("--method", "-X")]
    methods.extend(arg.partition("=")[2] for arg in args if arg.startswith("--method="))
    if "graphql" in args:
        try:
            with open(args[args.index("--input") + 1], encoding="utf-8") as handle:
                request = json.load(handle)
        except (IndexError, OSError, TypeError, ValueError):
            sys.exit(1)
        query = request.get("query", "")
        if not query.startswith("query(") or "reviewThreads" not in query:
            sys.exit(1)
        print(json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {
            "nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}
        }, "headRefOid": pr["headRefOid"], "baseRefOid": pr["baseRefOid"]}}}}))
    elif any(method != "GET" for method in methods):
        sys.exit(1)
    elif any("/pulls/42/files" in arg for arg in args):
        print(json.dumps(files))
    elif any(arg.rstrip("/") == "repos/fixture/orders/pulls/42" for arg in args):
        print(json.dumps({"head": {"sha": pr["headRefOid"]}, "base": {"sha": pr["baseRefOid"]},
                          "changed_files": 1}))
    elif any(arg.lstrip("/") == "user" for arg in args):
        print(json.dumps({"login": "factory-fixture"}))
    else:
        print("[]")
elif args in (["version"], ["--version"]):
    print("gh version 2.81.0")
else:
    sys.exit(1)
'''


@contextlib.contextmanager
def factory_fixture(owner, password):
    projects = {}
    authorization = "Basic " + b64encode(f"factory:{password}".encode()).decode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if (self.path != "/api/state" or self.headers.get("Authorization") != authorization
                    or self.headers.get("X-Factory-Actor") != owner):
                self.send_error(403)
                return
            data = json.dumps({"projects": [row for rows in projects.values() for row in rows]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            match = re.fullmatch(r"/api/factory-chat/([0-9a-f]{32})", self.path)
            if (
                not match or self.headers.get("Authorization") != authorization
                or self.headers.get("X-Factory-Actor") != owner
                or json.loads(self.rfile.read(int(self.headers["Content-Length"]))) != {"action": "state"}
            ):
                self.send_error(403)
                return
            data = json.dumps({"backend": "live", "projects": projects.get(match[1], [])}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", projects
        finally:
            server.shutdown()
            thread.join(timeout=3)


def source_receipt(fallback_id, candidate=HEAD_SHA):
    return {
        "id": "c" * 12, "title": FACTORY_TITLE, "goal": "Handle a missing item list.",
        "mode": "pr", "stack": False, "max_tasks": 1, "max_rounds": 3, "max_minutes": 30,
        "profile": "default", "revision": 2, "approved_revision": 2, "status": "active",
        "tasks": [{
            "key": "totals", "title": FACTORY_TITLE, "description": "Check empty totals.", "depends": [],
            "run": {
                "id": "d" * 12, "title": FACTORY_TITLE, "state": "draft", "round": 0,
                "candidate_sha": candidate, "base_sha": BASE_SHA,
                "pr": {"number": 42, "url": PR_URL, "is_draft": True, "review_session_id": fallback_id,
                       "commit": candidate, "ci": "passed"},
                "events": [{"kind": "verification", "message": "Independent checks recorded",
                            "data": {"base_sha": BASE_SHA, "candidate_sha": candidate, "passed": True,
                                     "candidate": [{"name": "Fixture orders check", "code": 0}]}}],
            },
        }],
    }


def check_pinned_run_on_poll(page, source, projects):
    original = projects[source]
    project = {**original[0], "title": "Pinned run selection"}
    task = project["tasks"][0]
    first = {**task["run"], "title": "Build order totals", "state": "build",
             "candidate_sha": None, "pr": None, "events": []}
    second = {**first, "id": "2" * 12, "title": "Check order tags"}
    project["tasks"] = [{**task, "run": first}, {**task, "key": "tags", "run": second}]
    projects[source] = [project]
    cockpit = page.get_by_test_id("factory-chat-cockpit")
    phase = cockpit.get_by_test_id("factory-chat-phase")
    details = cockpit.get_by_role("button", name="Run details", exact=True)
    row = cockpit.locator(f'#factory-work-{source}-{project["id"]}-{second["id"]}')
    path = f"/c/{source}?project={project['id']}&run="
    viewport = page.viewport_size
    try:
        for mobile in (False, True):
            second["state"] = "queued"
            page.set_viewport_size({"width": 390 if mobile else 1500, "height": 900})
            page.goto(f"/c/{source}")
            expect(phase).to_have_text("Building")
            details.press("Enter")
            panel = page.get_by_test_id("factory-chat-drawer" if mobile else "factory-chat-side-panel")
            expect(panel.get_by_role("heading", name=first["title"], exact=True)).to_be_visible()
            second["state"] = "needs_you"
            # Seeing this change on the work row proves a genuine owner-state poll completed.
            expect(row).to_contain_text("Needs your input", timeout=12_000)
            expect(phase).to_have_text("Building")
            expect(panel.get_by_role("heading", name=second["title"], exact=True)).to_have_count(0)
            expect(page).to_have_url(re.compile(re.escape(path + first["id"]) + "$"))

            def close():
                if mobile:
                    page.keyboard.press("Escape")
                    expect(panel).to_have_attribute("data-state", "closed")
                else:
                    panel.get_by_role("button", name="Close Factory plan").press("Enter")
                    expect(panel).to_have_count(0)

            close()
            expect(details).to_be_focused()
            expect(phase).to_have_text("Building")
            page.reload()
            expect(panel.get_by_role("heading", name=first["title"], exact=True)).to_be_visible()
            close()
            cockpit.locator("summary").press("Enter")
            row.press("Enter")
            expect(phase).to_have_text("Needs your input")
            expect(panel.get_by_role("heading", name=second["title"], exact=True)).to_be_visible()
            expect(page).to_have_url(re.compile(re.escape(path + second["id"]) + "$"))
            close()
            expect(row).to_be_focused()
            if mobile:
                for target in (first, second) * 6:
                    trigger = cockpit.locator(f'#factory-work-{source}-{project["id"]}-{target["id"]}')
                    trigger.press("Enter")
                    expect(panel.get_by_role("heading", name=target["title"], exact=True)).to_be_visible()
                    expect(page).to_have_url(re.compile(re.escape(path + target["id"]) + "$"))
                    close()
                    expect(trigger).to_be_focused()
            page.goto(f"/c/{source}")
            expect(phase).to_have_text("Needs your input")
    finally:
        projects[source] = original
        if viewport:
            page.set_viewport_size(viewport)


def check_work_list_route(page, source, projects, fallback_id, output):
    earlier = projects[source][0]
    run = earlier["tasks"][0]["run"]
    latest = source_receipt(fallback_id, "2" * 40)
    latest.update(id="2" * 12, title="Newer invoice plan")
    latest["tasks"][0]["run"].update(id="3" * 12, title="Verify invoice tags")
    latest["tasks"][0]["run"]["pr"].update(number=43, url=PR_URL.rsplit("/", 1)[0] + "/43")
    projects[source].insert(0, latest)
    viewport = page.viewport_size
    bare = f"/c/{source}"
    target = f"{bare}?project={earlier['id']}&run={run['id']}"
    try:
        for width in (1540, 390):
            page.set_viewport_size({"width": width, "height": 900})
            page.goto(bare)
            cockpit = page.get_by_test_id("factory-chat-cockpit")
            activity = cockpit.get_by_label("Factory activity")
            expect(activity.get_by_text(latest["title"], exact=True)).to_be_visible()
            expect(page).to_have_url(re.compile(re.escape(bare) + "$"))
            listing = cockpit.locator("details")
            listing.locator("summary").press("Enter")
            listing.get_by_role("button", name=re.compile(earlier["title"])).press("Enter")
            panel = page.get_by_test_id("factory-chat-drawer" if width == 390 else "factory-chat-side-panel")
            expect(panel.get_by_text("Draft PR #42 · CI passed", exact=True)).to_be_visible()
            address = page.url
            page.reload()
            expect(panel.get_by_text("Draft PR #42 · CI passed", exact=True)).to_be_visible()
            assert address.endswith(target), address
            page.go_back()
            expect(page).to_have_url(re.compile(re.escape(bare) + "$"))
            expect(activity.get_by_text(latest["title"], exact=True)).to_be_visible()
            # Open the copied address as a new document; the source must pin the same run.
            page.goto(address)
            expect(panel.get_by_text("Draft PR #42 · CI passed", exact=True)).to_be_visible()
            expect(panel.get_by_text("Draft PR #43", exact=False)).to_have_count(0)
            expect(panel.locator(f'code[title="{run["candidate_sha"]}"]')).to_be_visible()
            page.screenshot(path=output / f"work-list-restored-{width}.png", animations="disabled")
    finally:
        projects[source].remove(latest)
        if viewport:
            page.set_viewport_size(viewport)


def check_source_targets(page, source, projects, fallback_id):
    project = projects[source][0]
    first = project["tasks"][0]["run"]
    sibling = source_receipt(fallback_id, "2" * 40)["tasks"][0]
    sibling["key"] = "sibling"
    sibling["run"].update(id="2" * 12, title="Verified sibling")
    other = source_receipt(fallback_id, "3" * 40)
    other.update(id="3" * 12, title="Other verified project")
    other["tasks"][0]["run"].update(id="4" * 12, title="Other verified run")
    project["tasks"].append(sibling)
    projects[source].append(other)
    cockpit = page.get_by_test_id("factory-chat-cockpit")
    panel = page.get_by_test_id("factory-chat-side-panel")
    try:
        for query, message in (
            (f"project={project['id']}&run={'0' * 12}", "Selected run unavailable"),
            (f"project={project['id']}&run={other['tasks'][0]['run']['id']}", "Selected run unavailable"),
            (f"project={project['id']}&run=", "Selected run unavailable"),
            (f"project={project['id']}&run=invalid", "Selected run unavailable"),
            (f"project={project['id']}&run={first['id']}&run={sibling['run']['id']}", "Selected run unavailable"),
            ("project=bad", "Selected project unavailable"),
            (f"project=&run={first['id']}", "Selected project unavailable"),
            (f"project={'0' * 12}", "Selected project unavailable"),
            (f"run={'0' * 12}", "Selected run unavailable"),
        ):
            page.goto(f"/c/{source}?{query}")
            expect(panel.get_by_text(message, exact=True)).to_be_visible()
            expect(panel.get_by_role("button", name="Open review", exact=True)).to_have_count(0)
            expect(panel.get_by_text("Independent checks passed", exact=False)).to_have_count(0)
            panel.get_by_role("button", name="Close Factory plan").click()
            expect(cockpit.get_by_text(message, exact=True)).to_be_visible()
            for label in ("Open review", "Discuss in chat", "Run details"):
                expect(cockpit.get_by_role("button", name=label, exact=True)).to_have_count(0)
            expect(cockpit.get_by_test_id("factory-chat-phase")).to_have_count(0)
            expect(cockpit.get_by_role("link", name="Open separate review chat")).to_have_count(0)

        for query, run in (
            (f"?project={project['id']}&run={first['id']}", first),
            (f"?run={other['tasks'][0]['run']['id']}", other["tasks"][0]["run"]),
            (f"?project={project['id']}", sibling["run"]),
            ("", sibling["run"]),
        ):
            page.goto(f"/c/{source}{query}")
            if query:
                expect(panel.get_by_role("heading", name=run["title"], exact=True).last).to_be_visible()
                panel.get_by_role("button", name="Close Factory plan").click()
            expect(cockpit.get_by_test_id("factory-chat-phase")).to_have_text(
                "Draft ready · Verified " + run["candidate_sha"][:12])
            expect(cockpit.get_by_role("button", name="Open review", exact=True)).to_be_visible()
            expect(cockpit.get_by_role("button", name="Discuss in chat", exact=True)).to_be_visible()
        # An older blocked run outranks a later verified draft in the compact default.
        first["state"] = "stale"
        page.goto(f"/c/{source}")
        expect(cockpit.get_by_test_id("factory-chat-phase")).to_have_text("Base changed")
        expect(cockpit.get_by_role("button", name="Open review", exact=True)).to_have_count(0)
        expect(cockpit.get_by_role("button", name="Discuss in chat", exact=True)).to_have_count(0)
        page.goto(f"/c/{source}?project={project['id']}&run={sibling['run']['id']}")
        panel.get_by_role("button", name="Close Factory plan").click()
        expect(cockpit.get_by_test_id("factory-chat-phase")).to_have_text(
            "Draft ready · Verified " + sibling["run"]["candidate_sha"][:12])
        expect(cockpit.get_by_role("button", name="Open review", exact=True)).to_be_visible()
    finally:
        first["state"] = "draft"
        project["tasks"].remove(sibling)
        projects[source].remove(other)


def wait_host(client, process):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and process.poll() is None:
        result = client.get("/v1/hosts")
        result.raise_for_status()
        for entry in result.json()["hosts"]:
            if entry.get("online", False) or entry.get("status") == "online":
                return entry["host_id"]
        time.sleep(0.2)
    raise AssertionError("The fixture host did not connect to Omnigent")


def installed_assets(python):
    inspect = (
        "from pathlib import Path\n"
        "from sysconfig import get_path\n"
        "import omnigent\n"
        "package = Path(get_path('purelib')) / 'omnigent'\n"
        "if not omnigent.__file__ or Path(omnigent.__file__).resolve() != package.resolve() / '__init__.py':\n"
        "    raise SystemExit('Install Omnigent as a wheel before using --installed-host')\n"
        "print(package / 'server/static/web-ui')\n"
    )
    return Path(subprocess.check_output([str(python), "-I", "-c", inspect], text=True).strip())


def smoke(checkout, output, *, installed_host=False, factory_release=None, cockpit_only=False):
    if factory_release is None:
        omnigent_revision = subprocess.check_output(
            ["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True,
        ).strip()
    else:
        if not installed_host:
            raise ValueError("A packaged release requires the installed-host smoke mode")
        manifest = json.loads((checkout / "manifest.json").read_text())
        omnigent_revision = (checkout / "factory/deploy/release/omnigent.ref").read_text().strip()
        if (manifest["schema"] != 1 or not re.fullmatch(r"[0-9a-f]{40}", factory_release)
                or manifest["factory_commit"] != factory_release or not re.fullmatch(r"[0-9a-f]{40}", omnigent_revision)
                or manifest["omnigent_commit"] != omnigent_revision):
            raise ValueError("The installed smoke manifest does not match the exact Factory and Omnigent release")
    omni_python = checkout / ".venv/bin/python"
    if not omni_python.is_file():
        raise ValueError("Prepare the patched Omnigent Python environment")
    python_args = [str(omni_python), "-I"] if installed_host else [str(omni_python)]
    assets = installed_assets(omni_python) if installed_host else checkout / "omnigent/server/static/web-ui"
    if not (assets / "index.html").is_file():
        raise ValueError("Prepare the patched Omnigent environment and frontend")
    output.mkdir(parents=True, exist_ok=True)
    sys.path[:0] = [str(ROOT), str(ROOT / "integrations/omnigent/src")]
    from factory.omnigent_runner import OmnigentRunner

    origin = f"http://127.0.0.1:{free_port()}"
    owner = "factory-review-smoke"
    password = secrets.token_urlsafe(32)
    factory_password = secrets.token_urlsafe(32)
    with (
        tempfile.TemporaryDirectory(prefix="factory-native-pr-") as directory,
        factory_fixture(owner, factory_password) as (factory_origin, projects),
    ):
        data = Path(directory)
        work = data / "review-workspace"
        work.mkdir()
        subprocess.run(["git", "init", "--quiet", "-b", "main", str(work)], check=True)
        fake_bin = data / "bin"
        fake_bin.mkdir()
        gh = fake_bin / "gh"
        gh.write_text(f"#!{sys.executable}\n" + GH_SOURCE)
        gh.chmod(0o700)
        env = {
            **os.environ,
            "OMNIGENT_AUTH_PROVIDER": "accounts",
            "OMNIGENT_ACCOUNTS_COOKIE_SECRET": secrets.token_hex(32),
            "OMNIGENT_ACCOUNTS_BASE_URL": origin,
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME": owner,
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD": password,
            "OMNIGENT_ADMIN_CREDENTIALS_PATH": str(data / "admin-creds"),
            "OMNIGENT_CONFIG_HOME": str(data / "config"),
            "OMNIGENT_DATA_DIR": str(data / "server"),
            "OMNIGENT_WEB_UI_DIST": str(assets),
            "OMNIGENT_FACTORY_OWNER": owner,
            "OMNIGENT_FACTORY_PUBLIC_ORIGIN": origin,
            "OMNIGENT_FACTORY_API_ORIGIN": factory_origin,
            "OMNIGENT_FACTORY_API_USER": "factory",
            "OMNIGENT_FACTORY_API_PASSWORD": factory_password,
            "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"],
        }
        for key in ("OMNIGENT_OIDC_ISSUER", "GH_TOKEN", "GITHUB_TOKEN",
                    "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
            env.pop(key, None)
        if installed_host:
            env.pop("PYTHONPATH", None)
        else:
            env["PYTHONPATH"] = os.pathsep.join((str(checkout), str(ROOT / "integrations/omnigent/native/src")))
        fixture_only = "from omnigent.onboarding import ambient; ambient._ollama_reachable = lambda: False; "
        server_code = fixture_only + "import runpy; runpy.run_module('omnigent.cli', run_name='__main__')"
        command = [*python_args, "-c", server_code, "server", "--host", "127.0.0.1",
                   "--port", origin.rsplit(":", 1)[1], "--database-uri", f"sqlite:///{data / 'chat.db'}",
                   "--artifact-location", str(data / "artifacts"), "--no-open"]
        with contextlib.ExitStack() as stack:
            server = stack.enter_context(service(
                command, cwd=work if installed_host else checkout, env=env, log=output / "review-server.log",
            ))
            readiness(origin + "/health", server)
            client = stack.enter_context(httpx.Client(base_url=origin, trust_env=False, timeout=20))
            login = client.post("/auth/login", json={"username": owner, "password": password})
            assert login.is_success, f"Login returned {login.status_code}"
            if cockpit_only:
                agent_id = client.get("/v1/agents").json()["data"][0]["id"]

                def create_cockpit_chat(title, **fields):
                    created = client.post("/v1/sessions", headers={"Origin": origin}, json={
                        "agent_id": agent_id, "title": title, **fields,
                    })
                    assert created.is_success, created.status_code
                    return created.json()["id"]

                with sync_playwright() as playwright:
                    with playwright.chromium.launch(executable_path=os.environ.get("FACTORY_CHROMIUM"),
                                                    args=["--no-sandbox"]) as browser:
                        context = browser.new_context(viewport={"width": 1500, "height": 1000}, base_url=origin)
                        login = context.request.post("/auth/login", data={"username": owner, "password": password})
                        assert login.ok, login.status
                        check_workspace_cockpit(browser, context, origin, create_cockpit_chat, projects, output)
                return
            token = login.json()["token"]
            host_env = {**env, "OMNIGENT_DATA_DIR": str(data / "host"), "OMNIGENT_CONFIG_HOME": str(data / "host-config"),
                        "FACTORY_SMOKE_ACTOR": owner, "FACTORY_SMOKE_TOKEN": token, "FACTORY_SMOKE_URL": origin}
            host_code = (fixture_only +
                "from omnigent.cli_auth import store_token\n"
                "from omnigent.host.connect import run_host_process\n"
                "import os, time\n"
                "url = os.environ['FACTORY_SMOKE_URL']\n"
                "store_token(url, os.environ.pop('FACTORY_SMOKE_TOKEN'), os.environ['FACTORY_SMOKE_ACTOR'], time.time()+600)\n"
                "run_host_process(url)\n"
            )
            host = stack.enter_context(service(
                [*python_args, "-c", host_code], cwd=work, env=host_env, log=output / "review-host.log"
            ))
            host_id = wait_host(client, host)
            agents = client.get("/v1/agents").json()["data"]
            agent_id = next((agent["id"] for agent in agents if agent["name"] == "polly"), agents[0]["id"])

            def create_chat(title, **fields):
                created = client.post("/v1/sessions", headers={"Origin": origin}, json={
                    "agent_id": agent_id, "title": title, "host_type": "external",
                    "host_id": host_id, "workspace": str(work), **fields,
                })
                assert created.is_success, f"Review session create returned {created.status_code}"
                return created.json()["id"]

            session_id = create_chat("Factory native PR review")
            source_id = create_chat("Original Factory planning chat")
            stale_id = create_chat("Original control with stale PR evidence")
            observed_source = create_chat("Factory draft with changing forge state")
            projects[observed_source] = [source_receipt(session_id)]
            projects[source_id] = [source_receipt(session_id)]
            projects[stale_id] = [source_receipt(session_id, "e" * 40)]
            spool = data / "spool"
            spool.mkdir(mode=0o700)
            live = SimpleNamespace(repository=REPOSITORY, timeout=30, repo_path=data / "factory/repo", docker=["docker"])
            with patch.dict(os.environ, {"FACTORY_OMNIGENT_API_TOKEN": token}):
                runner = OmnigentRunner({
                    "url": origin, "ui_url": "https://fixture.invalid", "review_session_id": session_id,
                    "agent_id": agent_id, "spool": str(spool),
                }, live, client_factory=lambda **_: None)
                receipt = runner.attach_pr(PR_URL)
            assert receipt["review_session_id"] == session_id
            prs = client.get(f"/v1/sessions/{session_id}/pull-requests")
            assert prs.is_success and any(item["url"] == PR_URL for item in prs.json()["data"])
            threads = client.get(f"/v1/sessions/{session_id}/resources/github/review-threads",
                                 params={"pr_url": PR_URL})
            assert threads.is_success and threads.json()["data"] == [], f"Review threads returned {threads.status_code}"
            print("Factory attached a read-only fixture PR through an actual Omnigent host tunnel.", flush=True)

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=os.environ.get("FACTORY_CHROMIUM"), args=["--no-sandbox"])
                context = browser.new_context(viewport={"width": 1500, "height": 1000}, base_url=origin)
                try:
                    login = context.request.post("/auth/login", data={"username": owner, "password": password})
                    assert login.ok, f"Browser login returned {login.status}"
                    page = context.new_page()
                    page.goto(f"/c/{session_id}")
                    page.get_by_role("button", name="#42", exact=True).click(timeout=20_000)
                    expect(page.get_by_text(TITLE, exact=False).first).to_be_visible(timeout=25_000)
                    expect(page.get_by_text("Independent checks passed on the exact candidate.", exact=True)).to_be_visible()
                    page.screenshot(path=output / "omnigent-native-pr-review.png")
                    page.get_by_label("Pull request", exact=True).get_by_role("tab", name="Changes", exact=True).click()
                    expect(page.get_by_text("orders.py", exact=True).first).to_be_visible(timeout=20_000)
                    expect(page.get_by_text("return 0", exact=True)).to_be_visible()
                    page.screenshot(path=output / "omnigent-native-pr-changes.png")

                    check_source_errors(context, observed_source)
                    check_pr_observations(page, observed_source, projects[observed_source][0], PR_URL, HEAD_SHA, BASE_SHA, source_id)
                    check_pinned_run_on_poll(page, source_id, projects)
                    check_source_targets(page, source_id, projects, session_id)

                    # The latest observation governs, including when an older green record
                    # already exists for the current pair and only the base has changed.
                    run = projects[source_id][0]["tasks"][0]["run"]
                    exact = run["events"][0]
                    run["pr"].update(ci_required=True, ci_checks=[
                        {"name": "Fixture orders check", "app_id": 123, "run_id": 456, "state": "passed"},
                    ])
                    old_base = {**exact, "data": {**exact["data"], "base_sha": "9" * 40}}
                    run["events"] = [exact, old_base]
                    page.goto(f"/c/{source_id}")
                    activity = page.locator('[aria-label="Factory activity"]')
                    expect(activity.get_by_test_id("factory-chat-phase")).to_have_text("Draft ready")
                    expect(activity.get_by_role("button", name="Discuss in chat", exact=True)).to_have_count(0)
                    expect(activity.get_by_role("button", name="Open review", exact=True)).to_have_count(0)
                    expect(activity.get_by_role("link", name="Open separate review chat")).to_have_count(0)
                    activity.get_by_role("button", name="Run details", exact=True).click()
                    details = page.get_by_test_id("factory-chat-side-panel")
                    expect(details.get_by_text("Independent checks passed", exact=False)).to_have_count(0)
                    expect(details.get_by_role("button", name="Open review", exact=True)).to_have_count(0)
                    run["events"].append({**exact, "data": {**exact["data"], "passed": False}})
                    page.reload()
                    expect(activity.get_by_test_id("factory-chat-phase")).to_have_text("Draft ready")
                    expect(activity.get_by_role("button", name="Discuss in chat", exact=True)).to_have_count(0)
                    run["events"].append(exact)
                    page.reload()
                    expect(activity.get_by_role("button", name="Discuss in chat", exact=True)).to_be_visible()

                    # A green local receipt cannot authorize handoff without its approved remote checks.
                    checks = run["pr"].pop("ci_checks")
                    page.reload()
                    expect(activity.get_by_test_id("factory-chat-phase")).to_have_text("Draft ready")
                    for label in ("Open review", "Discuss in chat"):
                        expect(activity.get_by_role("button", name=label, exact=True)).to_have_count(0)
                    run["pr"]["ci_checks"] = checks

                    # A fresh chat also sees branch movement already recorded by Factory,
                    # without requiring the operator to open a native GitHub tab first.
                    pr = run["pr"]
                    # Both optional and required CI can still report green for the stored old identity.
                    for moved in ({"commit": "8" * 40}, {"base_sha": "9" * 40}):
                        for required in (False, True):
                            run["pr"] = {**pr, **moved, "ci_required": required}
                            page.reload()
                            expect(activity.get_by_test_id("factory-chat-phase")).to_have_text(
                                "PR changed after verification"
                            )
                            for label in ("Open review", "Discuss in chat"):
                                expect(activity.get_by_role("button", name=label, exact=True)).to_have_count(0)
                            expect(activity.get_by_role("link", name="Open separate review chat")).to_have_count(0)
                            activity.get_by_role("button", name="Run details", exact=True).click()
                            expect(details.get_by_text("Independent checks passed", exact=False)).to_have_count(0)
                            expect(details.get_by_role("button", name="Open review", exact=True)).to_have_count(0)
                    run["pr"] = pr

                    # The preconfigured review chat must not preempt the source
                    # chat's owner-authenticated native review.
                    page.goto(f"/c/{source_id}")
                    activity = page.locator('[aria-label="Factory activity"]')
                    expect(activity.get_by_text("Draft ready · Verified " + HEAD_SHA[:12])).to_be_visible()
                    activity.get_by_role("button", name="Run details", exact=True).click()
                    details = page.get_by_test_id("factory-chat-side-panel")
                    expect(details.get_by_text("Draft PR #42 · CI passed · Fixture orders check (passed)", exact=True)).to_be_visible()
                    details.get_by_role("button", name="Close Factory plan").click()
                    expect(activity.get_by_role("link", name="Open separate review chat")).to_have_count(0)
                    activity.get_by_role("button", name="Open review", exact=True).click()
                    expect(page.get_by_role("tablist", name="Pull request", exact=True)).to_be_visible(timeout=25_000)
                    expect(page.get_by_role("link", name=f"{TITLE} #42", exact=True)).to_be_visible()
                    expect(page.get_by_role("button", name="1 passed", exact=True)).to_be_visible()
                    expect(page).to_have_url(re.compile(rf"/c/{source_id}(?:\?|$)"))
                    info = client.get(f"/v1/sessions/{source_id}/resources/github", params={"pr_url": PR_URL})
                    assert info.is_success, info.status_code
                    native_pr = info.json()["pr"]
                    assert native_pr["head_sha"] == HEAD_SHA and native_pr["base_sha"] == BASE_SHA
                    assert native_pr["checks"]["passing"] == 1
                    page.screenshot(path=output / "omnigent-source-chat-draft.png")

                    phone = browser.new_context(
                        base_url=origin, storage_state=context.storage_state(),
                        viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True,
                    )
                    try:
                        mobile = phone.new_page()
                        mobile.goto(f"/c/{source_id}")
                        mobile.locator('[aria-label="Factory activity"]').get_by_role(
                            "button", name="Open review", exact=True,
                        ).click()
                        expect(mobile.get_by_role("tablist", name="Pull request", exact=True)).to_be_visible(
                            timeout=25_000,
                        )
                        expect(mobile.get_by_role("link", name=f"{TITLE} #42", exact=True)).to_be_visible()
                        expect(mobile.get_by_role("button", name="1 passed", exact=True)).to_be_visible()
                        expect(mobile).to_have_url(re.compile(rf"/c/{source_id}(?:\?|$)"))
                        mobile.screenshot(path=output / "omnigent-source-chat-draft-mobile.png",
                                          animations="disabled")
                    finally:
                        phone.close()

                    # A PR's existing scoped URL is insufficient after its head moves.
                    page.goto(f"/c/{stale_id}")
                    activity.get_by_role("button", name="Open review", exact=True).click()
                    expect(activity.get_by_role("alert")).to_have_text(
                        "The pull request changed. Refresh CI to review current evidence.",
                        timeout=25_000,
                    )
                    expect(activity.get_by_role("link", name="Open separate review chat")).to_have_count(0)
                    expect(page).to_have_url(re.compile(rf"/c/{stale_id}(?:\?|$)"))
                    work_source = create_chat("Choose a draft from the source work list")
                    projects[work_source] = [source_receipt(session_id)]
                    check_work_list_route(page, work_source, projects, session_id, output)
                    check_workspace_cockpit(browser, context, origin, create_chat, projects, output)
                finally:
                    browser.close()
            (output / "same-chat-native-pr-review.json").write_text(json.dumps({
                "environment": "Codex Cloud fixture",
                "host_installation": "wheel" if installed_host else "checkout",
                "omnigent": omnigent_revision,
                "forge": "Read-only fake GitHub CLI, PR #42",
                "live_github": False,
                "assertions": {
                    "operator_configured_fallback_was_separate": True,
                    "factory_run_and_ci_visible_in_original_chat": True,
                    "owner_opened_native_pr_without_leaving_original_chat": True,
                    "mobile_drawer_opened_pr_without_leaving_original_chat": True,
                    "native_head_and_base_match_verified_candidate": True,
                    "connected_native_host_reported_one_passing_check": True,
                    "changed_head_refused_without_redirect_to_fallback": True,
                },
                "fixture_candidate": HEAD_SHA,
                "fixture_base": BASE_SHA,
            }, indent=2) + "\n", encoding="utf-8")
            print("Omnigent opened the verified draft in the original chat and refused the changed head.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--installed-host", action="store_true", help="run against the installed host and browser assets")
    parser.add_argument("--factory-release", help="expected Factory SHA for an installed release with its manifest")
    parser.add_argument("--cockpit-only", action="store_true", help="run the workspace Cockpit browser check")
    parser.add_argument("--output", type=Path, default=Path("/tmp/factory-native-pr-smoke"))
    args = parser.parse_args()
    smoke(args.checkout.resolve(), args.output.resolve(), installed_host=args.installed_host,
          factory_release=args.factory_release, cockpit_only=args.cockpit_only)
