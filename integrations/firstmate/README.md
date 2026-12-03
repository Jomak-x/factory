# Firstmate for Factory

**Firstmate for Factory** is an optional Omnigent planning agent. Discuss several related changes with one agent and ask it to stage a dependency-aware plan. To propose Auto, start your request with `/auto`. Review the staged plan in that chat's Factory panel and press **Send off** for the exact revision. Factory runs the approved work in its isolated workers, verifies changes, and returns draft PRs for your review.

The integration uses Omnigent's operator-registered agent bundles, request policies, and MCP tools. It adapts Firstmate's one-liaison workflow, explicit dispatch, isolated work, and event-driven supervision. Factory provides the worker runtime and GitHub authority. The profile combines its stage-only tool with Firstmate's original diagnostic-reasoning skill for bug intake. The bundled skill guides reproduction, causal checks, and the proposed investigation. [Pinned upstream skill](https://github.com/kunchenguid/firstmate/blob/8bfcc8832d002f6d864d0ecd1454b2ee41f96808/.agents/skills/diagnostic-reasoning/SKILL.md) · [MIT license and attribution](agent/skills/diagnostic-reasoning/LICENSE)

## Enable for one planning chat

1. Use a private Omnigent instance and install `integrations/omnigent` into the server's Python environment and the trusted planning runner's Python environment. Put `factory-firstmate-mcp` from that installation on the runner's `PATH`.
2. Connect your Codex subscription through Omnigent's supported Codex login on the trusted planning runner. In that runner's Omnigent configuration, select its login through the named provider below. Start with a clean runner profile containing only approved tools and skills.

   ```yaml
   providers:
     factory-codex-subscription:
       kind: subscription
       cli: codex
   ```

3. On the Omnigent server, declare `FACTORY_URL=`, `FACTORY_STAGE_TOKEN=`, and `FACTORY_FIRSTMATE_SOURCE_SESSION=` in the service environment initially. The server loads empty placeholders at registration. Append `--agent /absolute/path/to/factory/integrations/firstmate/agent` to its existing `omnigent server` arguments. Use operator registration so the server loads the trusted policy and the planning runner can expand its own environment values.
4. Open a chat with the `firstmate-for-factory` agent. Copy its exact chat ID from `/c/<chat-id>` into `FACTORY_FIRSTMATE_SOURCE_SESSION` on the Omnigent server and trusted planning host. The tool accepts current bare IDs and their legacy `conv_` spelling. On that planning host, set `FACTORY_URL` to the Factory controller's reachable origin. Give the controller and planning host the same separate stage token of at least 20 characters using `FACTORY_STAGE_TOKEN`. Add these three variable names to the planning host's `OMNIGENT_RUNNER_ENV_PASSTHROUGH` comma-separated list so its runner can expand the operator-owned bundle. Use a protected host environment. Restart the affected services and the session runner, then return to the same chat.
5. Try “Plan a fix for incorrect order totals and stage it for review.” For approved prereq-ordered draft PRs, try “/auto Stage a plan for these changes.” Open the Factory panel beside the chat and review the revision and check policy before sending it.

The current profile stages plans for one configured chat per deployment. Before that chat is bound, the agent can discuss a plan and the staging tool reports that setup is required. The Omnigent policy checks the real chat identity and consumes the Auto flag from an actual user request. The tool limits a proposal to six tasks, three review rounds, and a 30-minute window. Approval, merging, billing, and GitHub credentials stay with the existing Factory flows.

## View upstream Firstmate activity

If you already have a Firstmate home that publishes `state/fleet-ledger.jsonl`, set `FACTORY_FIRSTMATE_LEDGER` on the trusted planning host to the absolute path of its private ledger export. Add `FACTORY_FIRSTMATE_LEDGER` to the host's `OMNIGENT_RUNNER_ENV_PASSTHROUGH`. Store the regular file and its parent directory under the planning runner's OS user with mode `0600` and `0700` respectively. This setting is optional. Ask the bound chat for recent Firstmate activity. [Firstmate ledger contract](https://github.com/kunchenguid/firstmate/blob/8bfcc8832d002f6d864d0ecd1454b2ee41f96808/docs/fleet-ledger.md)

The tool reads a 64 KiB window of recent data and returns up to 20 reported events. The receipt marks an unavailable file, unknown task states, truncated history, and a partially written final record. It returns structured task IDs, event types, timestamps, and recognized statuses. Staging and sending plans continue through the existing approval flow.

## Test locally

From the Factory root with the pinned Omnigent environment and Factory Python dependencies available, run:

```sh
PYTHONPATH="integrations/omnigent/src:." /path/to/omnigent/.venv/bin/python \
  -m unittest discover -s integrations/firstmate -v
```

These checks load the bundle and stage the pinned skill into Codex's isolated skill directory through Omnigent. The local fixture stages through real MCP stdio and Factory's SQLite-backed service, verifies the chat and exact-revision send gates, and runs two dependent Auto tasks to verified draft receipts. The second draft uses the first draft's verified commit as its base. The tests also exercise the private ledger reader and chat access with synthetic v1 events. A separate startup check registered the profile in the live Omnigent server, listed it in the agent catalog, and verified that the authenticated MCP route rejects a different chat and a tool-only Auto flag. An authorized subscription run is needed for live acceptance.

## Upstream contracts

- Firstmate is an agent distro for supported harnesses and terminal/session backends. Its reference supervision parks without consuming model tokens and wakes on actionable events. This add-on uses the upstream guidance while keeping worker dispatch, supervision, and task ownership with Factory. [Firstmate at 8bfcc88](https://github.com/kunchenguid/firstmate/blob/8bfcc8832d002f6d864d0ecd1454b2ee41f96808/README.md) · [Dispatch and quota evidence](https://github.com/kunchenguid/firstmate/blob/8bfcc8832d002f6d864d0ecd1454b2ee41f96808/docs/verification/dispatch-auth.md)
- Pi exposes a durable session manager, model event subscriptions, and `get_session_stats` through supported interfaces. Session statistics and subscription quota are separate signals. Factory leaves the Codex subscription route with Omnigent's account handling. [Pi SDK](https://github.com/badlogic/pi-mono/blob/459edb38d6e2f948c1089838099a08376926b8ee/packages/coding-agent/docs/sdk.md) · [Pi RPC stats](https://github.com/badlogic/pi-mono/blob/459edb38d6e2f948c1089838099a08376926b8ee/packages/coding-agent/docs/rpc-commands.md#get_session_stats) · [Pi subscription auth](https://github.com/badlogic/pi-mono/blob/459edb38d6e2f948c1089838099a08376926b8ee/packages/coding-agent/docs/subscriptions.md#chatgpt-plan)
- Tested against the Factory-pinned Omnigent server and runner revision `b4d8705dd968b128a50344d66ca866643fd9ef5b`. [Agent and MCP spec](https://github.com/omnigent-ai/omnigent/blob/b4d8705dd968b128a50344d66ca866643fd9ef5b/docs/AGENT_YAML_SPEC.md) · [Policy interface](https://github.com/omnigent-ai/omnigent/blob/b4d8705dd968b128a50344d66ca866643fd9ef5b/docs/POLICIES.md)
