import { defineExtension } from "@omnigent/extension-sdk";

declare const FACTORY_BOARD_BODY: string;

const PAGE = "jomak.factory-board.home";
const staticRoutes: Record<string, string> = {
  "GET /api/state": "state",
  "GET /api/metrics": "metrics",
  "POST /api/plan/suggest": "suggest",
  "POST /api/projects": "createProject",
  "POST /api/replay": "replay",
};
const dynamicRoutes = [
  ["PATCH", /^\/api\/projects\/([0-9a-f]{12})\/plan$/, "editPlan"],
  ["POST", /^\/api\/projects\/([0-9a-f]{12})\/action$/, "projectAction"],
  ["POST", /^\/api\/projects\/([0-9a-f]{12})\/intake$/, "intake"],
  ["GET", /^\/api\/runs\/([0-9a-f]{12})$/, "getRun"],
  ["POST", /^\/api\/runs\/([0-9a-f]{12})\/action$/, "runAction"],
  ["GET", /^\/api\/drafts\/([0-9a-f]{12})$/, "getDraft"],
  ["POST", /^\/api\/replays\/([0-9a-f]{12})\/proposal$/, "proposal"],
] as const;

function operationFor(path: string, method: string) {
  const key = `${method} ${path}`;
  if (Object.hasOwn(staticRoutes, key)) return { operation: staticRoutes[key] };
  for (const [verb, pattern, operation] of dynamicRoutes) {
    const match = method === verb ? pattern.exec(path) : null;
    if (match) return { operation, id: match[1] };
  }
  throw new Error("This Factory board action is not available inside Omnigent.");
}

function bindLocalFormActions(root: Element): void {
  // Omnigent deliberately prohibits navigation by form submission. Dispatch the
  // board's local handler while retaining the iframe's browser-level restriction.
  root.addEventListener("click", (event) => {
    const target = event.target;
    if (!(target instanceof Element) || event.defaultPrevented) return;
    const submitter = target.closest<HTMLButtonElement>('button[type="submit"]');
    if (!submitter || submitter.disabled || !submitter.form) return;
    event.preventDefault();
    if (submitter.form.reportValidity()) {
      submitter.form.dispatchEvent(new SubmitEvent("submit", {
        bubbles: true, cancelable: true, submitter,
      }));
    }
  });
  root.addEventListener("keydown", (event) => {
    if (!(event instanceof KeyboardEvent) || event.key !== "Enter" || event.isComposing ||
        !(event.target instanceof HTMLInputElement) || !event.target.form) return;
    const submitter = event.target.form.querySelector<HTMLButtonElement>('button[type="submit"]:not(:disabled)');
    if (submitter) {
      event.preventDefault();
      submitter.click();
    }
  });
}

defineExtension({
  async activate(context) {
    const root = document.querySelector("#root");
    if (!root) return;
    if (!context.capabilities.includes("factory.board")) {
      root.textContent = "Factory board requires the self-hosted Omnigent board integration.";
      return;
    }
    const bridge = context.factory.board;
    let search = "";
    try {
      const location = await bridge({ operation: "location" }) as { search?: string };
      search = location.search ?? "";
    } catch {
      root.textContent = "Factory board could not open. Check the Omnigent integration configuration.";
      return;
    }
    let current = search;
    Object.defineProperty(globalThis, "factoryBoardHost", {
      value: Object.freeze({
        url: `https://factory.invalid/${search}`,
        request: (path: string, method = "GET", body?: Record<string, unknown>) =>
          bridge({ ...operationFor(path, method), ...(body !== undefined ? { body } : {}) }),
        navigate: ({ view, project, run }: { view?: string; project?: string; run?: string }) => {
          const params: Record<string, string> = {};
          if (view && view !== "overview") params.view = view;
          if (project) params.project = project;
          if (run) params.run = run;
          const query = new URLSearchParams(Object.entries(params).sort());
          const next = query.size ? `?${query.toString()}` : "";
          if (next === current) return;
          const previous = current;
          current = next;
          void context.navigation.openPage(PAGE, params).catch(() => {
            if (current === next) current = previous;
          });
        },
        openSession: (id: string) => context.navigation.openSession(id),
        openExternal: (url: string) => context.navigation.openExternal(url),
      }),
    });
    document.body.classList.add("factory-native");
    root.innerHTML = FACTORY_BOARD_BODY;
    bindLocalFormActions(root);
    await import("@factory/board");
  },
});
