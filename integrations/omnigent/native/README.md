# Factory inside Omnigent

Start from an owned Omnigent chat. Select **Plan work** above the composer. Save the plan next to the chat, inspect its exact revision and repository receipt, and select **Send off**. The **Factory board** sidebar is available to inspect projects and replay.

## Review the workspace in Cockpit

Open **Cockpit** in the sidebar to see open tickets, Factory runs, and active chats grouped by project. **Needs you** shows work waiting for review or a decision. Follow a row to its source, or open **Factory board** for the queue, Claims, Policies, and run evidence.

Choose **Start workspace chat**, keep the session in Orbit without a project, and select an agent and workspace to send your first message. Cockpit reopens that private chat when you return. Messages sent from Cockpit include a short, linked snapshot across your projects. The project filter changes the visible work list. For a prompt that stays within a single project, open that project's Orbit chat.

## Work in Orbit

In the new-session composer, including the one inside a project, choose **Orbit** from the **Chat** menu. Ask your agent to write or revise the plan as you discuss the work. The agent has a session-scoped plan tool in Orbit and each save creates a new draft revision. Open **Review plan**, inspect the tasks and repository, and select **Send off** to approve that revision. **Chat** starts an ordinary session.

In Control, ask why an existing Sendoff is waiting. Orbit reports the approved attempt, saved checkpoint, verification, and review finding. When an edit claim overlaps, Factory keeps the same attempt and continues after the holder releases it. If a builder failed with saved changes, ask Orbit to recover that workspace. Review and reverify the edits from the run, or release editing access when finished. Releasing keeps the checkout on disk.


Orbit's model tools are limited to drafting and status. Approved Sendoffs dispatch research, implementation, and review in separate workers with the tools for their assigned role.

Open **Send offs** for task status, worker links, questions, and approval to publish. When the draft points to the verified commit and its required GitHub checks pass, Orbit shows a **Ready to review** handback above the composer. Managed workers inherit the originating Omnigent project's membership when the Factory service account can read the source. In the sidebar and project conversations, expand the source chat and then a Sendoff to find its workers. Sendoffs waiting for their first worker are listed in **Send offs** and Factory Board. Worker token usage and context appear when the native session reports them.

Each worker shows cumulative model usage, its latest context estimate when available, and the instructions supplied at launch. Cached input is included in cumulative input. The run shows when Factory is executing independent checks or reproducing a failed check. A repair opens a fresh worker on the saved candidate with the actionable review findings.

Use **Send answer** for a worker question or **Retry from saved candidate** when a repair's edit claim was rejected and its candidate is recoverable. Renew the time window if the run asks for more time. The Claims board shows a waiting path while another worker owns it. Workers can request additional paths within the approved plan. Approve a follow-up plan to edit files outside that scope.

Choose **Stop Sendoff** in the selected Sendoff to stop its work. Once workers have stopped, choose **Delete Sendoff** and confirm to permanently remove its Factory run and verification history and managed worker chats. The original chat and any published PR remain available. If worker chat cleanup is interrupted, Factory keeps the run history and hides its worker links until you confirm **Delete Sendoff** again.

Use **Edit plan → Model account** to select a configured included Codex subscription for the build, review, and repair stages. The selection is recorded in the plan revision. Project defaults can use separate routes by role. Account enrollment and execution profiles remain in operator configuration. [Account setup](../../../docs/accounts.md)

Omnigent's web extension V1 supports sidebar pages. The chat add-on uses a small pinned React host overlay for the native placement, with Omnigent controls and its existing mobile drawer. Its authenticated bridge checks the configured Factory owner, browser origin and native chat owner grant before accessing chat work. The sidebar uses the existing opaque, network-disabled extension iframe. [Omnigent browser boundary](https://github.com/omnigent-ai/omnigent/blob/b4d8705dd968b128a50344d66ca866643fd9ef5b/docs/extending/browser_extensions.md)

### Run milestones in Mayhem

In an owned Orbit chat, select **Mayhem** above the composer and describe what you want to build. Agree on milestones with the agent, then open **Send offs** to review the saved goal, tasks, repository, and target branch. Select **Start Mayhem** to approve that revision. For a new project, a plan can group the scaffold and CI setup into one milestone and queue the first feature behind it. Material scope changes require another approved plan.

