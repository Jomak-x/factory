"""Optional upstream SDK and browser contract checks."""
import asyncio
import json
import os
import shutil
import sys
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from omnigent_factory_extension.session_smoke import SMOKE_TEXT, smoke
from omnigent_factory_extension.stage_mcp import StagedPlan, _approval_address

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src/omnigent_factory_extension"
TOKEN = "test-only-stage-token"


class StageStub(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/api/stage" or self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self.send_error(403)
            return
        self.server.request_body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        result = json.dumps({"id": "test-project", "revision": 2, "url": "/?project=test-project"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(result)))
        self.end_headers()
        self.wfile.write(result)

    def log_message(self, format, *args):
        pass


class StageTest(unittest.IsolatedAsyncioTestCase):
    async def test_native_board_approval_address_uses_operator_page(self):
        url = "https://factory.example"
        project = "09ab12cdef86"
        stage = StagedPlan(id=project, revision=1, url=f"/?project={project}")
        page = "https://omnigent.example/extensions/jomak.factory-board/home"
        with patch.dict(os.environ, {"FACTORY_APPROVAL_PAGE": page}):
            self.assertEqual(_approval_address(stage, url, urlsplit(url)), f"{page}?project={project}")
        with patch.dict(os.environ, {"FACTORY_APPROVAL_PAGE": "https://example.com/other"}):
            with self.assertRaises(ValueError):
                _approval_address(stage, url, urlsplit(url))

    async def test_mcp_only_stages_a_plan(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), StageStub) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            origin = f"http://127.0.0.1:{server.server_port}"
            try:
                async with stdio_client(
                    StdioServerParameters(
                        command=sys.executable,
                        args=["-m", "omnigent_factory_extension.stage_mcp"],
                        env={
                            "PYTHONPATH": str(ROOT / "src"),
                            "FACTORY_URL": origin,
                            "FACTORY_STAGE_TOKEN": TOKEN,
                            "NO_PROXY": "127.0.0.1",
                        },
                    )
                ) as (rx, tx), ClientSession(rx, tx) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    self.assertEqual([tool.name for tool in tools.tools], ["stage_factory_plan"])
                    result = await session.call_tool("stage_factory_plan", {
                        "title": "Sample plan", "goal": "Change an owned demo",
                        "mode": "auto", "source_session": "conv_example",
                        "tasks": [{"key": "fix", "title": "Fix the demo", "description": "Preserve totals"}],
                    })
                    self.assertFalse(result.isError, result.content)
                    self.assertEqual(result.structuredContent["state"], "planning")
                    self.assertEqual(result.structuredContent["revision"], 2)
                    self.assertEqual(result.structuredContent["url"], f"{origin}/?project=test-project")
                    self.assertEqual(server.request_body["source_session"], "conv_example")
                    self.assertEqual(server.request_body["mode"], "auto")
                    self.assertNotIn(TOKEN, json.dumps(server.request_body))
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()


