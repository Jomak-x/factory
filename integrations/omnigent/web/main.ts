import { defineExtension, type Disposable } from "@omnigent/extension-sdk";

let themeSubscription: Disposable | undefined;

function node<T extends keyof HTMLElementTagNameMap>(
  tag: T, content?: string, className?: string,
): HTMLElementTagNameMap[T] {
  const element = document.createElement(tag);
  if (content) element.textContent = content;
  if (className) element.className = className;
  return element;
}

defineExtension({
  async activate(context) {
    const root = document.getElementById("root");
    if (!root) throw new Error("Factory page could not find the Omnigent root");

    const page = node("main");
    const header = node("header");
    const start = node("button", "New planning session", "primary");
    start.type = "button";
    header.append(node("h1", "Factory"), start);
    const instructions = node("section");
    instructions.append(
      node("h2", "Hand off a plan"),
      node(
        "p",
        "Ask the planning agent to stage an agreed plan with the Factory tool. Open the approval address it returns in the Factory companion.",
      ),
    );
    const sessions = node("section");
    const toolbar = node("div", undefined, "toolbar");
    const refresh = node("button", "Refresh");
    refresh.type = "button";
    toolbar.append(node("h2", "Recent sessions"), refresh);
    const list = node("ul");
    const status = node("output");
    status.setAttribute("aria-live", "polite");
    sessions.append(toolbar, list);
    page.append(header, instructions, sessions, status);
    root.replaceChildren(page);

    const report = (error: unknown) => {
      status.textContent = error instanceof Error ? error.message : "Omnigent could not complete the action.";
    };
    start.onclick = () => { void context.navigation.openNewSession().catch(report); };

    const load = async () => {
      status.textContent = "Loading sessions…";
      refresh.disabled = true;
      try {
        const result = await context.sessions.listPage({ limit: 12 });
        const rows = result.sessions.map((session) => {
          const item = node("li");
          const open = node("button", session.title || "Untitled session", "session");
          open.type = "button";
          const badge = node("span", session.status, "badge");
          open.onclick = () => { void context.navigation.openSession(session.id).catch(report); };
          item.append(open, badge);
          return item;
        });
        list.replaceChildren(...rows);
        status.textContent = rows.length ? "" : "No recent sessions.";
      } catch (error) {
        report(error);
      } finally {
        refresh.disabled = false;
      }
    };
    refresh.onclick = () => { void load(); };
    void load();
    const applyTheme = ({theme}: {theme: string}) => { document.documentElement.dataset.theme = theme; };
    try {
      applyTheme(await context.theme.getCurrent());
      themeSubscription = await context.theme.subscribe(applyTheme);
    } catch {
      // A theme capability failure leaves the system color scheme in effect.
    }
  },
  deactivate() {
    themeSubscription?.dispose();
    themeSubscription = undefined;
  },
});