Factory dispatches ready milestones within the existing limits. Dependent milestones wait for their prerequisites to merge into the target branch. Draft publication and merges use the saved Send off policies. Automatic merges require exact-commit verification, passing configured GitHub checks, and strict branch protection. Selecting **Plan** or **Control** cancels pending milestones and revokes automatic repairs and merges. Work already running can complete verification and leave a draft for review under the saved publication policy.

## Choose a chat mode

The **Chat** menu appears on the new-session composer, including new sessions inside a project. **Chat** is the default. **Orbit** saves `factory_chat_mode=orbit` on the new session. Integrations can read this label to opt into their own workflow. Add additional choices in `web/src/shell/ChatModePicker.tsx` in the host overlay and handle their labels in the corresponding integration.

## Prepare an Omnigent instance

Use Python 3.12, Node 22, and the uv version listed in [Factory CI](../../../.github/workflows/factory-ci.yml). Run these commands from the Factory root:

```sh
OMNI_CHECKOUT="$(mktemp -d)/omnigent"
bash deploy/release/prepare-host.sh "$OMNI_CHECKOUT"
OMNIGENT_SKIP_WEB_UI=true uv sync --project "$OMNI_CHECKOUT" --python 3.12 --frozen --no-dev
uv pip install --python "$OMNI_CHECKOUT/.venv/bin/python" integrations/omnigent integrations/omnigent/native
```

The build fetches the [pinned Omnigent revision](../../../deploy/release/omnigent.ref), applies both Factory overlays, and uses the upstream pnpm lockfile. The web assets live at `$OMNI_CHECKOUT/omnigent/server/static/web-ui`. Use that path as `OMNIGENT_WEB_UI_DIST` when starting the service. The native board wheel registers `jomak.factory-board` for projects, claims and run evidence. Its **Recent sessions** link opens the `jomak.factory` monitor registered by [the Factory integration package](../README.md), which also supports chat staging and managed runners.

Factory board and Policies render from the native Omnigent overlay. The board wheel packages the authenticated API bridge and the extension registration.

Before upgrading, fetch the target Omnigent revision into a separate local clone. Check the ordered overlays against that revision using a disposable Git index. The command reports the first failing patch and Git hunk, or the exact combined tree ID on success.

```sh
python3 integrations/omnigent/native/check_upgrade.py /path/to/omnigent TARGET_SHA
```

For a proposed rebase, pass `--overlay` with the directory containing both updated patches. After a clean check, build the patched host in a separate checkout and run the authenticated browser checks below before choosing a deployment pin.

## Open the authenticated demo

With the Factory Python dependencies installed, put a first-run account password in `FACTORY_NATIVE_ADMIN_PASSWORD` and an independent, at least 20-character internal API password in `FACTORY_NATIVE_API_PASSWORD`. Supply both through private environment settings. Then run:

```sh
integrations/omnigent/native/run-demo.sh "$OMNI_CHECKOUT"
```

Open `http://127.0.0.1:3010` from the same machine and sign in as `factory-operator`. Open an owned chat to use **Plan work** or open the **Factory board** in the sidebar for the projects and replay screens. The script starts both processes and stores the accounts database, session cookie key, Factory runs, and Git objects under `.factory-data/native-demo`. The account password is used for first-time setup. `FACTORY_NATIVE_DATA` selects another data directory. The internal API binds to port 3011 on loopback. The fixture uses Git checkouts, independent checks, scripted model behavior and simulated PRs.

For private browser access via a reverse proxy, set `OMNIGENT_FACTORY_PUBLIC_ORIGIN` to the exact private HTTPS origin. Set `FACTORY_NATIVE_OMNIGENT_BIND` to the listener address required by that proxy. Both inside the sidebar and when following a deep link from chat, control stays in Omnigent.

## Configure the native board for live Factory

Run a private authenticated Omnigent instance and the normal live Factory controller on the same host. Keep the Factory API on loopback. Set these values in the Omnigent server's private environment:

| Setting | Value |
| --- | --- |
| `OMNIGENT_FACTORY_OWNER` | The exact signed-in Omnigent account allowed to list runs and control the queue |
| `OMNIGENT_FACTORY_PUBLIC_ORIGIN` | The Omnigent URL origin with scheme and host, without a trailing slash or path |
| `OMNIGENT_FACTORY_API_ORIGIN` | The Factory API's fixed loopback address and port, for example `http://127.0.0.1:3011` |
| `OMNIGENT_FACTORY_API_USER` | The internal Factory Basic-auth username |
| `OMNIGENT_FACTORY_API_PASSWORD` | The controller's private API password |
| `OMNIGENT_WEB_UI_DIST` | The compiled pinned Omnigent frontend directory |

