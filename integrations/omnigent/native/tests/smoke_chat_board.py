"""Exercise the native board, approval boundary, evidence thread, and pinned scan."""
import argparse
import contextlib
import os
import re
import secrets
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from factory.gitops import git
from smoke_chat_factory import chat, receipt, screenshot, settled_mobile_drawer
from smoke_real_omnigent import FACTORY_ROOT, free_port, readiness, service


def smoke(checkout, output):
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

            board.get_by_role("button", name="Investigate", exact=True).click()
            expect(board.get_by_label("Pinned commit")).to_have_value(pinned)
            board.get_by_label("Repository paths").fill("., src")
            board.get_by_role("button", name="Start investigation").click()
            report = board.get_by_label("Investigations").locator("summary").filter(
                has_text=re.compile(r"Complete.+1 findings"))
            report.click(timeout=15_000)
            expect(board.get_by_text("src/quality.py:1", exact=True)).to_be_visible()
            board.get_by_role("button", name="Approve as task").click()
            expect(thread.get_by_role("heading", name="Review an explicit TODO comment")).to_be_visible()
            expect(board.get_by_role("button", name="Open task")).to_be_visible()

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
            phone.goto(f"/extensions/jomak.factory-board/home?chat={source}")
            row = phone.get_by_role("button", name=re.compile(r"Fix empty order totals.*Complete"))
            row.focus()
            row.press("Enter")
            task_dialog = phone.get_by_role("dialog", name="Task detail")
            expect(task_dialog.get_by_role("heading", name="Fix empty order totals")).to_be_visible()
            close = task_dialog.get_by_role("button", name="Close", exact=True)
            expect(close).to_be_focused()
            phone.keyboard.press("Shift+Tab")
            assert task_dialog.evaluate("panel => panel.contains(document.activeElement)")
            phone.keyboard.press("Tab")
            expect(close).to_be_focused()
            phone.keyboard.press("Escape")
            expect(task_dialog).to_have_count(0)
            expect(row).to_be_focused()
            browser.close()
    print("Verified actual Omnigent board, approval, exact candidate handoffs, pinned scan, and phone layout.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--output", type=Path, default=Path("/tmp/factory-chat-board"))
    args = parser.parse_args()
    smoke(args.checkout.resolve(), args.output.resolve())
