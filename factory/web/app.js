"use strict";

const page = document.querySelector("#page");
const dialog = document.querySelector("#dialog");
const inspector = document.querySelector("#inspector");
const notice = document.querySelector("#notice");
const host = globalThis.factoryBoardHost;
const initialUrl = new URL(host?.url || location.href);
const titles = {overview: "Overview", projects: "Projects", runs: "Runs", replay: "Replay lab", health: "Health"};
const active = new Set(["build", "verify", "review", "publish", "stopping"]);
const state = {
  view: Object.hasOwn(titles, initialUrl.searchParams.get("view")) ? initialUrl.searchParams.get("view")
    : initialUrl.searchParams.has("project") ? "projects" : "overview",
  project: initialUrl.searchParams.get("project"),
  run: null,
  runRequest: 0,
  detail: null,
  data: {projects: [], replays: []},
  loaded: false,
  busy: false,
  error: "",
  refreshId: 0,
  filter: "all",
  eventFilter: "all",
  metrics: null,
  metricsError: "",
  metricsUpdatedAt: 0,
  metricsPending: false,
};
const statusLabels = {
  planning: ["Plan", "blue"], active: ["Active", "green"], paused: ["Paused", "amber"],
  complete: ["Complete", "green"], queued: ["Queued", "slate"], build: ["Building", "blue"],
  verify: ["Verifying", "blue"], review: ["Reviewing", "blue"], publish: ["Publishing", "blue"],
  awaiting_ci: ["Awaiting required CI", "amber"], draft: ["Draft PR", "green"], merged: ["Merged", "green"], needs_you: ["Needs you", "amber"],
  stopping: ["Stopping", "amber"], taken_over: ["Taken over", "amber"], cancelled: ["Cancelled", "slate"],
  waiting: ["Waiting", "slate"], planned: ["Planned", "slate"], failed: ["Failed", "red"],
  blocked: ["Blocked", "amber"], held: ["Held", "amber"],
};
const modeLabels = {plan: "Plan only", pr: "PR mode", auto: "Auto mode"};
const eventLabels = {
  queued: "Queued", build: "Builder", candidate: "Candidate commit", verify: "Independent verification",
  verification: "Independent verification", check: "Check", review: "Review", challenge: "Reviewer challenge",
  rebuttal: "Builder response", repair: "Repair", publish: "Publication", draft: "Draft PR", merge: "Merge",
  budget: "Budget", takeover: "Takeover", needs_you: "Needs you", error: "Error", cancelled: "Cancelled",
  renewed: "Budget renewed", stop: "Stop requested", stale: "Stale evidence", worker_fence: "Worker quarantined",
};

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, char => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);
}

function linkUrl(value) {
  if (!value) return null;
  try {
    const url = new URL(value, initialUrl);
    if (url.protocol === "https:" || (!host && url.origin === location.origin)) return url.href;
  } catch {
    return null;
  }
  return null;
}

function sessionId(url) {
  if (!url) return null;
  try {
    const path = new URL(url, initialUrl).pathname.match(/\/c\/([^/]+)\/?$/);
    return path ? decodeURIComponent(path[1]) : null;
  } catch {
    return null;
  }
}

function human(value) {
  const words = String(value ?? "").replace(/[_-]+/g, " ").trim();
  return words ? words[0].toUpperCase() + words.slice(1) : "";
}

function when(value) {
  if (!value) return "Unknown time";
  const date = new Date(typeof value === "number" && value < 1e12 ? value * 1000 : value);
  if (Number.isNaN(date.getTime())) return esc(value);
  return esc(date.toLocaleString(undefined, {month: "short", day: "numeric", hour: "numeric", minute: "2-digit"}));
}

function pill(status, onlyDot = false) {
  const [label, color] = statusLabels[status] || [human(status), "slate"];
  return `<span class="status status-${color}"><i aria-hidden="true"></i>${onlyDot ? "" : esc(label)}</span>`;
}

function button(label, action, params = "", style = "secondary", small = false) {
  return `<button type="button" class="button button-${style}${small ? " button-small" : ""}" data-act="${action}" ${params}>${label}</button>`;
}

function placeholder(title, copy, actions = "") {
  return `<div class="placeholder"><h3>${title}</h3><p>${copy}</p>${actions}</div>`;
}

function hero(title, copy, action = "") {
  return `<div class="hero"><div><h1>${title}</h1>${copy ? `<p>${copy}</p>` : ""}</div>${action}</div>`;
}

function panel(title, content, action = "") {
  return `<section class="panel"><div class="panel-head"><h2>${title}</h2>${action}</div>${content}</section>`;
}

async function api(path, method = "GET", body = undefined) {
  if (host) return host.request(path, method, body);
  const options = {method, headers: {"Accept": "application/json"}};
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  let data;
  try {
    data = await response.json();
  } catch {
    throw new Error(response.ok ? "The server returned an unexpected response." : `Request failed (${response.status}).`);
  }
  if (!response.ok) {
    const detail = data.detail || data.error;
    const text = Array.isArray(detail) ? detail.map(item => item.msg || String(item)).join(" · ") : detail;
    throw new Error(typeof text === "string" ? text : `Request failed (${response.status}).`);
  }
  return data;
}

function runs() {
  return state.data.projects.flatMap(project => project.tasks.flatMap(task => task.run ? [{project, task, run: task.run}] : []));
}

function projectById(id) {
  return state.data.projects.find(project => String(project.id) === String(id));
}

function profileFor(id) {
  return state.data.profiles?.find(profile => profile.id === id);
}

function taskPosition(project, task) {
  if (!task.run) return {status: "planned"};
  if (task.run.repository_wait) {
    const paths = task.run.repository_blocked_paths?.filter(path => path !== ".");
    return {status: "blocked", reason: paths?.length ? "Waiting for " + paths.join(", ") : "Waiting for editing access"};
  }
  if (task.run.state !== "queued") return {status: task.run.state};
  const parents = task.depends.map(key => project.tasks.find(item => item.key === key)).filter(Boolean);
  const pending = parents.filter(parent => parent.run?.state !== "merged");
  const openDrafts = pending.filter(parent => project.stack && parent.run?.state === "draft");
  const waiting = pending.filter(parent => !openDrafts.includes(parent));
  if (waiting.length || openDrafts.length > 1) return {
    status: "blocked",
    reason: `Waiting for ${(waiting.length ? waiting : openDrafts).map(parent => parent.title).join(", ")}`,
  };
  if (project.status === "paused") return {status: "held", reason: "Project queue is paused"};
  return {status: "queued"};
}

function changeUrl() {
  if (host) {
    host.navigate?.({view: state.view, project: state.project, run: state.run});
    return;
  }
  const url = new URL(location.href);
  state.view === "overview" ? url.searchParams.delete("view") : url.searchParams.set("view", state.view);
  state.project ? url.searchParams.set("project", state.project) : url.searchParams.delete("project");
  state.run ? url.searchParams.set("run", state.run) : url.searchParams.delete("run");
  history.replaceState(null, "", url);
}

function showView(view, project = null, focus = true) {
  state.view = view;
  state.project = project;
  state.filter = "all";
  changeUrl();
  render();
  if (view === "health") refreshMetrics(true);
  if (focus) document.querySelector("#main").focus({preventScroll: true});
  window.scrollTo({top: 0});
}

