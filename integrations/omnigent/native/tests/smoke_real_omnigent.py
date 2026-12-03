"""Smoke the compiled Omnigent app with a disposable, authenticated Factory demo."""
import argparse
import contextlib
import os
import re
import secrets
import signal
import socket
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
    stage_token = secrets.token_urlsafe(28)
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
            "FACTORY_STAGE_TOKEN": stage_token,
            "FACTORY_DATA": str(root / "factory"),
        }
        factory_env.pop("FACTORY_CONFIG", None)
        omni_env = {
            **os.environ,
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
                    page = context.new_page()
                    page.goto("/")
                    nav = page.get_by_role("link", name="Factory board", exact=True)
                    expect(nav).to_be_visible(timeout=20_000)
                    nav.click()
                    expect(page).to_have_url(base + "/extensions/jomak.factory-board/home")
                    frame = page.frame_locator('iframe[title="Factory board"]')
                    expect(frame.get_by_role("heading", name="Factory cockpit")).to_be_visible(timeout=20_000)
                    expect(frame.get_by_text("Connected", exact=True)).to_be_visible()
                    page.screenshot(path=output / "omnigent-factory-board.png")
                    frame.get_by_role("button", name="Load demo project").click()
                    expect(frame.get_by_role("heading", name="Order processing improvements", level=1)).to_be_visible()
                    expect(page).to_have_url(re.compile(r"[?&]project=[0-9a-f]{12}"))
                    frame.get_by_role("button", name="Review and approve").click()
                    frame.get_by_role("button", name="Approve and start").click()
                    frame.get_by_role("button", name="Handle empty order totals").click()
                    drawer = frame.locator("#inspector")
                    expect(drawer.get_by_role("heading", name="Simulated draft PR", exact=False)).to_be_visible(timeout=30_000)
                    expect(drawer.get_by_text("Reviewer challenge", exact=True)).to_have_count(2)
                    expect(drawer.get_by_text("2/2 checks passed", exact=True)).to_be_visible()
                    page.screenshot(path=output / "omnigent-factory-evidence.png")
                    drawer.get_by_role("button", name="Close", exact=True).click()
                    frame.get_by_role("button", name="Replay lab", exact=True).click()
                    frame.get_by_role("button", name="Run demo replay").click()
                    expect(frame.get_by_role("heading", name="Proposed · 2/2 passed")).to_be_visible()
                    frame.get_by_role("button", name="Draft improvement plan").click()
                    expect(frame.get_by_role("heading", name="Preserve the verified improvement", level=1)).to_be_visible()
                    frame.get_by_role("button", name="Health", exact=True).click()
                    expect(frame.get_by_role("heading", name="Worker", exact=True)).to_be_visible()
                    agents = context.request.get("/v1/agents")
                    assert agents.ok and agents.json()["data"], "No registered Omnigent agents"
                    source = context.request.post("/v1/sessions", headers={"Origin": base}, data={
                        "agent_id": agents.json()["data"][0]["id"], "title": "Factory smoke planning session",
                    })
                    assert source.ok, f"Native planning session create returned {source.status}"
                    session_id = source.json()["id"]
                    with httpx.Client(trust_env=False) as local:
                        staged = local.post(factory_url + "/api/stage", headers={
                            "Authorization": f"Bearer {stage_token}",
                        }, json={
                            "mode": "plan", "title": "Native planning handoff",
                            "goal": "Verify the board deep link and return to the source chat",
                            "source_session": session_id,
                        })
                        staged.raise_for_status()
                    page.goto(f"/extensions/jomak.factory-board/home?project={staged.json()['id']}")
                    expect(frame.get_by_role("heading", name="Native planning handoff", level=1)).to_be_visible()
                    frame.get_by_role("button", name="Approve revision", exact=True).click()
                    frame.locator("#dialog").get_by_role("button", name="Approve revision", exact=True).click()
                    expect(frame.locator("#dialog")).not_to_be_visible()
                    headers = {"Origin": base, "X-Omnigent-Factory-Board": "1"}
                    state = context.request.post("/v1/extensions/factory-board", headers=headers, data={
                        "operation": "state",
                    })
                    plan = next(item for item in state.json()["projects"] if item["id"] == staged.json()["id"])
                    assert plan["approved_revision"] == 1 and all(task["run"] is None for task in plan["tasks"])
                    frame.get_by_role("button", name="Open source session").click()
                    expect(page).to_have_url(re.compile(rf"/c/{re.escape(session_id)}(?:\?|$)"))

                    nav.click()
                    frame.get_by_role("button", name="New project", exact=True).first.click()
                    form = frame.locator("#dialog")
                    form.get_by_label("Mode", exact=True).select_option("pr")
                    form.get_by_label("Allow stacked draft PRs", exact=False).check()
                    form.get_by_label("Project name", exact=True).fill("Native stacked PR run")
                    form.get_by_label("Goal", exact=True).fill("Verify independent evidence across stacked draft PRs.")
                    form.get_by_label("Project name", exact=True).press("Enter")
                    expect(frame.get_by_role("heading", name="Native stacked PR run", level=1)).to_be_visible()
                    frame.get_by_role("button", name="Review and approve").click()
                    frame.get_by_role("button", name="Approve and start").click()
                    frame.get_by_role("button", name="Ignore case in order tags").click(timeout=20_000)
                    expect(drawer.get_by_role("heading", name="Simulated draft PR", exact=False)).to_be_visible(timeout=30_000)
                    state = context.request.post("/v1/extensions/factory-board", headers=headers, data={
                        "operation": "state",
                    })
                    project = next(item for item in state.json()["projects"] if item["title"] == "Native stacked PR run")
                    parent, child = (task["run"] for task in project["tasks"])
                    assert child["pr"]["base"] == parent["pr"]["head"]
                    assert child["base_sha"] == parent["candidate_sha"]
                    print("Actual Omnigent native board passed Plan-only, stacked PR and Auto workflows, plus review, replay, Health and source chat.")
                finally:
                    browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--output", type=Path, default=Path("/tmp/omnigent-factory-smoke"))
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    smoke(args.checkout.resolve(), args.output.resolve(), args.port)
