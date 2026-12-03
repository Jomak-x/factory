"""Exercise native Board source selection with similar maximum-length plan titles."""
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect

from smoke_chat_factory import chat


def check_source_picker(context, origin):
    prefix = "Source" + "W" * 93
    titles = [prefix + letter for letter in ("A", "B")]
    sources = []
    for title in titles:
        source = chat(context.request, origin, "Source picker " + title[-1])
        staged = context.request.post(
            f"/v1/extensions/factory-chat/{source}",
            headers={"Origin": origin, "X-Omnigent-Factory-Chat": "1"},
            data={"action": "stage", "plan": {
                "title": title, "goal": "Keep similar source plans distinguishable.", "mode": "pr",
                "tasks": [{"key": "totals", "title": "Test orders", "description": "Check totals."}],
            }},
        )
        assert staged.ok, staged.status
        sources.append(source)

    for width, color in ((390, "light"), (390, "dark"), (1540, "light")):
        view = context.browser.new_context(
            base_url=origin, viewport={"width": width, "height": 844}, color_scheme=color,
            storage_state=context.storage_state(), is_mobile=width == 390, has_touch=width == 390,
        )
        try:
            page = view.new_page()
            page.goto("/extensions/jomak.factory-board/home?chat=" + sources[0])
            trigger = page.get_by_role("combobox", name="Source chat")
            expect(trigger).to_contain_text(titles[0], timeout=20_000)
            trigger_box = trigger.bounding_box()
            assert trigger_box and trigger_box["x"] >= 0
            assert trigger_box["x"] + trigger_box["width"] <= width + 1
            assert trigger.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
            trigger.focus()
            trigger.press("Enter")
            menu = page.get_by_role("listbox")
            expect(menu).to_be_visible()
            # Wait for the Radix opening animation before comparing physical bounds.
            menu.evaluate("async e => { await Promise.all(e.getAnimations().map(a => a.finished)) }")
            menu_box = menu.bounding_box()
            assert menu_box and menu_box["width"] <= trigger_box["width"] + 1, (width, menu_box)
            assert menu_box["x"] >= 0 and menu_box["x"] + menu_box["width"] <= width + 1
            options = [page.get_by_role("option", name=title + " · " + source, exact=True)
                       for title, source in zip(titles, sources)]
            for option, title in zip(options, titles):
                option.scroll_into_view_if_needed()
                assert option.evaluate("""(option, title) => {
                    const label = [...option.querySelectorAll('span')].find(s =>
                        s.firstChild?.nodeType === Node.TEXT_NODE && s.firstChild.data.startsWith(title));
                    if (!label) return false;
                    const range = document.createRange();
                    range.setStart(label.firstChild, title.length - 1);
                    range.setEnd(label.firstChild, title.length);
                    const suffix = range.getBoundingClientRect();
                    const row = option.getBoundingClientRect();
                    return suffix.width > 0 && suffix.left >= row.left - 1 &&
                      suffix.right <= row.right + 1 && suffix.top >= row.top - 1 &&
                      suffix.bottom <= row.bottom + 1 && suffix.right <= innerWidth;
                }""", title), (width, color, title[-1])
            mark = options[0].locator("svg")
            expect(mark).to_be_visible()
            marker_box = mark.bounding_box()
            assert marker_box and 0 <= marker_box["x"] <= width - marker_box["width"]
            # Same prefix, so use spatial keyboard navigation between the actual options.
            expect(options[0]).to_be_focused()
            offset = options[0].evaluate("""(first, siblingLabel) => {
                const rows = [...first.closest('[role=listbox]').querySelectorAll('[role=option]')];
                return rows.findIndex(row => row.textContent.startsWith(siblingLabel)) - rows.indexOf(first);
            }""", titles[1])
            for _ in range(abs(offset)):
                page.keyboard.press("ArrowDown" if offset > 0 else "ArrowUp")
            expect(options[1]).to_be_focused()
            options[1].press("Enter")
            expect(menu).to_have_count(0)
            expect(trigger).to_be_focused()
            expect(trigger).to_contain_text(titles[1])
            assert parse_qs(urlparse(page.url).query).get("chat") == [sources[1]]
        finally:
            view.close()
