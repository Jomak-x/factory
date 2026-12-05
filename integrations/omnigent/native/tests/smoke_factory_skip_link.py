"""Exercise native Factory keyboard access with a real authenticated Omnigent shell."""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import secrets
import sys
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit

from playwright.sync_api import expect, sync_playwright

from smoke_real_omnigent import FACTORY_ROOT, free_port, readiness, service


SKIP = "Skip to Factory content"
UNRELATED = "/extensions/fixture.keyboard-control/home"
VIEWS = (
    ("/extensions/jomak.factory-board/home", "factory-board-surface", "Overview", "Recent sessions"),
    ("/extensions/jomak.factory/home", "factory-monitor-surface", "New planning session", "Factory board"),
)


def install_control_extension(root):
    package = root / "keyboard_control_fixture"
    package.mkdir()
    (package / "dist").mkdir()
    (package / "__init__.py").write_text('''from omnigent.extensions import (
    EXTENSION_API_VERSION, ExtensionEntrypoints, ExtensionManifest,
    ExtensionPermission, PageContribution, PrimaryNavigationContribution,
)

def manifest():
    return ExtensionManifest(
        id="fixture.keyboard-control", display_name="Keyboard control fixture",
        distribution="keyboard-control-fixture", version="0.1.0",
        requires_omnigent=">=0.24.0.dev0,<1", extension_api=EXTENSION_API_VERSION,
        entrypoints=ExtensionEntrypoints(browser="dist/extension.js"),
        permissions=frozenset({ExtensionPermission.NAVIGATION}),
        pages=(PageContribution(id="fixture.keyboard-control.home", title="Keyboard control fixture",
                                route="home", view="home"),),
        primary_navigation=(PrimaryNavigationContribution(id="fixture.keyboard-control.nav",
                            label="Keyboard control fixture", page="fixture.keyboard-control.home",
                            icon="puzzle"),),
    )
''', encoding="utf-8")
    (package / "dist/extension.js").write_text('''window.addEventListener("message", event => {
  const message = event.data;
  if (message?.source !== "omnigent-extension" || message.type !== "init" || !event.ports[0]) return;
  const heading = document.createElement("h1");
  heading.textContent = "Ordinary sandboxed extension";
  document.getElementById("root").append(heading);
  event.ports[0].postMessage({...message, type: "ready"});
});
''', encoding="utf-8")
    info = root / "keyboard_control_fixture-0.1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: keyboard-control-fixture\nVersion: 0.1.0\n")
    (info / "top_level.txt").write_text("keyboard_control_fixture\n")
    (info / "entry_points.txt").write_text("[omnigent.extensions]\ncontrol = keyboard_control_fixture:manifest\n")


def open_route(page, path):
    response = page.goto(path, wait_until="domcontentloaded", timeout=30_000)
    assert response and response.ok, f"The fixture route failed to load: {path.split('?')[0]}"


def seed_history(context, origin, owner, password):
    request = context.request
    login = request.post("/auth/login", data={"username": owner, "password": password})
    assert login.ok, f"Fixture login returned HTTP {login.status}"
    catalog = request.get("/v1/extensions")
    assert catalog.ok
    enabled = {item["id"] for item in catalog.json()["data"] if item["status"] == "enabled"}
    missing = {"jomak.factory-board", "jomak.factory", "fixture.keyboard-control"} - enabled
    assert not missing, f"Fixture extensions did not register: {sorted(missing)}"
    agents = request.get("/v1/agents")
    assert agents.ok and agents.json()["data"]
    agent = agents.json()["data"][0]["id"]
    source = None
    for index in range(37):
        response = request.post("/v1/sessions", headers={"Origin": origin}, data={
            "agent_id": agent, "title": f"Keyboard history fixture {index + 1:02d}",
        })
        assert response.ok, f"Synthetic chat creation returned HTTP {response.status}"
        source = response.json()["id"]
    return f"/c/{source}"