function workspace() {
  const {projects} = state.data;
  const allRuns = runs();
  const pendingProjects = projects.filter(project => project.status === "planning" && project.mode !== "plan");
  const needs = allRuns.filter(({run}) => run.state === "needs_you");
  const drafts = allRuns.filter(({run}) => run.state === "draft");
  const queued = allRuns.filter(({run}) => run.state === "queued").length;
  const reviewItems = [
    ...pendingProjects.map(project => compactRow(project.title, "Plan approval", "project", project.id, "planning")),
    ...needs.map(({project, task, run}) => compactRow(task.title, project.title, "run", run.id, "needs_you")),
    ...drafts.map(({project, task, run}) => compactRow(task.title, project.title, "run", run.id, "draft")),
  ];
  const cards = [
    ["Running", allRuns.filter(({run}) => active.has(run.state)).length, "build"],
    ["Backlog", queued, "queued"],
    ["Needs you", pendingProjects.length + needs.length, "needs_you"],
    ["Draft PRs", drafts.length, "draft"],
  ].map(([label, value, status]) => `<div class="stat"><span class="stat-label">${pill(status, true)}${label}</span><strong>${value}</strong></div>`);

  const demo = state.data.backend === "demo";
  const action = demo ? button("Load demo project", "demo", "", "primary") : "";
  const projectsList = projects.length ? projects.slice(0, 6).map(projectSummary).join("") : `
    <div class="placeholder hero-empty">
      <div><h3>${demo ? "Try the factory" : "No projects yet"}</h3><p>${demo
        ? "Approve a sample order-processing project and follow its checks and draft PRs."
        : "Create a plan to define the work, dependencies, and acceptance checks."}</p>${action}</div>
      <div class="queue-art" aria-hidden="true"><i></i><i></i><i></i></div>
    </div>`;
  return hero("Factory cockpit", demo ? "Demo workspace · local Git, real checks, simulated publication." : "Manage plans, background runs, and draft PR reviews.",
    button('<span class="plus" aria-hidden="true">+</span> New project', "new", "", "primary")) +
    `<section class="stats" aria-label="Workspace status">${cards.join("")}</section>
     <div class="dashboard">
       ${panel("Projects", projectsList, projects.length ? button("View all", "view", 'data-name="projects"', "quiet", true) : "")}
       ${panel("Review queue", reviewItems.length ? reviewItems.slice(0, 8).join("") : placeholder("Nothing needs review", "Approvals and draft PRs appear here."))}
     </div>`;
}

function projectSummary(project) {
  return `<article class="project-summary">
    <div><button class="project-link" data-act="project" data-id="${esc(project.id)}">${esc(project.title)}</button>
    <p>${esc(modeLabels[project.mode] || human(project.mode))} · ${project.tasks.length} ${project.tasks.length === 1 ? "task" : "tasks"} · ${esc(project.goal)}</p></div>
    ${pill(project.status)}
  </article>`;
}

function compactRow(title, subtitle, action, id, status) {
  return `<article class="compact-row"><div>
      <button class="text-link" data-act="${action}" data-id="${esc(id)}">${esc(title)}</button>
      <p>${esc(subtitle)}</p></div>${pill(status)}</article>`;
}

function projectList() {
  const project = projectById(state.project);
  if (project) return projectPage(project);
  const {projects} = state.data;
  return hero("Projects", projects.length ? `${projects.length} ${projects.length === 1 ? "project" : "projects"} in this workspace.` : "",
    button('<span class="plus" aria-hidden="true">+</span> New project', "new", "", "primary")) +
    `<section class="panel" aria-label="Projects">${projects.length ? projects.map(projectSummary).join("") :
      placeholder("No projects yet", "Create a project or load the demo from Overview.")}</section>`;
}

function projectPage(project) {
  const id = `data-id="${esc(project.id)}"`;
  const actions = [];
  if (project.status === "planning" && project.approved_revision !== project.revision) {
    actions.push(button("Edit plan", "edit", id));
    actions.push(button(project.mode === "plan" ? "Approve revision" : "Review and approve", "approve", id, "primary"));
  }
  if (project.mode === "plan") actions.push(button("Use plan in a new run", "use-plan", id));
  if (project.status === "active") actions.push(button("Pause queue", "project-action", `${id} data-action="pause"`));
  if (project.status === "paused") actions.push(button("Resume queue", "project-action", `${id} data-action="resume"`, "primary"));
  if (["active", "paused"].includes(project.status) && Object.hasOwn(project, "deadline_at")) {
    actions.push(button("Renew budget", "project-renew", id), button("Stop project", "project-stop", id, "danger", true));
  }
  if (project.mode === "auto" && ["active", "paused"].includes(project.status) && project.tasks.length < project.max_tasks) {
    actions.push(button("Add intake task", "intake", id));
  }
  const taskProgress = project.tasks.map(task => ({task, ...taskPosition(project, task)}));
  const counts = [
    ["Running", taskProgress.filter(({status}) => active.has(status)).length],
    ["Queued", taskProgress.filter(({status}) => status === "queued").length],
    ["Blocked", taskProgress.filter(({status}) => ["blocked", "held"].includes(status)).length],
    ["Needs you", taskProgress.filter(({status}) => status === "needs_you").length],
    ["Draft PRs", taskProgress.filter(({status}) => status === "draft").length],
    ["Merged", taskProgress.filter(({status}) => status === "merged").length],
  ];
  const tasks = taskProgress.map(({task, status, reason}) => {
    const dependencies = task.depends.map(key => project.tasks.find(t => t.key === key)?.title || key);
    const details = reason || (status === "needs_you" && task.run?.error) ||
      (dependencies.length ? `Depends on ${dependencies.join(", ")}` : "");
    return `<article class="task"><div>
      <h3>${task.run ? `<button class="text-link" data-act="run" data-id="${esc(task.run.id)}">${esc(task.title)}</button>` : esc(task.title)}</h3>
      <p>${esc(task.description)}</p>${details ? `<p class="subtle">${esc(details)}</p>` : ""}
      </div><div class="actions">${pill(status)}
      ${task.run ? button("Inspect", "run", `data-id="${esc(task.run.id)}"`, "quiet", true) : ""}</div></article>`;
  }).join("");
  return `${button("← All projects", "view", 'data-name="projects"', "quiet", true)}
  ${hero(esc(project.title), esc(project.goal))}
  <div class="stack"><section class="panel">
    <div class="panel-head"><div class="head-title"><h2>Plan revision ${esc(project.revision)}</h2><p>${project.approved_revision === project.revision ? "Approved" : "Awaiting approval"}</p></div>${pill(project.status)}</div>
    <div class="project-body"><div class="actions">${actions.join("")}</div>
    <div class="meta"><span><strong>${esc(modeLabels[project.mode] || human(project.mode))}</strong>${project.stack ? " · stacked PRs" : ""}</span>
      <span>${project.tasks.length}/${esc(project.max_tasks)} tasks</span><span>${esc(project.max_rounds)} challenge rounds</span><span>${esc(project.max_minutes)} min limit</span>
      ${project.deadline_at && ["active", "paused"].includes(project.status)
        ? `<span>${Date.parse(project.deadline_at) <= Date.now() ? "Budget ended" : "Budget ends"} ${when(project.deadline_at)}</span>` : ""}
      ${project.profile ? `<span>Profile ${esc(profileFor(project.profile)?.title || project.profile)}</span>` : ""}
      ${project.issue_intake ? '<span>Labeled GitHub issues enabled</span>' : ""}
      ${project.source_session ? (host?.openSession
        ? button("Open source session", "open-session", `data-id="${esc(project.source_session)}"`, "quiet", true)
        : `<span>Source session <code>${esc(project.source_session)}</code></span>`) : ""}</div></div>
    </section><section class="panel" aria-label="Task queue">
      <div class="panel-head"><div class="head-title"><h2>Task queue</h2>
        <p>${counts.filter(([, count]) => count).map(([label, count]) => `${count} ${label.toLowerCase()}`).join(" · ") || `${project.tasks.length} planned`}</p></div>
      </div>${tasks || placeholder("No tasks", "Add a task by editing the plan.")}</section></div>`;
}

