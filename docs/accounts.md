# Model accounts and quota checkpoints

Factory can require named Codex subscriptions for managed Omnigent model stages. In **Send off**, review the configured accounts' remaining allowance, reset times, prepaid Codex credit balance when reported, and last observation. Missing readings display as **Quota unavailable**. With role routing enabled, choose the accounts a plan can use and Factory selects the models for the work. The saved revision pins the pool and the broker checks the selected route before model work. Deployments without role routing use a single account for build and review. [Send off routing policy](send-off-neon.md)

Planning and review mount the pinned repository read-only. The account broker starts the exact approved prompt after AppServer verifies the ChatGPT user, workspace and included usage. Factory reads the matching native transcript and provider-reported token counts when available.

## Connect a split Codex subscription

Prepare the [isolated proxy and account network](../deploy/omnigent/CODEX-EGRESS.md), the [pinned split worker image](../integrations/omnigent/worker/README.md#optional-split-codex-worker-image), and one owner-only directory per account. Keep each directory on a local filesystem outside the source checkout, controller data, and worker spool. Complete [device sign-in in the broker](../deploy/omnigent/CODEX-EGRESS.md#provision-one-subscription) to identify the immutable workspace and user. Disable provider overage before setting `overage_disabled` to `true`. That setting records the operator's provider configuration.

Set `live.omnigent.split_codex` to `"subscription"` in Factory's private live configuration. Add `accounts` alongside `live`. Substitute the image ID from the worker build receipt and the agent ID of the registered `factory-codex-split` Omnigent profile. Match the account directory and network to the broker provisioned on this host.

For this mode, configure the independent verifier image and repository checks in `live`. The broker supplies planning, building, and review. The Goose image and gateway settings are optional in this mode.

```json
{
  "accounts": {
    "default": "codex",
    "pause_at_used_percent": 98,
    "routes": [
      {
        "id": "codex",
        "label": "Codex primary",
        "kind": "subscription",
        "agent_id": "ag_codex_primary",
        "workspace_id": "approved_workspace_id",
        "user_id": "approved_user_id",
        "codex_broker": {
          "credential_directory": "/home/factory/private/codex-primary",
          "image": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
          "network": "factory-codex-account",
          "egress_proxy": "http://10.213.77.2:3128",
          "overage_disabled": true
        }
      }
    ]
  }
}
```

In Omnigent's operator-owned config, set `sandbox.factorycodex.account_network` to the same network. Include the existing provider fields for the pinned worker image, control bridge, spool, socket, owner, worker user, and relay URL. Add the named account under `sandbox.factorycodex.subscriptions`.

```yaml
sandbox:
  provider: factorycodex
  factorycodex:
    account_network: factory-codex-account
    subscriptions:
      codex:
        credential_directory: /home/factory/private/codex-primary
        workspace_id: approved_workspace_id
        user_id: approved_user_id
        pause_at_used_percent: 98
        egress_proxy: http://10.213.77.2:3128
        overage_disabled: true
```

To bound tool output in the model's history, set `sandbox.factorycodex.tool_output_token_limit: 1024` in the service account's `~/.config/factory-omnigent/omnigent.yaml`. The split provider writes that value to `account/codex/config.toml` in each new job's spool directory. Omit it to use the model's native default. Record the selected value alongside benchmark runs. A truncated result can hide warnings even on a successful command. Use a focused command for the affected case and check the independent verifier receipt for its exit code and required output lines. [Service configuration](../deploy/omnigent/units/factory-omnigent.service) · [Verifier evidence](sendoff-evidence.md)

The optional `sandbox.factorycodex.resources` mapping sets limits for each split container. Omitted fields inherit `worker_cpus`, `worker_memory_mb`, and a PID cap of 128. The following settings are a starting point for the native Factory UI workload. A VPS sample of one active build peaked at 2,363 MiB for the repository executor, 113 MiB for the broker, and 308 MiB for the chat transport. Validate the example on your workload before adopting it.

```yaml
resources:
  executor: {cpus: 3, memory_mb: 4096, pids_limit: 128}
  broker: {cpus: 0.5, memory_mb: 768, pids_limit: 96}
  chat: {cpus: 0.5, memory_mb: 768, pids_limit: 96}
```

`cpus` accepts numbers from 0.1 to 8. `memory_mb` accepts integer MiB from 256 to 16384. `pids_limit` accepts integers from 1 to 4096.

Factory and Omnigent must agree on the account identity and pause threshold. Add further routes with their own credential directories and immutable identity. They can share the same registered split profile. Select a backup explicitly if the primary pauses. Existing `codex-native` deployments can retain a dedicated `codex_socket` per account with split mode disabled. [Codex AppServer](https://github.com/openai/codex/blob/3d86e43b075adeba2193ec5c22ac92f55afd82e6/codex-rs/app-server/README.md)

Set `allow_prepaid_credits: true` in both the controller's `codex_broker` and the corresponding Omnigent subscription settings to allow the provider to draw down an existing, finite balance. Keep automatic refill off at the provider. Build the split worker with the same extension version as the controller and Omnigent. The default cutoff is 98% used. A verified positive prepaid balance can keep the approved account eligible at or past that cutoff. The broker still honors provider spend controls and rejects a mismatched account. [How Codex credits are used](https://help.openai.com/en/articles/12642688-using-credits-for-flexible-usage-in-chatgpt-personal-plans)

The Factory owner can switch **Continue Send offs on Codex credits** on or off under **Settings → Harnesses → Codex**. The setting applies to the next Codex stage, including in a running plan. With the switch off, Factory uses the included-quota cutoff and can still select another approved route. Existing deployments inherit their configured policy until the owner saves a preference.

The same Settings card shows each credit-enabled Send off account's included quota, reset times, and any balance Codex reports. The host login's **Codex accounts** panel below it shows the interactive host's own quota.

The experimental Codex exec-server supports a separate stdio execution environment. On Cloud and the VPS, Codex 0.172.0 ran this executor inside a disposable worker with its standard isolation and networking disabled. The tool wrote to the mounted workspace. The synthetic account file and Docker socket were outside its reach. This was a direct executor RPC.

A second Cloud fixture ran the official AppServer with `include_local = false` and a local mock Responses API. Actual model shell and patch calls wrote only to the selected disposable job. The shell could not see a dummy account file, RPC socket, or environment value. The account-side filesystem RPC was denied. After the job stopped, the next model command reported `exec-server transport disconnected` and the account-side workspace remained untouched. [Codex environment configuration](https://github.com/openai/codex/blob/3d86e43b075adeba2193ec5c22ac92f55afd82e6/codex-rs/exec-server/src/environment_toml.rs#L29) · [Codex shell routing](https://github.com/openai/codex/blob/3d86e43b075adeba2193ec5c22ac92f55afd82e6/codex-rs/core/src/unified_exec/process_manager.rs#L1366)

The `factorycodex` provider adds a worker profile through Omnigent's Agent Client Protocol integration. It creates the Codex thread in the assigned executor, accepts the controller's pinned prompt once, and routes the tool status and final reply through native worker chat. The provider accepts an internal mock endpoint and a digest-pinned model catalog. Production controller configuration rejects this fixture route. [Split worker build and registration](../integrations/omnigent/worker/README.md#optional-split-codex-worker-image)

The split fixture runs the native Omnigent host, Codex account broker, and repository executor as separate containers. Omnigent's owner terminal and file actions remain available on its host. That host has only a read-only mount for the job's ACP socket and its own configuration. The account broker has the model network and a transport to the repository executor. The repository executor is offline and mounts the disposable Git snapshot.

In the managed smokes on Cloud and the VPS, an authenticated Omnigent owner could list the control file on its worker host. The same route reported the account directory absent. The real Codex tools changed only the networkless snapshot. Omnigent retained the assistant reply and tool statuses at the exact response ID. Factory removed all three containers before returning the sealed workspace. The tests used a local mock model and synthetic usage.

```mermaid
flowchart LR
    O["Native Omnigent worker chat"] -->|One approved prompt over ACP| A["Codex account broker and AppServer"]
    A -->|One job executor| E["Offline repository workspace"]
    A -->|Fixture requests| M["Private mock model"]
    E -->|Fenced handback| F["Factory and independent verifier"]
```

The subscription broker alone mounts the persistent credential directory. When the saved managed access token is fresh enough for the worker’s time limit, Codex turns and quota probes can share the login under reader locks. Each gets a private temporary copy of the access credentials with refresh and revocation disabled. Device sign-in and workers that need the official Codex refresh path take an exclusive writer lock. All turns still check the approved identity and provider quota. [Omnigent session resources](https://github.com/omnigent-ai/omnigent/blob/b4d8705dd968b128a50344d66ca866643fd9ef5b/omnigent/server/routes/sessions/routes_resources.py#L3595) · [Codex account identity fields](https://github.com/openai/codex/blob/3d86e43b075adeba2193ec5c22ac92f55afd82e6/codex-rs/app-server-protocol/src/protocol/v2/account.rs#L584)

The optional Squid egress policy permits TLS tunnels to the exact approved account and inference hosts. The offline test blocked unapproved hosts, ports, IP literals, and direct connections from the isolated account network. The real Codex AppServer completed identity, quota, and streamed HTTPS inference requests through the proxy against a local fixture. The authorized provider route still needs live acceptance. [Egress setup and tests](../deploy/omnigent/CODEX-EGRESS.md)

The pinned real CLI passed the account gate against loopback fixtures. The exact AppServer matched the approved user and workspace and accepted a known quota below the threshold before it started a thread. It denied missing or high quota and all tested identity mismatches before any thread or model request. In-turn quota updates can pause the job, with a private broker receipt carrying the reason to the controller for fenced checkpointing. Resume requires a fresh provider check. [Account gate test](../integrations/omnigent/worker/README.md#repeat-the-account-gate-check)

## When quota is low

Factory checks the chosen route before model work. During a split subscription turn, the running AppServer handles quota updates. The account panel can show the last observation as busy while a writer holds the credential store. A quota or authorization pause fences the writer first. Factory retains the partial workspace as a private Git commit, records the current stage, existing candidate, trusted check outcome and next action in SQLite, and pauses the project queue. Resume from the same chat once the provider confirms included usage or after deliberately switching to a connected backup route. A provider's reported reset time is an estimate. The selected route, attempt, base, and candidate evidence survive controller restart.

In the original chat, open **Run details** and expand **Checkpoint details** to see the run ID and full workspace commit. If the time window expired during the wait, choose **Renew time window** to approve another window of the same duration. The quota checkpoint stays paused. Choose **Resume checkpoint** after the same account has recovered or after selecting a different approved account. Factory uses a fresh quota check before admitting the resumed run.

A VPS fixture raised synthetic usage at the repair worker's native Codex preflight, then confirmed that the worker was fenced before repair inference. The browser refused resume both while usage was high and after recovery with an expired window. A mobile-width browser renewed the 30-minute window, then separately resumed the same run, attempt, account and workspace. The independent verifier checked the repair before the local forge attached the simulated draft and CI.

Neon requires a configured managed Pi route and an approved cap for the Send off. The gateway enforces the cap across all workers in the plan revision. [Send off models and Neon](send-off-neon.md)