def wait_for_history(page):
    page.wait_for_function("() => document.querySelectorAll('a[href^=\"/c/\"]').length >= 30")


def setup_route(page, path, surface_id):
    open_route(page, path)
    surface = page.get_by_test_id(surface_id)
    expect(surface).to_be_visible(timeout=20_000)
    wait_for_history(page)
    return surface


def assert_entry_focus(page, surface, first_action):
    page.wait_for_function("""surfaceId => {
      const surface = document.querySelector(`[data-testid="${surfaceId}"]`);
      const focused = document.activeElement;
      if (!surface || !focused) return false;
      const entry = focused === surface || focused.contains(surface) ||
        (surface.contains(focused) && /^H[1-6]$/.test(focused.tagName));
      return entry && (focused.tagName === 'MAIN' || focused.getAttribute('role') === 'region' ||
          /^H[1-6]$/.test(focused.tagName));
    }""", arg=surface.get_attribute("data-testid"), timeout=8_000)
    page.keyboard.press("Tab")
    expect(surface.get_by_role("link", name=first_action, exact=True)).to_be_focused()


def check_skip(page, surface, path, first_action, output):
    assert not page.evaluate("() => document.activeElement?.matches(':focus-visible')")
    page.keyboard.press("Tab")
    skip = page.get_by_role("link", name=SKIP, exact=True)
    expect(skip).to_be_focused()
    expect(skip).to_be_in_viewport()
    page.screenshot(path=output, animations="disabled")
    focus_style = skip.evaluate("""link => {
      const rect = link.getBoundingClientRect();
      const point = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
      const style = getComputedStyle(link);
      return {focus_visible: link.matches(':focus-visible'), unobstructed: link.contains(point),
        point_tag: point?.tagName, point_label: point?.textContent.trim().slice(0, 60),
        pointer_events: style.pointerEvents, opacity: style.opacity,
        position: style.position, width: rect.width, height: rect.height, left: rect.left, top: rect.top};
    }""")
    assert (focus_style["focus_visible"] and focus_style["unobstructed"]
            and focus_style["opacity"] != "0"), f"Focused skip link is not visible above the shell: {focus_style}"
    heading = surface.get_by_role("heading", level=1)
    heading_text = heading.evaluate("""el => {
      const text = document.createRange();
      text.selectNodeContents(el);
      return text.getBoundingClientRect().toJSON();
    }""")
    skip_right = focus_style["left"] + focus_style["width"]
    skip_bottom = focus_style["top"] + focus_style["height"]
    assert (skip_right <= heading_text["left"] or heading_text["right"] <= focus_style["left"]
            or skip_bottom <= heading_text["top"] or heading_text["bottom"] <= focus_style["top"]
            ), "Focused skip link overlaps the native page heading"
    href = skip.get_attribute("href") or ""
    assert href.startswith("#") and urlsplit(href).fragment, "Skip link must identify a same-document target"
    target = page.locator(f"[id={json.dumps(unquote(urlsplit(href).fragment))}]")
    page.keyboard.press("Enter")
    expect(target).to_be_focused()
    current = urlsplit(page.url)
    expected = urlsplit(path)
    assert (current.path, current.query) == (expected.path, expected.query), "Skip changed the Factory route selection"
    assert_entry_focus(page, surface, first_action)


def measure_baseline(page, surface, first_action):
    expect(page.get_by_role("link", name=SKIP, exact=True)).to_have_count(0)
    nav_steps = 0
    for presses in range(1, 241):
        page.keyboard.press("Tab")
        state = surface.evaluate("""root => {
          const current = document.activeElement;
          return {inSurface: root.contains(current) && current.matches(':focus-visible'),
                  navigation: Boolean(current?.closest('nav,aside,[role=navigation],[data-sidebar]'))};
        }""")
        if state["inSurface"]:
            expect(surface.get_by_role("button", name=re.compile(rf"^{re.escape(first_action)}$", re.I))).to_be_focused()
            assert presses > 60, "Synthetic history did not reproduce the long keyboard route"
            return {"first_focus_visible_tab": presses, "navigation_stops": nav_steps, "first_action": first_action}
        nav_steps += int(state["navigation"])
    raise AssertionError("Chromium did not focus a native Factory control within 240 Tabs")