function runList() {
  const all = runs().map(item => ({...item, ...taskPosition(item.project, item.task)}));
  const matched = all.filter(({status}) => state.filter === "all" || (state.filter === "active" ? active.has(status) : status === state.filter));
  const filters = [["all", "All runs"], ["active", "Running"], ["queued", "Queued"], ["blocked", "Blocked"],
    ["held", "Held"], ["awaiting_ci", "Awaiting CI"], ["needs_you", "Needs you"], ["draft", "Draft PRs"], ["merged", "Merged"], ["cancelled", "Cancelled"]];
  const controls = `<label><span class="sr-only">Filter runs</span><select id="run-filter">${filters.map(([value, label]) =>
    `<option value="${value}"${state.filter === value ? " selected" : ""}>${label}</option>`).join("")}</select></label>`;
  const rows = matched.map(({run, task, project, status, reason}) =>
    `<article class="run-row"><div><button class="text-link" data-act="run" data-id="${esc(run.id)}">${esc(task.title)}</button>
    <p>${esc(project.title)}${run.candidate_sha ? ` · <code>${esc(run.candidate_sha.slice(0, 8))}</code>` : ""}
      ${reason ? ` · ${esc(reason)}` : ""}</p></div>
    <div class="actions">${pill(status)}${button("Inspect", "run", `data-id="${esc(run.id)}"`, "quiet", true)}</div></article>`).join("");
  return hero("Runs", "Follow live work and inspect the checks behind each result.") +
    panel("Run history", rows || placeholder("No matching runs", "Approved build projects appear here."), controls);
}

function raw(value) {
  return typeof value === "string" ? esc(value) : esc(JSON.stringify(value, null, 2));
}

function replayLab() {
  const demo = state.data.backend === "demo";
  const records = (state.data.replays || []).map(record => `
    <article class="replay-item"><h3>${esc(record.case_name || "Regression replay")}</h3>
      <p>${when(record.created_at)}</p><div class="replay-pair">
        ${replayResult("Baseline", record.baseline)}
        ${replayResult("Proposed", record.proposed)}
      </div>${record.control?.status === "passed" || record.control?.status === "failed"
        ? replayResult("Clean control", record.control)
        : "<p>Clean control evidence unavailable.</p>"}
      <div class="actions">${button("Draft improvement plan", "replay-proposal", `data-id="${esc(record.id)}"`, "quiet", true)}</div></article>`).join("");
  return hero("Replay lab", "Compare a recorded failure and a proposed change using the same case.",
    demo ? button("Run demo replay", "replay", "", "primary") : "") +
    panel("Replay history", records || placeholder("No replays yet", demo ? "Run the demo replay to compare both outcomes." : "Recorded comparisons will appear here."));
}

function replayResult(label, result) {
  return `<section class="replay-result"><h3>${label}${Number.isFinite(result?.passed) ? ` · ${result.passed}/${result.total} passed` : ""}</h3>
    ${Array.isArray(result?.checks) ? showChecks(result.checks) : `<pre>${raw(result)}</pre>`}</section>`;
}

function healthCounts(title, values) {
  const entries = Object.entries(values || {}).filter(([, count]) => count);
  return panel(title, entries.length ? `<dl class="health-counts">${entries.map(([name, count]) => `
    <div><dt>${esc(statusLabels[name]?.[0] || eventLabels[name] || human(name))}</dt><dd>${esc(count)}</dd></div>`).join("")}</dl>`
    : placeholder("No activity", "Counts appear as work is recorded."));
}

function timing(value) {
  if (!Number.isFinite(value)) return "—";
  return value < 1000 ? `${Math.round(value)} ms` : `${(value / 1000).toFixed(1)} s`;
}

function healthView() {
  const metrics = state.metrics;
  const headline = hero("Health", "Worker, verification, and stage timing from the controller.",
    button("Refresh", "refresh-metrics", "", "secondary"));
  const error = state.metricsError ? `<div class="error-card" role="alert">${esc(state.metricsError)}</div>` : "";
  if (!metrics) return headline + (error || panel("Controller status", placeholder("Loading metrics…", "Checking the worker and the evidence store.")));
  const worker = metrics.worker || {};
  const checks = metrics.checks || {};
  const checksRows = {
    receipts: checks.receipts, passed: checks.passed, failed: checks.failed,
    "missing regression evidence": checks.missing_regressions,
  };
  const stages = Array.isArray(metrics.stages) ? metrics.stages : [];
  const history = stages.length ? `<div class="table-wrap"><table><thead><tr>
    <th scope="col">Stage</th><th scope="col">Samples</th><th scope="col">Mean</th><th scope="col">Max</th>
    </tr></thead><tbody>${stages.map(stage => `<tr><th scope="row">${esc(eventLabels[stage.stage] || human(stage.stage))}</th>
      <td>${esc(stage.count)}</td><td>${timing(stage.mean_ms)}</td><td>${timing(stage.max_ms)}</td></tr>`).join("")}</tbody></table></div>`
    : placeholder("No stage timings", "Timing appears after work has run.");
  return headline + error + `<div class="stack">
    <div class="dashboard health-grid">
      ${panel("Worker", `<div class="project-body"><div class="actions">${pill(worker.active ? "build" : "waiting", true)}
        <span>${worker.active ? "Executing a stage" : "No stage executing"}</span></div>
        <div class="meta"><span>Last tick ${worker.last_tick ? when(worker.last_tick) : "not recorded"}</span></div>
        ${worker.last_error ? `<p class="health-error"><strong>Last error</strong> ${esc(worker.last_error)}</p>` : ""}</div>`)}
      ${panel("Verification receipts", `<dl class="health-counts">${Object.entries(checksRows).map(([key, value]) => `
        <div><dt>${human(key)}</dt><dd>${esc(value ?? "—")}</dd></div>`).join("")}</dl>`)}
      ${healthCounts("Runs by state", metrics.runs)}
      ${healthCounts("Projects by state", metrics.projects)}
    </div>
    ${panel("Stage timing", history)}
    ${healthCounts("Recorded events", metrics.event_counts)}
  </div>`;
}

