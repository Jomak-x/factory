"""Smoke the compiled Omnigent app with a disposable, authenticated Factory demo."""
import argparse
import contextlib
import os
import re
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from playwright.sync_api import expect, sync_playwright

FACTORY_ROOT = Path(__file__).resolve().parents[4]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.contextmanager
def service(args, *, cwd, env, log):
    with log.open("w") as handle:
        process = subprocess.Popen(args, cwd=cwd, env=env, stdout=handle, stderr=subprocess.STDOUT)
        try:
            yield process
        except Exception:
            print(f"Service failed. Inspect {log}", file=sys.stderr)
            raise
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def readiness(url, proc, timeout=45):
    deadline = time.monotonic() + timeout
    with httpx.Client(trust_env=False, timeout=2.0) as client:
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                if client.get(url).status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.2)
    raise AssertionError(f"Server did not become ready at {url}")


def smoke(checkout, output, port):
    omni_python = checkout / ".venv/bin/python"
    web_dist = checkout / "omnigent/server/static/web-ui"
    if not omni_python.is_file() or not (web_dist / "index.html").is_file():
        raise ValueError("Prepare the patched Omnigent Python environment and frontend build")
    demo_port = free_port()
    omni_port = port or free_port()
    base = f"http://127.0.0.1:{omni_port}"
    factory_url = f"http://127.0.0.1:{demo_port}"
    owner = "factory-smoke"
    factory_password = secrets.token_urlsafe(28)
    login_password = secrets.token_urlsafe(28)
    output.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="omnigent-factory-smoke-") as tmp:
        root = Path(tmp)
        home = root / "omni-home"
        home.mkdir()
        data = home / "data"
        data.mkdir()
        factory_env = {
            **os.environ,
            "FACTORY_PASSWORD": factory_password,
            "FACTORY_DATA": str(root / "factory"),
            "FACTORY_CONFIG": str(FACTORY_ROOT / "profiles.example.json"),
        }
        omni_env = {
            **os.environ,
            "PYTHONPATH": str(FACTORY_ROOT / "integrations/omnigent/native/src"),
            "OMNIGENT_AUTH_PROVIDER": "accounts",
            "OMNIGENT_ACCOUNTS_COOKIE_SECRET": secrets.token_hex(32),
            "OMNIGENT_ACCOUNTS_BASE_URL": base,
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME": owner,
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD": login_password,
            "OMNIGENT_ADMIN_CREDENTIALS_PATH": str(home / "admin-creds"),
            "OMNIGENT_CONFIG_HOME": str(home / "config"),
            "OMNIGENT_DATA_DIR": str(data),
            "OMNIGENT_WEB_UI_DIST": str(web_dist),
            "OMNIGENT_FACTORY_OWNER": owner,
            "OMNIGENT_FACTORY_PUBLIC_ORIGIN": base,
            "OMNIGENT_FACTORY_API_ORIGIN": factory_url,
            "OMNIGENT_FACTORY_API_USER": "factory",
            "OMNIGENT_FACTORY_API_PASSWORD": factory_password,
        }
        omni_env.pop("OMNIGENT_OIDC_ISSUER", None)
        factory_command = [
            sys.executable, "-m", "uvicorn", "factory.app:app", "--host", "127.0.0.1", "--port", str(demo_port)
        ]
        omni_command = [
            str(omni_python), "-m", "omnigent.cli", "server", "--host", "127.0.0.1", "--port", str(omni_port),
            "--database-uri", f"sqlite:///{data / 'chat.db'}", "--artifact-location", str(data / "artifacts"),
            "--no-open",
        ]
        with contextlib.ExitStack() as stack:
            demo = stack.enter_context(service(factory_command, cwd=FACTORY_ROOT, env=factory_env,
                                              log=output / "factory-smoke.log"))
            readiness(factory_url + "/healthz", demo)
            omni = stack.enter_context(service(omni_command, cwd=checkout, env=omni_env,
                                              log=output / "omnigent-smoke.log"))
            readiness(base + "/health", omni)

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    executable_path=os.environ.get("FACTORY_CHROMIUM"),
                    args=["--no-sandbox"],
                )
                context = browser.new_context(viewport={"width": 1540, "height": 1050}, base_url=base)
                try:
                    response = context.request.post("/auth/login", data={"username": owner, "password": login_password})
                    assert response.ok, f"Omnigent login returned {response.status}"
                    catalog_reply = context.request.get("/v1/extensions")
                    assert catalog_reply.ok, f"Extension catalog returned {catalog_reply.status}"
                    ids = [entry["id"] for entry in catalog_reply.json()["data"] if entry["status"] == "enabled"]
                    assert "jomak.factory-board" in ids, "Factory board not enabled in the actual extension catalog"
                    project = context.request.post("/v1/projects", headers={"Origin": base},
                                                   data={"name": "Orders"})
                    assert project.ok, project.status
                    project_id = project.json()["id"]
                    page = context.new_page()
                    page.goto("/")
                    nav = page.get_by_role("link", name="Factory board", exact=True)
                    expect(nav).to_be_visible(timeout=20_000)
                    nav.click()
                    expect(page.get_by_test_id("factory-board-surface")).to_be_visible()
                    page.get_by_role("link", name="Policies", exact=True).click()
                    expect(page).to_have_url(base + "/extensions/jomak.factory-board/policies")
                    policies = page.get_by_test_id("factory-native-policies")
                    expect(policies.get_by_role("heading", name="Send off policies")).to_be_visible()
                    expect(page.locator('iframe[title="Policies"]')).to_have_count(0)

                    expect(policies.get_by_text("Factory checks UI changes with Unslop", exact=False)).to_be_visible()
                    expect(policies.get_by_role("heading", name=re.compile("change rules|by change type", re.I))).to_have_count(0)
                    def select(label, option):
                        policies.get_by_role("combobox", name=label, exact=True).click()
                        page.get_by_role("option", name=option, exact=True).click()

                    policies.get_by_role("checkbox", name="Dependency planning", exact=True).check()
                    evidence = policies.get_by_role("checkbox", name="Evidence first", exact=True)
                    evidence.check()
                    expect(policies.get_by_text("put prerequisites first", exact=False)).to_be_visible()
                    policies.get_by_role("button", name="Add skill", exact=True).click()
                    skill = page.get_by_role("dialog", name="Add skill")
                    skill.locator('input[type="file"]').set_input_files({
                        "name": "SKILL.md", "mimeType": "text/markdown",
                        "buffer": (b"---\nname: ui-review\ndescription: Review layout and interaction changes.\n---\n\n"
                                   b"Review layout, labels, and keyboard focus in the changed view.\n"),
                    })
                    expect(skill.get_by_label("Skill name")).to_have_value("UI review")
                    expect(skill.get_by_label("What it does")).to_have_value("Review layout and interaction changes.")
                    skill.get_by_role("checkbox", name="Review", exact=False).check()
                    skill.get_by_role("button", name="Add skill", exact=True).click()
                    expect(skill).not_to_be_visible()
                    added_skill = policies.get_by_role("checkbox", name="UI review", exact=True)
                    expect(added_skill).to_be_checked()
                    added_skill.uncheck()
                    select("Time limit", "Set a limit")
                    policies.get_by_label("Time limit (minutes)").fill("45")
                    select("Task limit", "Unlimited")
                    policies.get_by_role("button", name="Save policy").click()
                    expect(policies.get_by_text("Policy saved", exact=True)).to_be_visible()

                    select("Apply to", "Orders")
                    expect(policies.get_by_role("combobox", name="Task limit")).to_contain_text("Inherit · Unlimited")
                    expect(policies.get_by_role("combobox", name="Time limit")).to_contain_text("Inherit · 45 minutes")
                    evidence.uncheck()
                    expect(policies.get_by_text("Custom selection for this project", exact=True)).to_be_visible()
                    policies.get_by_role("button", name="Use global selection").click()
                    expect(evidence).to_be_checked()
                    policies.get_by_role("button", name="Edit Evidence first").click()
                    editor = page.get_by_role("dialog", name="Edit Evidence first")
                    instructions = editor.get_by_label("Instructions")
                    expect(instructions).to_have_value(re.compile(r"Tie each claim to the approved task"))
                    editor.get_by_label("What it does").fill("Show the failing test and report how it passed after the fix.")
                    instructions.fill("Record one failing check and its passing result after the fix.")
                    page.screenshot(path=output / "omnigent-edit-skill.png", animations="disabled")
                    editor.get_by_role("button", name="Save version").click()
                    expect(editor).not_to_be_visible()
                    expect(evidence).to_be_checked()
                    expect(policies.get_by_text("Show the failing test", exact=False)).to_be_visible()
                    select("Open draft PR", "Ask me first")
                    select("Merge PR", "Ask me in Factory")
                    policies.get_by_role("button", name="Save policy").click()
                    expect(policies.get_by_text("Policy saved", exact=True)).to_be_visible()
                    page.reload()
                    select("Apply to", "Orders")
                    expect(policies.get_by_role("combobox", name="Open draft PR")).to_contain_text("Ask me first")
                    expect(policies.get_by_role("combobox", name="Merge PR")).to_contain_text("Ask me in Factory")
                    expect(policies.get_by_role("checkbox", name="Evidence first", exact=False)).to_be_checked()
                    expect(policies.get_by_text("Show the failing test", exact=False)).to_be_visible()
                    policies.get_by_role("button", name="Edit Evidence first").click()
                    editor.get_by_role("combobox", name="Skill version").click()
                    page.get_by_role("option", name="Original", exact=True).click()
                    expect(instructions).to_have_value(re.compile(r"Tie each claim to the approved task"))
                    editor.get_by_role("button", name="Use this version").click()
                    expect(policies.get_by_text("Reproduce the problem", exact=False)).to_be_visible()
                    expect(policies.get_by_role("button", name="Save policy")).to_be_enabled()
                    page.reload()
                    select("Apply to", "Orders")

                    agents = context.request.get("/v1/agents")
                    source = context.request.post("/v1/sessions", headers={"Origin": base}, data={
                        "agent_id": agents.json()["data"][0]["id"], "title": "Policy smoke", "project_id": project_id,
                        "labels": {"factory_chat_mode": "orbit"},
                    })
                    assert source.ok, source.status
                    session = source.json()["id"]
                    chat_url = f"/v1/extensions/factory-chat/{session}"
                    chat_headers = {"Origin": base, "X-Omnigent-Factory-Chat": "1"}
                    staged = context.request.post(f"/v1/extensions/factory-orbit/{session}/draft",
                        headers={"Origin": base, "X-Omnigent-Factory-Orbit": "1"}, data={
                            "plan": {"title": "Order totals", "goal": "Preserve valid totals", "tasks": [
                                {"key": "totals", "title": "Handle empty order totals",
                                 "description": "Return a valid total when an order has no items."},
                            ]},
                        })
                    assert staged.ok, staged.text()
                    state = context.request.post(chat_url, headers=chat_headers, data={"action": "state"})
                    assert state.ok, state.text()
                    plan = state.json()["projects"][0]
                    assert plan["id"] == staged.json()["id"]
                    snapshot = plan["policy_snapshot"]
                    assert snapshot["max_tasks"] is None and snapshot["max_minutes"] == 45
                    assert len(snapshot["skills"]) == 2 and snapshot["publish"] == snapshot["merge"] == "ask"

                    policies.get_by_role("heading", name="Send off policies").click()
                    page.set_viewport_size({"width": 1540, "height": 1180})
                    page.screenshot(path=output / "omnigent-factory-policies.png", animations="disabled")
                    for width in (390, 320):
                        page.set_viewport_size({"width": width, "height": 850})
                        assert policies.evaluate("(main) => main.scrollWidth <= main.clientWidth")

                    sent = context.request.post(chat_url, headers=chat_headers, data={
                        "action": "send", "project_id": plan["id"], "revision": plan["revision"],
                    })
                    assert sent.ok, sent.text()
                    original = sent.json()["projects"][0]["tasks"][0]["run"]
                    with contextlib.closing(sqlite3.connect(root / "factory/factory.sqlite3")) as database, database:
                        database.execute("UPDATE projects SET approved_at=0 WHERE id=?", (plan["id"],))
                    page.set_viewport_size({"width": 1540, "height": 1050})
                    page.goto(f"/c/{session}?project={plan['id']}")
                    timeout = page.get_by_role("region", name="Project time window")
                    expect(timeout.get_by_text("Time limit reached", exact=True)).to_be_visible()
                    expect(page.get_by_test_id("factory-orbit-cockpit").get_by_text("Waiting for more time", exact=False)).to_be_visible()
                    page.screenshot(path=output / "omnigent-factory-time-limit.png")
                    timeout.get_by_label("Extra minutes").fill("60")
                    timeout.get_by_role("button", name="Approve more time").click()
                    expect(timeout).not_to_be_visible()
                    current = context.request.post(chat_url, headers=chat_headers, data={"action": "state"}).json()["projects"][0]
                    assert current["max_minutes"] == 60 and current["policy_snapshot"]["max_minutes"] == 45
                    assert current["tasks"][0]["run"]["id"] == original["id"]
                    with httpx.Client(trust_env=False) as local:
                        assert local.get(factory_url + "/").status_code == 404
                        assert local.get(factory_url + "/assets/app.css").status_code == 404
                    print("Native Omnigent passed skill imports, version edits, direct selection, policy inheritance, Orbit renewal, and mobile checks.")
                finally:
                    browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--output", type=Path, default=Path("/tmp/omnigent-factory-smoke"))
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    smoke(args.checkout.resolve(), args.output.resolve(), args.port)