def check_boundaries(page, source):
    open_route(page, source)
    expect(page.locator("[data-composer-input]")).to_be_visible(timeout=20_000)
    expect(page.get_by_role("link", name=SKIP, exact=True)).to_have_count(0)
    open_route(page, UNRELATED)
    iframe = page.locator('iframe[title="Keyboard control fixture"]')
    expect(iframe).to_have_attribute("sandbox", "allow-scripts")
    expect(page.frame_locator('iframe[title="Keyboard control fixture"]').get_by_role(
        "heading", name="Ordinary sandboxed extension",
    )).to_be_visible(timeout=20_000)
    expect(page.get_by_role("link", name=SKIP, exact=True)).to_have_count(0)


def check_sidebar(page, source, origin, label, path, surface_id, first_action):
    open_route(page, source)
    sidebar = page.get_by_role("link", name=label, exact=True)
    expect(sidebar).to_be_visible()
    sidebar.focus()
    page.keyboard.press("Enter")
    expect(page).to_have_url(origin + path)
    surface = page.get_by_test_id(surface_id)
    expect(surface).to_be_visible(timeout=20_000)
    assert_entry_focus(page, surface, first_action)
    page.go_back(wait_until="domcontentloaded")
    expect(page.locator("[data-composer-input]")).to_be_visible()
    expect(page.get_by_role("link", name=SKIP, exact=True)).to_have_count(0)
    sidebar.click()
    expect(page).to_have_url(origin + path)
    expect(surface).to_be_visible()
    assert not surface.evaluate("root => root.contains(document.activeElement)"), "Pointer navigation forced focus into Factory"


def check_direct_reload(page, surface, path, first_action, output, name):
    check_skip(page, surface, path, first_action, output / f"{name}-skip-focus.png")
    # A reload without an explicit fragment is a new entry.
    page.evaluate("() => history.replaceState(history.state, '', location.pathname + location.search)")
    page.reload(wait_until="domcontentloaded")
    expect(surface).to_be_visible(timeout=20_000)
    check_skip(page, surface, path, first_action, output / f"{name}-reload-focus.png")