function render() {
  document.querySelector("#view-label").textContent = titles[state.view];
  for (const nav of document.querySelectorAll(".nav [data-view]")) {
    const current = nav.dataset.view === state.view;
    nav.classList.toggle("active", current);
    if (current) nav.setAttribute("aria-current", "page");
    else nav.removeAttribute("aria-current");
  }
  const dot = document.querySelector("#connection-dot");
  dot.className = state.error ? "offline" : state.loaded ? "online" : "";
  document.querySelector("#connection-label").textContent = state.error ? "Connection interrupted" : state.loaded ? "Connected" : "Connecting";
  document.querySelector("#backend-label").textContent = state.data.backend === "demo" ? "Demo mode" : state.data.backend === "live" ? "Live mode" : "Connecting";

  const views = {overview: workspace, projects: projectList, runs: runList, replay: replayLab, health: healthView};
  const markup = state.loaded ? views[state.view]() : hero("Factory cockpit", "Loading the workspace…");
  const fault = state.error ? `<div class="error-card" role="alert">${esc(state.error)} ${button("Reconnect", "refresh", "", "quiet", true)}</div>` : "";
  const updatedMarkup = fault + markup;
  if (page.dataset.markup !== updatedMarkup) {
    const focused = page.contains(document.activeElement) ? document.activeElement : null;
    const focusData = focused ? {...focused.dataset} : null;
    const focusId = focused?.id;
    page.innerHTML = updatedMarkup;
    page.dataset.markup = updatedMarkup;
    const replacement = focusId ? document.getElementById(focusId) : focusData?.act
      ? Array.from(page.querySelectorAll("[data-act]")).find(node => node.dataset.act === focusData.act &&
        node.dataset.id === focusData.id && node.dataset.name === focusData.name) : null;
    replacement?.focus({preventScroll: true});
  }
}

async function refresh() {
  const request = ++state.refreshId;
  try {
    const data = await api("/api/state");
    if (state.refreshId !== request) return;
    state.data = data;
    state.error = "";
    state.loaded = true;
  } catch (error) {
    if (state.refreshId !== request) return;
    state.error = error.message;
  }
  render();
  if (state.run && inspector.open) await loadRun();
  if (state.view === "health") await refreshMetrics();
}

async function refreshMetrics(force = false) {
  if (state.metricsPending || (!force && Date.now() - state.metricsUpdatedAt < 5000)) return;
  state.metricsPending = true;
  try {
    state.metrics = await api("/api/metrics");
    state.metricsError = "";
  } catch (error) {
    state.metricsError = error.message;
  } finally {
    state.metricsPending = false;
    state.metricsUpdatedAt = Date.now();
    if (state.view === "health") render();
  }
}
function dialogHeader(title, subtitle = "", inspectorMode = false) {
  return `<div class="dialog-head${inspectorMode ? " inspector-head" : ""}">
    <div><h2 id="${inspectorMode ? "inspector" : "dialog"}-heading">${title}</h2>${subtitle ? `<p>${subtitle}</p>` : ""}</div>
    <button class="close" type="button" data-act="${inspectorMode ? "close-inspector" : "close-dialog"}" aria-label="Close">×</button>
  </div>`;
}

function openDialog(title, subtitle, body) {
  dialog.innerHTML = dialogHeader(title, subtitle) + `<div class="dialog-body">${body}</div>`;
  if (!dialog.open) dialog.showModal();
}

function skillsMarkup(profile) {
  const skills = profile?.skills || [];
  if (!skills.length) return "";
  return `<ul class="skill-list">${skills.map(skill => `<li>${esc(skill.name)}
    ${skill.roles?.length ? `<span>${esc(skill.roles.join(", "))}</span>` : ""}
    ${skill.digest ? `<code>${esc(skill.digest)}</code>` : ""}</li>`).join("")}</ul>`;
}

function projectForm(project = null, copy = false) {
  const editing = project && !copy;
  const mode = copy ? "pr" : project?.mode || "auto";
  const title = editing ? "Edit plan" : copy ? "Use this plan" : "New project";
  const tasks = project?.tasks || [];
  const demo = state.data.backend === "demo";
  const profiles = state.data.profiles || [];
  const optionalProfile = !editing && profiles.length
    ? `<div class="field-group"><label for="project-profile">Execution profile</label>
      <select id="project-profile" name="profile" aria-describedby="profile-skills">${profiles.map(profile => `
        <option value="${esc(profile.id)}"${profile.id === (project?.profile || "default") ? " selected" : ""}>${esc(profile.title || profile.id)}</option>`).join("")}</select>
      <div class="help" id="profile-skills"></div></div>` : "";
  const optionalIntake = !demo && state.data.issue_intake_available
    ? '<label class="choice" id="issue-intake-option"><input type="checkbox" name="issue_intake"> Use labeled GitHub issues</label>'
    : "";
  const chooser = editing ? "" : `
    <div class="field-group"><label for="project-mode">Mode</label><select id="project-mode" name="mode" aria-describedby="mode-help">
      ${Object.entries(modeLabels).map(([value, label]) => `<option value="${value}"${mode === value ? " selected" : ""}>${label}</option>`).join("")}
    </select><p class="help" id="mode-help"></p></div>
    <label class="choice" id="stack-option"><input type="checkbox" name="stack"${project?.stack || (copy && tasks.length > 1) ? " checked" : ""}> Allow stacked draft PRs</label>
    ${optionalIntake}`;
  const budgets = editing ? "" : `
    <fieldset><legend>Project limits</legend><div class="form-grid">
      <label>Tasks<input name="max_tasks" type="number" min="1" max="30" value="${esc(project?.max_tasks ?? 3)}" required></label>
      <label>Challenge rounds<input name="max_rounds" type="number" min="0" max="8" value="${esc(project?.max_rounds ?? 3)}" required></label>
      <label>Minutes<input name="max_minutes" type="number" min="1" max="1440" value="${esc(project?.max_minutes ?? 15)}" required></label>
    </div></fieldset>`;
  const intro = editing ? `Changes create a new revision of ${esc(project.title)}.` : "Review the plan before any work starts.";
  const useSample = !editing && !copy && demo;
  openDialog(title, intro, `
  <form id="project-form" data-edit="${editing ? esc(project.id) : ""}">
    <label>Project name<input name="title" maxlength="120" placeholder="Order processing improvements" value="${esc(project?.title)}" required></label>
    <label>Goal<textarea name="goal" maxlength="2000" placeholder="What should the factory deliver?" required>${esc(project?.goal)}</textarea></label>
    ${chooser}
    ${optionalProfile}
    ${useSample ? '<label class="choice"><input type="checkbox" name="sample" checked> Use sample tasks</label>' : ""}
    <div id="task-fields"${useSample ? " hidden" : ""}>
      <div id="task-edit" class="task-edit">${tasks.map(task => taskFields(task)).join("") || (!useSample ? taskFields() : "")}</div>
      ${button("+ Add task", "add-task", "", "quiet", true)}
      ${!editing && state.data.planner_available ? `<div class="field-group">${button("Suggest tasks", "suggest-tasks")}
        <p class="help">Calls the configured planner and replaces the draft tasks for your review.</p></div>` : ""}
    </div>
    ${budgets}
    <p class="form-error" role="alert"></p>
    <div class="form-actions">${button("Cancel", "close-dialog")}<button class="button button-primary" type="submit">${editing ? "Save revision" : "Create plan"}</button></div>
  </form>`);
  updateMode();
  updateProfile();
}