The bridge uses Omnigent's configured authentication provider and checks the selected account and same-origin POST before reading a request. Use accounts or OIDC auth, or Omnigent's documented trusted-proxy configuration with an edge that strips all caller-provided identity headers. The bridge sends only enumerated operations to the local controller. It never returns the API password or forwards requests to user-supplied destinations. The request and response size limits are enforced by both the bridge and the extension host.

For external agents outside Orbit, connect the [staging-only MCP tool](../README.md) or the [optional Firstmate profile](../../firstmate/README.md). A plan staged with its native session ID appears in that chat. The signed-in owner sends the exact revision. Open live drafts in native Omnigent PR review from the receipt or follow an authorized managed builder link.

In the plan panel's **Board** tab, a read-only investigation records findings from up to six scopes of an exact local Git commit. Overlapping scopes share one finding per source location and rule. **Approve as task** makes a discussion thread. **Plan in this chat** reproduces its approved finding on the current base and stores the verified location and line digest with the plan. If the base changed, rerun the investigation and approve the current finding. **Send off** is the separate build approval. The pinned receipt follows the builder and reviewer through the task thread.

**Pause queue** holds future stages while the stage already in progress can finish. Select **Take over** and confirm **Stop worker and take over** to stop and fence a pinned worker. When the checkout appears, edit it over private SSH as the Factory host user. The retained worker changes are already a Git commit, so inspect them with `git show --stat HEAD`. Choose **Reverify workspace** in the original chat to submit an exact new candidate. If you paused the queue, choose **Resume queue** to run verification. A retry leaves each prior handback available in its own checkout.

If a managed builder fails after making changes, Factory fences the worker and saves valid source edits as a checkpoint. Control reports the saved checkpoint. Open the source chat and confirm **Take over** on that run to inspect or finish the edits in its checkout. Choose **Reverify workspace** to run fresh checks against the approved base and the submitted commit. Renew the work window if it expired.

## Verify the integration

Run the authenticated bridge tests against a real disposable Factory controller:

```sh
PYTHONPATH=integrations/omnigent/native/src \
  python3 -m unittest discover -s integrations/omnigent/native/tests -p 'test_*.py' -v
```

The chat and sidebar browser checks each boot compiled Omnigent with disposable account data and a separate Factory fixture. Install Playwright in the Factory environment and point `FACTORY_CHROMIUM` at an installed Chromium binary if needed.

```sh
python3 integrations/omnigent/native/tests/smoke_chat_factory.py "$OMNI_CHECKOUT" \
  --output /tmp/factory-chat-smoke

python3 integrations/omnigent/native/tests/smoke_chat_board.py "$OMNI_CHECKOUT" \
  --output /tmp/factory-chat-board

python3 integrations/omnigent/native/tests/smoke_chat_factory.py "$OMNI_CHECKOUT" \
  --profile-routing-only --output /tmp/factory-profile-smoke

python3 integrations/omnigent/native/tests/smoke_chat_factory.py "$OMNI_CHECKOUT" \
  --orbit-only --output /tmp/factory-orbit-smoke
```

Use `--mayhem-only` to exercise the Orbit selector and approval flow at 390 × 844 and 320 × 844. The fixture saves screenshots of the Plan and Mayhem states in the output directory.

The checks create local fixture credentials and stop their own processes. The chat check exercises plan editing, exact-revision send-off, independent review history, mobile layout, all four plan choices, and board task replies. The Orbit check rejects a stale Send off, approves the edited draft, and verifies the commit shown in **Send offs**. It also checks that pending CI, a mismatched commit, and stale evidence withhold the review handback. The sidebar check covers history, replay, health, and source-chat navigation. The profile check uses synthetic broker telemetry to verify the saved builder selection and independent approvals in two chats. The legacy `smoke_real_omnigent.py` expects the earlier iframe Board and is intended for builds that mount that interface.

To check the packaged PR-review path, install Omnigent with `uv sync --frozen --no-dev --no-editable` after building its web assets. Install both Factory integration wheels in the same environment, then run:

```sh
python3 integrations/omnigent/native/tests/smoke_native_pr.py "$OMNI_CHECKOUT" \
  --installed-host --output /tmp/factory-installed-pr-smoke
```

This launches the server and connected host outside the source checkout and uses the browser assets from the installed wheel. The authenticated fixture checks that PR review stays in the source chat and that changing the head withdraws the prior verification.