def smoke(checkout, output, baseline, mobile):
    output.mkdir(parents=True, exist_ok=True)
    omni_python = checkout / ".venv/bin/python"
    static = checkout / "omnigent/server/static/web-ui"
    if not omni_python.is_file() or not (static / "index.html").is_file():
        raise ValueError("The patched Omnigent checkout needs its venv and compiled web UI")
    omni_port, factory_port = free_port(), free_port()
    assert omni_port != factory_port
    origin = f"http://127.0.0.1:{omni_port}"
    factory_origin = f"http://127.0.0.1:{factory_port}"
    owner = "factory-keyboard-fixture"
    password, factory_password = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    with TemporaryDirectory(prefix="factory-keyboard-") as directory, ExitStack() as stack:
        temp = Path(directory)
        fixture = temp / "extension-path"
        fixture.mkdir()
        install_control_extension(fixture)
        inherited = os.environ.get("PYTHONPATH", "")
        runtime = {"PATH": os.environ["PATH"], "HOME": str(temp), "LANG": "C.UTF-8",
                   "PYTHONDONTWRITEBYTECODE": "1", "OMNIGENT_TELEMETRY_ENABLED": "0"}
        factory_env = {**runtime, "PYTHONPATH": str(FACTORY_ROOT), "FACTORY_DATA": str(temp / "factory"),
                       "FACTORY_PASSWORD": factory_password}
        omni_env = {
            **runtime, "PYTHONPATH": os.pathsep.join(filter(None, (str(fixture), inherited))),
            "OMNIGENT_AUTH_PROVIDER": "accounts", "OMNIGENT_ACCOUNTS_BASE_URL": origin,
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME": owner, "OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD": password,
            "OMNIGENT_ACCOUNTS_COOKIE_SECRET": secrets.token_hex(32),
            "OMNIGENT_ADMIN_CREDENTIALS_PATH": str(temp / "admin-creds"),
            "OMNIGENT_CONFIG_HOME": str(temp / "omni-config"), "OMNIGENT_DATA_DIR": str(temp / "omni-data"),
            "OMNIGENT_WEB_UI_DIST": str(static), "OMNIGENT_FACTORY_OWNER": owner,
            "OMNIGENT_FACTORY_PUBLIC_ORIGIN": origin, "OMNIGENT_FACTORY_API_ORIGIN": factory_origin,
            "OMNIGENT_FACTORY_API_USER": "factory", "OMNIGENT_FACTORY_API_PASSWORD": factory_password,
        }
        server = stack.enter_context(service([
            sys.executable, "-m", "uvicorn", "factory.app:app", "--host", "127.0.0.1",
            "--port", str(factory_port), "--no-access-log",
        ], cwd=FACTORY_ROOT, env=factory_env, log=temp / "factory.log"))
        readiness(factory_origin + "/healthz", server)
        host = stack.enter_context(service([
            str(omni_python), "-m", "omnigent.cli", "server", "--host", "127.0.0.1",
            "--port", str(omni_port), "--no-open", "--database-uri", f"sqlite:///{temp / 'chat.db'}",
            "--artifact-location", str(temp / "artifacts"),
        ], cwd=checkout, env=omni_env, log=temp / "omni.log"))
        readiness(origin + "/health", host)
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(executable_path=os.getenv("FACTORY_CHROMIUM"), args=["--no-sandbox"])
        stack.callback(browser.close)
        context = browser.new_context(base_url=origin, viewport={"width": 1440, "height": 1000})
        stack.callback(context.close)
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
        source = seed_history(context, origin, owner, password)
        report = {}
        for path, surface_id, baseline_action, first_action in VIEWS:
            page = context.new_page()
            try:
                direct = path + "?view=overview" if surface_id == "factory-board-surface" else path
                surface = setup_route(page, direct, surface_id)
                if baseline:
                    report[surface_id] = measure_baseline(page, surface, baseline_action)
                else:
                    check_direct_reload(page, surface, direct, first_action, output, surface_id)
                    report[surface_id] = {"first_focus_visible_tab": 1, "first_action": first_action,
                                          "reload_keyboard": True}
                    if surface_id == "factory-board-surface":
                        check_sidebar(page, source, origin, "Factory board", path, surface_id, first_action)
                        report[surface_id]["sidebar_keyboard"] = True
            finally:
                page.close()
        check_boundaries(context.new_page(), source)
        if mobile and not baseline:
            phone = browser.new_context(base_url=origin, storage_state=context.storage_state(),
                                        viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            stack.callback(phone.close)
            page = phone.new_page()
            for path, surface_id, _, action in VIEWS:
                open_route(page, path)
                surface = page.get_by_test_id(surface_id)
                expect(surface).to_be_visible(timeout=20_000)
                check_direct_reload(page, surface, path, action, output, f"{surface_id}-mobile")
                report[surface_id]["mobile_390_reload"] = True
        (output / "keyboard.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path, help="Patched and built Omnigent checkout")
    parser.add_argument("--output", type=Path, required=True, help="Sanitized keyboard report and screenshots")
    parser.add_argument("--baseline", action="store_true", help="Measure the unpatched direct Tab order")
    parser.add_argument("--mobile", action="store_true", help="Also check direct navigation and reload at 390 px")
    args = parser.parse_args()
    smoke(args.checkout.resolve(), args.output.resolve(), args.baseline, args.mobile)