function updateProfile() {
  const form = document.querySelector("#project-form");
  if (form?.elements.profile) {
    form.querySelector("#profile-skills").innerHTML = skillsMarkup(profileFor(form.elements.profile.value));
  }
}

function taskFields(task = {}, removable = true) {
  return `<fieldset class="task-inputs"><legend>Task</legend>
    <div class="task-edit-head"><label>Key<input name="task-key" maxlength="64" placeholder="totals" value="${esc(task.key)}"></label>
    ${removable ? button("Remove", "remove-task", "", "quiet", true) : ""}</div>
    <label>Title<input name="task-title" maxlength="160" value="${esc(task.title)}" placeholder="Handle empty order totals"></label>
    <label>Description<textarea name="task-description" maxlength="2000" placeholder="Include an expected behavior or acceptance check.">${esc(task.description)}</textarea></label>
    <label>Files and folders to edit<textarea name="task-write-paths" maxlength="6500" placeholder="One repository path per line">${esc(task.write_paths?.join("\n"))}</textarea></label>
    <label>Dependency keys<input name="task-depends" placeholder="totals, names" value="${esc(task.depends?.join(", "))}"></label>
  </fieldset>`;
}

function intakeForm(project) {
  const demo = state.data.backend === "demo";
  openDialog("Add intake task", esc(project.title), `
    <form id="intake-form" data-id="${esc(project.id)}">
      <div><label>Source reference<input name="source" placeholder="issue-42" maxlength="120" required aria-describedby="source-help"></label>
        <p class="help field-help" id="source-help">Use a stable reference. Submitting the same source twice returns the original task.</p></div>
      ${demo ? '<p class="help">The demo accepts totals, names, and tags. Use a key outside this project’s existing tasks.</p>' : ""}
      <div class="task-edit">${taskFields({}, false)}</div>
      <p class="form-error" role="alert"></p>
      <div class="form-actions">${button("Cancel", "close-dialog")}<button class="button button-primary" type="submit">Queue task</button></div>
    </form>`);
}

function updateMode() {
  const form = document.querySelector("#project-form");
  if (!form?.elements.mode) return;
  const [copy, canStack] = {
    plan: ["Prepare a plan you can review and reuse.", false],
    pr: ["Deliver a single draft PR or a finite stack.", true],
    auto: ["Queue approved work and advance eligible tasks automatically.", true],
  }[form.elements.mode.value];
  form.querySelector("#mode-help").textContent = copy;
  const option = form.querySelector("#stack-option");
  option.hidden = !canStack;
  form.elements.stack.disabled = !canStack;
  if (form.elements.issue_intake) {
    const canIntake = form.elements.mode.value === "auto";
    form.querySelector("#issue-intake-option").hidden = !canIntake;
    form.elements.issue_intake.disabled = !canIntake;
  }
}

function confirmApproval(project) {
  const planOnly = project.mode === "plan";
  const profile = profileFor(project.profile);
  openDialog(`Approve revision ${esc(project.revision)}`, esc(project.title), `
    <form id="approval-form" data-id="${esc(project.id)}" data-revision="${esc(project.revision)}">
      <p>${planOnly ? "Save approval for this planning revision."
        : `Authorize ${esc(modeLabels[project.mode])} with up to ${esc(project.max_tasks)} tasks, ${esc(project.max_rounds)} review rounds, and ${esc(project.max_minutes)} minutes.`}</p>
      ${planOnly ? "" : `<p class="help">${state.data.backend === "demo"
        ? "The demo uses real Git commits and checks. Draft publication is simulated."
        : "The controller may publish verified draft PRs within this project scope."}</p>`}
      ${project.mode === "auto" && state.data.issue_intake_available ? `<p class="help">Labeled GitHub issue intake is ${project.issue_intake ? "enabled" : "disabled"}.</p>` : ""}
      ${!planOnly && state.data.required_ci?.length ? `<fieldset><legend>Required GitHub checks</legend>
        <ul>${state.data.required_ci.map(rule => `<li>${esc(rule.name)} · App ${esc(rule.app_id)}</li>`).join("")}</ul>
        <p>Failed checks may use the approved repair rounds.</p></fieldset>` : ""}
      ${project.routing ? `<fieldset><legend>Codex subscription models</legend>${Object.entries(project.routing.roles).map(([role, choice]) =>
        `<p>${esc(role === "repair" ? "One repair round" : role)} · ${esc(choice.model)} (${esc(choice.route)})</p>`).join("")}</fieldset>` : ""}
      ${profile && !planOnly ? `<fieldset><legend>Execution profile</legend><p>${esc(profile.title || profile.id)}</p>${skillsMarkup(profile)}</fieldset>` : ""}
      <p class="form-error" role="alert"></p>
      <div class="form-actions">${button("Cancel", "close-dialog")}<button class="button button-primary" type="submit">${planOnly ? "Approve revision" : "Approve and start"}</button></div>
    </form>`);
}

function projectControl(project, action) {
  const stopping = action === "stop";
  openDialog(stopping ? "Stop this project?" : "Renew project budget", esc(project.title), `
    <form id="project-control-form" data-id="${esc(project.id)}" data-action="${action}">
      ${stopping ? "<p>Stop intake and cancel queued and running tasks. Published drafts and run evidence remain available.</p>"
        : `<p>Start a new time window from now. Runs held only by the expired budget can proceed when the project is active.</p>
        <label>Minutes<input name="minutes" type="number" min="1" max="1440" value="${esc(project.max_minutes)}" required></label>`}
      <p class="form-error" role="alert"></p>
      <div class="form-actions">${button("Cancel", "close-dialog")}<button class="button button-${stopping ? "danger" : "primary"}" type="submit">${stopping ? "Stop project" : "Renew budget"}</button></div>
    </form>`);
}

function guide() {
  const demo = state.data.backend === "demo";
  openDialog("Review guide", demo ? "Cloud demo workspace" : "Factory workspace", `<ol class="guide">
    <li><strong>${demo ? "Load the demo project." : "Create a project."}</strong><p>${demo ? "From Overview, select Load demo project. It prepares a sample plan with three tasks." : "Choose Plan only, PR mode, or Auto mode and set your limits."}</p></li>
    <li><strong>Review and approve the plan.</strong><p>The next eligible task starts after you approve the revision in PR or Auto mode.</p></li>
    <li><strong>Inspect a run.</strong><p>Open a task to see its base and candidate commits, review rounds, verification records, and diff.</p></li>
    <li><strong>Review the drafts.</strong><p>${demo ? "Use Demo merge to unblock a dependent task. The demo leaves external repositories alone." : "Open the draft in GitHub and make the final merge decision there."}</p></li>
    <li><strong>Compare a replay.</strong><p>Open Replay lab to see how a proposed workflow change compares on a recorded case.</p></li>
  </ol>`);
}