class UpstreamTest(unittest.IsolatedAsyncioTestCase):
    async def test_session_smoke_sdk_wire_contract(self):
        try:
            import httpx
            from omnigent_client import OmnigentClient
        except ImportError:
            self.skipTest("Matching Omnigent SDK and server schema are unavailable")

        sequence = []
        async def transport(request):
            endpoint = request.method, request.url.path
            sequence.append(endpoint)
            if endpoint == ("POST", "/v1/sessions"):
                self.assertEqual(json.loads(request.content), {
                    "agent_id": "ag_test", "title": "Factory integration smoke",
                    "host_id": "host_test", "workspace": "/tmp/demo",
                })
                return httpx.Response(201, json={
                    "id": "conv_test", "agent_id": "ag_test", "created_at": 0, "status": "idle",
                })
            if endpoint == ("GET", "/v1/sessions/conv_test/stream"):
                frames = [
                    {"type": "session.status", "conversation_id": "conv_test", "status": "idle"},
                    {"type": "response.completed", "response": {
                        "id": "resp_test", "status": "completed", "model": "test", "created_at": 0,
                        "output": [{"type": "message", "content": [{
                            "type": "output_text", "text": "FACTORY_SESSION_READY",
                        }]}],
                    }},
                ]
                payload = "".join(
                    f"event: {frame['type']}\ndata: {json.dumps(frame)}\n\n"
                    for frame in frames
                )
                return httpx.Response(
                    200, headers={"Content-Type": "text/event-stream"}, text=payload
                )
            if endpoint == ("POST", "/v1/sessions/conv_test/events"):
                self.assertEqual(json.loads(request.content), {"type": "message", "data": {
                    "role": "user", "content": [{"type": "input_text", "text": SMOKE_TEXT}],
                }})
                return httpx.Response(202, json={"queued": False})
            self.fail(f"Unexpected request {endpoint}")

        args = SimpleNamespace(agent_id="ag_test", host_id="host_test", workspace="/tmp/demo", timeout=5)
        async with OmnigentClient("https://omnigent.example", transport=httpx.MockTransport(transport)) as client:
            result = await smoke(client, args, show=lambda _: None)
        self.assertEqual(result, "conv_test")
        self.assertEqual(sequence, [("POST", "/v1/sessions"), ("GET", "/v1/sessions/conv_test/stream"),
                                    ("POST", "/v1/sessions/conv_test/events")])

    async def test_official_manifest_conformance(self):
        try:
            from omnigent.extensions import check_extension_package
        except ImportError:
            self.skipTest("Upstream Omnigent is unavailable")
        from omnigent_factory_extension.plugin import get_manifest

        bundle = check_extension_package(get_manifest(), project_root=ROOT, package_root=PACKAGE)
        self.assertEqual(set(bundle.assets), {"extension.js", "extension.css"})


class BrowserTest(unittest.TestCase):
    def test_packaged_browser_bundle_uses_the_host_bridge(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright is unavailable")
        chromium = os.environ.get("FACTORY_CHROMIUM") or shutil.which("chromium")
        if not chromium:
            self.skipTest("System Chromium is unavailable")
        js = (PACKAGE / "dist" / "extension.js").read_text()
        style = (PACKAGE / "dist" / "extension.css").read_text()
        identity = {"extensionId": "jomak.factory", "pageId": "jomak.factory.home",
                    "view": "home", "nonce": "test-nonce", "apiVersion": 1}
        content = f"""<!doctype html>
          <meta http-equiv="Content-Security-Policy"
            content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'">
          <style>{style}</style><div id="root"></div>
          <script>globalThis.__OMNIGENT_EXTENSION__={json.dumps(identity)};</script>
          <script>{js}</script>"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=chromium)
            page = browser.new_page()
            page.evaluate("""({ identity, content }) => {
                window.calls = [];
                const iframe = document.createElement("iframe");
                iframe.sandbox = "allow-scripts";
                iframe.srcdoc = content;
                iframe.onload = () => {
                    const channel = new MessageChannel();
                    const capabilities = ["sessions.listPage", "theme.getCurrent", "theme.subscribe",
                        "navigation.openSession", "navigation.openNewSession"];
                    const base = { ...identity, source: "omnigent-extension" };
                    channel.port1.onmessage = ({ data }) => {
                        if (data.type !== "request") return;
                        window.calls.push(data.method);
                        let result = null;
                        if (data.method === "sessions.listPage") {
                            result = { sessions: [{ id: "conv_example", title: "<b>Sample plan</b>",
                                status: "idle" }], hasMore: false, nextCursor: null };
                        }
                        if (data.method.startsWith("theme.")) result = { theme: "dark" };
                        if (data.method === "navigation.openSession") {
                            window.sessionOpened = data.params.sessionId;
                        }
                        channel.port1.postMessage({ ...base, type: "response",
                            requestId: data.requestId, result });
                    };
                    iframe.contentWindow.postMessage({ ...base, type: "init", capabilities }, "*",
                        [channel.port2]);
                };
                document.body.append(iframe);
            }""", {"identity": identity, "content": content})
            frame = page.frame_locator("iframe")
            frame.get_by_role("button", name="<b>Sample plan</b>").click()
            frame.get_by_role("button", name="New planning session").click()
            page.wait_for_function("window.sessionOpened === 'conv_example'")
            page.wait_for_function("window.calls.includes('navigation.openNewSession')")
            self.assertEqual(frame.locator("html").get_attribute("data-theme"), "dark")
            self.assertEqual(frame.locator("li b").count(), 0)
            browser.close()


if __name__ == "__main__":
    unittest.main()