function defaultProject() {
  return {
    title: "Order processing improvements",
    goal: "Fix empty-order totals, complete customer initials, and normalize tags.",
    mode: "auto", stack: false, max_tasks: 3, max_rounds: 3, max_minutes: 15,
  };
}

function showChecks(checks) {
  return `<ul class="check-list">${checks.map(check => `<li>
    <span>${esc(check.name)}</span><span class="outcome ${check.code === 0 ? "pass" : "fail"}">${check.code === 0 ? "Pass" : check.code === 124 ? "Timed out" : "Fail"}</span>
  </li>`).join("")}</ul>`;
}

function eventEntry(item, index) {
  const kind = String(item.kind || "");
  const label = eventLabels[kind] || human(kind) || "Event";
  const data = item.data;
  const hasEvidence = data !== undefined && data !== null && (typeof data !== "object" || Object.keys(data).length);
  const checks = Array.isArray(data?.base) && Array.isArray(data?.candidate) ? `<div class="replay-pair check-pair">
    <section><h4>Base</h4>${showChecks(data.base)}</section>
    <section><h4>Candidate</h4>${showChecks(data.candidate)}</section>
  </div>` : "";
  const finding = data?.finding ? `<p class="finding">${esc(data.finding)}</p>` : "";
  const response = data?.rebuttal ? `<p><strong>Builder reply</strong> ${esc(data.rebuttal)}</p>` : "";
  const builderUrl = kind === "session" ? linkUrl(data?.url) : null;
  const builderId = host?.openSession && builderUrl ? sessionId(builderUrl) : null;
  const builderLink = builderId
    ? button("Open builder chat", "open-session", `data-id="${esc(builderId)}"`, "quiet", true)
    : builderUrl && !host
      ? `<a class="text-link" target="_blank" rel="noopener noreferrer" href="${esc(builderUrl)}">Open builder chat</a>`
      : "";
  return `<li>
    <div class="event-top"><strong>${esc(label)}</strong><time>${when(item.created_at)}</time></div>
    ${item.message ? `<p>${esc(item.message)}</p>` : ""}
    ${finding}${response}${checks}${builderLink}
    ${hasEvidence ? `<details class="evidence" data-index="${index}"><summary>Evidence</summary><pre>${raw(data)}</pre></details>` : ""}
  </li>`;
}

function inspectorContent() {
  const detail = state.detail;
  const run = detail.run;
  const project = projectById(run.project_id);
  const id = `data-id="${esc(run.id)}"`;
  const btn = (label, command, style = "secondary") =>
    button(label, "run-action", `${id} data-action="${command}" data-attempt="${esc(run.attempt ?? 0)}"`, style, true);
  const controls = [];
  if (!run.worker_fence && ["queued", "build", "verify", "review", "needs_you"].includes(run.state)) {
    controls.push(btn("Take over", "takeover"), btn("Cancel run", "cancel", "danger"));
  }
  if (!run.worker_fence && !run.repository_reserved && project?.status !== "complete" && ["needs_you", "taken_over", "cancelled"].includes(run.state)) {
    controls.push(btn("Retry run", "retry"));
  }
  const workspace = !run.worker_fence && run.state === "taken_over"
    ? detail.events.findLast(event => event.kind === "taken_over" && event.data?.workspace)?.data.workspace
    : null;
  if (workspace) controls.push(btn("Verify edited workspace", "reverify", "primary"));
  if (run.repository_reserved && !run.worker_fence) controls.push(btn("Release editing access", "release"));
  if (run.state === "draft" && state.data.backend === "demo") controls.push(btn("Demo merge", "merge", "primary"));
  if (["draft", "awaiting_ci"].includes(run.state) && state.data.backend === "live") controls.push(btn("Sync GitHub", "sync"));
  const pr = run.pr;
  const receipt = state.data.backend === "demo" && pr ? `/api/drafts/${encodeURIComponent(run.id)}` : null;
  const prUrl = state.data.backend === "live" ? linkUrl(pr?.url) : null;
  const sessionUrl = linkUrl(run.session_url);
  const nativeSession = host ? sessionId(run.session_url) : null;
  const reviewable = !pr?.ci_required || (pr.ci === "passed" && pr.commit === run.candidate_sha);
  const reviewUrl = reviewable && linkUrl(pr?.review_session_url);
  const nativeReview = reviewable && host && (pr?.review_session_id || sessionId(pr?.review_session_url));
  const actionLink = (href, label) => `<a class="button button-secondary button-small" target="_blank" rel="noopener noreferrer" href="${esc(href)}">${label}</a>`;
  if (prUrl && host?.openExternal) controls.push(button("Open GitHub PR", "open-external", `data-id="${esc(prUrl)}"`, "secondary", true));
  else if (prUrl && !host) controls.push(actionLink(prUrl, "Open GitHub PR"));
  if (receipt) controls.push(host ? button("Open draft receipt", "draft-receipt", id, "secondary", true)
    : actionLink(receipt, "Open draft receipt"));
  if (nativeSession && host?.openSession) controls.push(button("Open session", "open-session", `data-id="${esc(nativeSession)}"`, "secondary", true));
  else if (sessionUrl && !host) controls.push(actionLink(sessionUrl, "Open session"));
  if (nativeReview && host?.openSession) controls.push(button("Review in Omnigent", "open-session", `data-id="${esc(nativeReview)}"`, "primary", true));
  else if (reviewUrl && !host) controls.push(actionLink(reviewUrl, "Review in Omnigent"));
  const verifications = detail.events.filter(event => event.kind === "verification" && event.data?.base_sha === run.base_sha);
  const recordedCandidates = new Set(verifications.map(event => event.data.candidate_sha));
  if (["draft", "merged", "needs_you"].includes(run.state) && recordedCandidates.has(run.candidate_sha) && recordedCandidates.size > 1) {
    controls.push(button("Replay candidates", "replay", id, "secondary", true));
  }
  const commits = [["Base commit", run.base_sha], ["Candidate commit", run.candidate_sha]].map(([label, sha]) =>
    `<div><span>${label}</span><code>${esc(sha || "Pending")}</code></div>`).join("");
  const verification = verifications.findLast(event => event.data.candidate_sha === run.candidate_sha)?.data;
  const evidenceCount = Array.isArray(verification?.candidate) ? verification.candidate.length : 0;
  const passing = evidenceCount ? verification.candidate.filter(check => check.code === 0).length : 0;
  const missing = verification?.missing_regressions?.length || 0;
  const evidenceKinds = ["verify", "verification", "check", "review", "challenge", "rebuttal"];
  const evidenceEvents = detail.events.map((event, index) => ({event, index})).filter(({event}) =>
    state.eventFilter === "all" || evidenceKinds.includes(event.kind));
  const task = project?.tasks.find(item => item.key === run.task_key);
  const position = task ? taskPosition(project, task) : {status: run.state};
  return dialogHeader(esc(run.title || "Run details"),
    `${esc(project?.title || "Project")} · Run ${esc(run.id)}`, true) +
    `<div class="inspector-body">
      <div class="inspector-top"><div class="actions">${pill(position.status)}${run.round > 0 ? `<span class="seq">${esc(run.round)} challenge ${run.round === 1 ? "round" : "rounds"}</span>` : ""}</div>
        <div class="actions">${controls.join("")}</div></div>
      ${run.error ? `<div class="error-card" role="alert">${esc(run.error)}</div>` : ""}
      ${run.worker_fence ? '<p class="help">The controller has paused dispatch until worker termination is confirmed.</p>' : ""}
      ${position.reason ? `<p class="help">${esc(position.reason)}</p>` : ""}
      ${workspace ? `<section class="replay-result"><h3>Editable workspace</h3><code>${esc(workspace)}</code></section>` : ""}
      <div class="commit-grid">${commits}</div>
      ${evidenceCount ? `<div class="check-summary"><strong>Current candidate</strong> <span class="outcome ${passing === evidenceCount ? "pass" : "fail"}">${passing}/${evidenceCount} checks passed</span></div>` : ""}
      ${missing ? `<p class="error-card">${missing} required ${missing === 1 ? "regression" : "regressions"} still need fail-to-pass proof.</p>` : ""}
      ${pr ? `<section class="replay-result"><h3>${state.data.backend === "demo" ? "Simulated draft PR" : "GitHub draft PR"}${pr.number ? ` #${esc(pr.number)}` : ""}</h3>
        ${pr.title ? `<p>${esc(pr.title)}</p>` : ""}<div class="meta">${pr.head && pr.base ? `<code>${esc(pr.head)} → ${esc(pr.base)}</code>` : ""}
        ${pr.ci ? `<span>CI · ${typeof pr.ci === "string" ? esc(pr.ci) : raw(pr.ci)}</span>` : ""}</div>
        ${pr.ci_checks?.length ? `<ul>${pr.ci_checks.map(check => `<li>${esc(check.name)} · ${esc(check.state)}</li>`).join("")}</ul>` : ""}
        ${pr.review_error ? `<p class="help">${esc(pr.review_error)}</p>` : ""}</section>` : ""}
      <section><div class="section-head"><h3>Run timeline</h3><div class="actions event-filters" aria-label="Filter timeline">
        ${[["all", "All events"], ["evidence", "Checks and review"]].map(([value, label]) => button(label, "event-filter",
          `data-name="${value}" aria-pressed="${state.eventFilter === value}"`, "quiet", true)).join("")}</div></div>
        ${evidenceEvents.length ? `<ol class="timeline">${evidenceEvents.map(({event, index}) => eventEntry(event, index)).join("")}</ol>`
          : '<p class="help">No matching events have been recorded.</p>'}</section>
      ${detail.preview_diff ? `<section><h3>Candidate diff</h3><pre class="diff">${esc(detail.preview_diff)}</pre></section>` : ""}
    </div>`;
}

function renderInspector() {
  if (!state.run || !inspector.open || !state.detail) return;
  const markup = inspectorContent();
  if (inspector.dataset.markup === markup) return;
  const opened = new Set(Array.from(inspector.querySelectorAll("details[open]"), node => node.dataset.index));
  const focused = inspector.contains(document.activeElement) ? {...document.activeElement.dataset} : null;
  const scrollPosition = inspector.scrollTop;
  inspector.innerHTML = markup;
  inspector.dataset.markup = markup;
  inspector.scrollTop = scrollPosition;
  for (const element of inspector.querySelectorAll("details")) element.open = opened.has(element.dataset.index);
  if (focused?.act) {
    Array.from(inspector.querySelectorAll("[data-act]"))
      .find(node => node.dataset.act === focused.act && node.dataset.action === focused.action)
      ?.focus({preventScroll: true});
  }
}

async function loadRun() {
  const id = state.run;
  const request = ++state.runRequest;
  try {
    const detail = await api(`/api/runs/${encodeURIComponent(id)}`);
    if (state.run !== id || request !== state.runRequest) return;
    state.detail = detail;
    renderInspector();
  } catch (error) {
    if (state.run !== id || request !== state.runRequest) return;
    if (state.detail) return;
    inspector.innerHTML = dialogHeader("Run details", "", true) +
      `<div class="inspector-body"><p class="error-card" role="alert">${esc(error.message)}</p></div>`;
  }
}

async function openRun(id) {
  state.run = id;
  state.eventFilter = "all";
  state.detail = null;
  changeUrl();
  inspector.dataset.markup = "";
  inspector.innerHTML = dialogHeader("Run details", "", true) + '<div class="inspector-body"><p>Loading run…</p></div>';
  if (!inspector.open) inspector.showModal();
  await loadRun();
}

let noticeTimeout;
function message(value, error = false) {
  clearTimeout(noticeTimeout);
  notice.textContent = value;
  notice.classList.toggle("error", error);
  noticeTimeout = setTimeout(() => { notice.textContent = ""; }, 4200);
}

async function change(buttonElement, effect, targetForm = null) {
  if (state.busy) return;
  state.busy = true;
  if (buttonElement) buttonElement.disabled = true;
  if (targetForm) targetForm.querySelector(".form-error").textContent = "";
  try {
    await effect();
    await refresh();
  } catch (error) {
    if (targetForm) targetForm.querySelector(".form-error").textContent = error.message;
    else message(error.message, true);
  } finally {
    state.busy = false;
    if (buttonElement) buttonElement.disabled = false;
  }
}

function formTasks(form) {
  const fields = Array.from(form.querySelectorAll(".task-inputs"));
  if (!fields.length) throw new Error("Add at least one task.");
  return fields.map(group => {
    const get = name => group.querySelector(`[name="${name}"]`).value.trim();
    const key = get("task-key");
    const title = get("task-title");
    const description = get("task-description");
    const depends = get("task-depends").split(",").map(key => key.trim()).filter(Boolean);
    if (!key || !title || !description) throw new Error("Each task needs a key, title, and description.");
    if (!/^[a-z][a-z0-9-]{0,31}$/.test(key)) throw new Error("A task key starts with a lowercase letter and uses up to 32 lowercase letters, digits, or hyphens.");
    const write_paths = get("task-write-paths").split("\n").map(path => path.trim()).filter(Boolean);
    return {key, title, description, depends, ...(write_paths.length ? {write_paths} : {})};
  });
}

document.addEventListener("submit", event => {
  const form = event.target;
  event.preventDefault();
  if (form.id === "project-form") {
    change(event.submitter, async () => {
      const values = new FormData(form);
      const body = {title: values.get("title").trim(), goal: values.get("goal").trim()};
      if (!body.title || !body.goal) throw new Error("Enter a project name and goal.");
      if (!values.has("sample")) body.tasks = formTasks(form);
      if (form.dataset.edit) {
        await api(`/api/projects/${encodeURIComponent(form.dataset.edit)}/plan`, "PATCH", body);
        dialog.close();
        message("Plan revision saved.");
        return;
      }
      body.mode = values.get("mode");
      body.stack = values.has("stack");
      if (values.has("profile")) body.profile = values.get("profile");
      if (state.data.issue_intake_available) body.issue_intake = values.has("issue_intake");
      for (const key of ["max_tasks", "max_rounds", "max_minutes"]) body[key] = Number(values.get(key));
      const {id} = await api("/api/projects", "POST", body);
      dialog.close();
      showView("projects", id);
      message("Project plan created.");
    }, form);
  }
  if (form.id === "approval-form") {
    change(event.submitter, async () => {
      await api(`/api/projects/${encodeURIComponent(form.dataset.id)}/action`, "POST",
        {action: "approve", revision: Number(form.dataset.revision)});
      dialog.close();
      message("Plan revision approved.");
    }, form);
  }
  if (form.id === "run-confirm-form") {
    change(event.submitter, async () => {
      const action = form.dataset.action;
      const body = action === "release" ? {action, attempt: Number(form.dataset.attempt)} : {action};
      await api(`/api/runs/${encodeURIComponent(form.dataset.id)}/action`, "POST", body);
      dialog.close();
      message("Run updated.");
    }, form);
  }
  if (form.id === "intake-form") {
    change(event.submitter, async () => {
      const source = new FormData(form).get("source").trim();
      if (!source) throw new Error("Enter a source reference.");
      const [task] = formTasks(form);
      const result = await api(`/api/projects/${encodeURIComponent(form.dataset.id)}/intake`, "POST", {source, task});
      dialog.close();
      message(result.duplicate ? `Already received as ${result.task_key}.` : "Intake task queued.");
    }, form);
  }
  if (form.id === "project-control-form") {
    change(event.submitter, async () => {
      const {id, action} = form.dataset;
      const body = {action};
      if (action === "renew") body.minutes = Number(form.elements.minutes.value);
      await api(`/api/projects/${encodeURIComponent(id)}/action`, "POST", body);
      dialog.close();
      message(action === "renew" ? "Project budget renewed." : "Project stopped.");
    }, form);
  }
});

document.addEventListener("change", event => {
  const target = event.target;
  if (target.id === "run-filter") {
    state.filter = target.value;
    render();
  }
  if (target.name === "mode") updateMode();
  if (target.name === "profile") updateProfile();
  if (target.name === "sample") {
    document.querySelector("#task-fields").hidden = target.checked;
    if (!target.checked && !document.querySelector(".task-inputs")) {
      document.querySelector("#task-edit").insertAdjacentHTML("beforeend", taskFields());
    }
  }
});

document.addEventListener("click", event => {
  const control = event.target.closest("button");
  if (!control || control.disabled) return;
  const {act, view, id, name, action} = control.dataset;
  if (view) showView(view);
  if (control.id === "show-guide") guide();
  switch (act) {
    case "new": projectForm(); break;
    case "view": showView(name); break;
    case "project": showView("projects", id); break;
    case "run": openRun(id); break;
    case "close-dialog": dialog.close(); break;
    case "close-inspector": inspector.close(); break;
    case "event-filter":
      state.eventFilter = name;
      renderInspector();
      inspector.querySelector(`[data-act="event-filter"][data-name="${name}"]`)?.focus({preventScroll: true});
      break;
    case "add-task": document.querySelector("#task-edit").insertAdjacentHTML("beforeend", taskFields()); break;
    case "remove-task": control.closest(".task-inputs").remove(); break;
    case "edit": projectForm(projectById(id)); break;
    case "use-plan": projectForm(projectById(id), true); break;
    case "intake": intakeForm(projectById(id)); break;
    case "approve": confirmApproval(projectById(id)); break;
    case "project-stop": projectControl(projectById(id), "stop"); break;
    case "project-renew": projectControl(projectById(id), "renew"); break;
    case "refresh-metrics": refreshMetrics(true); break;
    case "open-session":
    case "open-external":
      Promise.resolve().then(() => act === "open-session" ? host.openSession(id) : host.openExternal(id))
        .catch(error => message(error.message, true));
      break;
    case "draft-receipt":
      change(control, async () => {
        const receipt = await api(`/api/drafts/${encodeURIComponent(id)}`);
        openDialog("Draft receipt", "", `<pre class="diff">${raw(receipt)}</pre>`);
      });
      break;
    case "demo":
      change(control, async () => {
        const result = await api("/api/projects", "POST", defaultProject());
        showView("projects", result.id);
        message("Demo plan loaded.");
      });
      break;
    case "project-action":
      change(control, async () => {
        await api(`/api/projects/${encodeURIComponent(id)}/action`, "POST", {action});
        message(action === "pause" ? "Project queue paused." : "Project queue resumed.");
      });
      break;
    case "suggest-tasks": {
      const form = control.closest("form");
      change(control, async () => {
        const values = new FormData(form);
        const body = {
          title: values.get("title").trim(), goal: values.get("goal").trim(),
          mode: values.get("mode"), stack: values.has("stack"), max_tasks: Number(values.get("max_tasks")),
          profile: values.get("profile") || "default",
        };
        if (!body.title || !body.goal) throw new Error("Enter a project name and goal so the planner has context.");
        const suggestion = await api("/api/plan/suggest", "POST", body);
        if (form.isConnected && dialog.open) {
          form.querySelector("#task-edit").innerHTML = suggestion.tasks.map(task => taskFields(task)).join("");
          message(`${suggestion.tasks.length} suggested tasks loaded. Review them before saving the plan.`);
        }
      }, form);
      break;
    }
    case "run-action":
      if (["cancel", "takeover", "merge", "release"].includes(action)) {
        const [heading, body, label] = {
          cancel: ["Cancel this run?", "Cancellation stops this attempt. You can retry the task later.", "Cancel run"],
          takeover: ["Take over this run?", "The controller stops the agent and waits for it to release the write lease.", "Take over"],
          merge: ["Merge this demo draft?", "Simulate a human merge in the fixture repository. Eligible dependent tasks can then start.", "Demo merge"],
          release: ["Release the repository?", "Stop editing before releasing access. Factory keeps the checkout for later review.", "Release editing access"],
        }[action];
        openDialog(heading, "", `<form id="run-confirm-form" data-id="${esc(id)}" data-action="${action}" data-attempt="${esc(control.dataset.attempt)}">
          <p>${body}</p><p class="form-error" role="alert"></p><div class="form-actions">${button("Go back", "close-dialog")}
          <button type="submit" class="button button-primary">${label}</button></div></form>`);
      } else {
        change(control, async () => {
          await api(`/api/runs/${encodeURIComponent(id)}/action`, "POST", {action});
          message({retry: "Run queued for retry.", sync: "GitHub status refreshed.", reverify: "Edited workspace queued for verification."}[action]);
        });
      }
      break;
    case "replay":
      change(control, async () => {
        await api("/api/replay", "POST", id ? {run_id: id} : {});
        if (id) {
          inspector.close();
          showView("replay");
        }
        message("Replay recorded.");
      });
      break;
    case "replay-proposal":
      change(control, async () => {
        const proposal = await api(`/api/replays/${encodeURIComponent(id)}/proposal`, "POST", {});
        showView("projects", proposal.id);
        message("Improvement plan drafted for review.");
      });
      break;
    case "refresh": refresh(); break;
  }
});

inspector.addEventListener("close", () => {
  state.run = null;
  state.detail = null;
  changeUrl();
});

async function start() {
  render();
  await refresh();
  const run = initialUrl.searchParams.get("run");
  if (run) await openRun(run);
  setInterval(() => { if (!document.hidden) refresh(); }, 1800);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
}

start();
