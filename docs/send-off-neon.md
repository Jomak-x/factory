# Send off models and Neon

Select the accounts a Send off plan can use. The approved revision saves the allowed accounts, the deployment's eligible models, and any Neon cap. Factory selects a model for each task's build, review, and repair as this work starts. The independent verifier still checks the candidate commit. Suggest uses its configured planning model before the plan is approved.

Claude subscription quota appears for the source chat's host when that host can measure it through Quota Axi. Pi can run Claude models that the configured Neon gateway can serve. Those turns use Neon credits. Claude subscription credentials are managed in Harness Settings.

## Model and helper policy

Add entries to the controller's `accounts` configuration. Each role's `send_off_model_choices` list includes its existing default. These pairs determine which accounts appear in the picker and which models can run within each account. Assign `routine` or `complex` to models with a known workload fit. Untagged models are general purpose. The classifier uses task wording, including cues such as migrations and concurrency, and treats repair as complex work.

For review, Factory prefers a different model when both have a matching workload rating. It then prefers Codex and gives preference to a different subscription among Codex choices. Equally ranked Neon choices are ordered by their maximum request cost across the shared gateway. Factory can try another approved route if quota blocks the first before dispatch. A dispatched stage keeps its choice through the same attempt and round.

```json
{
  "send_off_model_choices": {
    "builder": [
      {"route": "codex", "model": "approved-codex-builder"},
      {"route": "neon-pi", "model": "neon/approved-neon-model"}
    ],
    "reviewer": [
      {"route": "codex", "model": "approved-codex-reviewer"},
      {"route": "neon-pi", "model": "neon/approved-neon-model"}
    ]
  },
  "send_off_model_tiers": {
    "approved-codex-builder": "routine",
    "neon/approved-neon-model": "complex"
  },
  "send_off_helpers": {
    "inspect": {"route": "codex", "model": "approved-fast-inspector"},
    "verify": {"route": "codex", "model": "approved-verification-helper"}
  },
  "send_off_neon_cap_cents": 10000,
  "send_off_neon_default_cap_cents": 2000,
  "send_off_neon_gateway": {
    "worker_origin": "http://10.89.0.3:8783",
    "upstream_origin": "https://br-example-api.ai.us-east-2.neon.tech",
    "socket_path": "/run/user/1000/factory-neon/gateway.sock",
    "models": {
      "approved-neon-model": {
        "context_tokens": 131072,
        "output_tokens": 4096,
        "input_microdollars_per_million": 1000000,
        "output_microdollars_per_million": 5000000
      }
    }
  }
}
```

Append `{"id":"neon-pi","label":"Neon via Pi","kind":"paid","provider":"neon","agent_id":"ag_pi_worker"}` to `accounts.routes`. The `agent_id` belongs to a managed Pi profile on the same Omnigent server as the other workers. Replace the example IDs, subnet, paths, context ceiling, and rates with the deployment's actual choices and the provider's model metadata. Rates are integer microdollars per million tokens. The gateway checks advertised prices and context size before starting. Use enabled, text-output chat completions models. For a Codex-only plan, leave Neon unchecked. A plan's chosen accounts must collectively cover build, review, and repair.

Set `send_off_neon_default_cap_cents` to choose the default for new plans that allow Neon. Use a whole number of cents from 1 through `send_off_neon_cap_cents`. The example defaults to $20 within a $100 maximum. When omitted, the default is $10 or the configured maximum if it is lower. Each saved revision keeps its cap, and the operator can choose a different amount within the maximum before approval.

### Resume at the spend limit

When the cap cannot cover the next Neon request, open the paused run in its Orbit Send off. **Approve $20 more** shows the new total before you approve it. If the request needs a larger increase, the approval shows that amount within the operator ceiling. Factory records the allowance on the same revision and ledger, then schedules the saved stage when the allowance can cover it. If shared funds cannot cover an approved checkpoint, Orbit shows **Waiting for shared Neon funds** and keeps the checkpoint on the approved plan. If reservations settle and funds become available, refresh and choose **Resume saved stage**. An eligible included reviewer can review the same candidate while Neon funds are unavailable. A saved candidate keeps its exact verification receipt. Renew an expired time window before resuming, and resume a manually paused queue separately.

A paused review can offer an included reviewer from the plan’s approved choices. Choose the listed route and model to review the same verified commit in a separate reviewer session. The offer requires a passing verification receipt and an included model distinct from the one that built the candidate. Previous Neon spend stays on the same Send off.

**Retry approved accounts** is available to an untouched builder until Factory records its route and model. After that pin, the saved checkpoint retains the same route and model even if worker admission fails before a session starts.

A builder can request one bounded helper per task. Factory routes a repository inspection and a verification question by their purpose when the configured helper's account is in the approved pool. It saves partial edits before sending the helper a read-only snapshot. The build resumes from the checkpoint and can use the findings as evidence. Helpers use included Codex routes. Existing retry, deadline, and independent check requirements apply.

## Deploy the managed Pi route

1. Build the worker with `integrations/omnigent/worker/build.sh /path/to/official/omnigent --release-host`. Build the existing Codex image for the same architecture to supply the pinned tmux runtime. Build `integrations/omnigent/worker/Dockerfile.pi` from the repository root with `OMNIGENT_WORKER` pointing to the release-host worker, `TMUX_WORKER` to the Codex worker, and `NODE_IMAGE` to the official Node 22.20.0 Bookworm image pinned by digest. Record the final image ID from `docker image inspect`. Verify `pi --version` and `tmux -V` in a network-disabled disposable container. Pi dependencies come from the same [lockfile](../deploy/omnigent/pi-neon/package-lock.json) as the interactive installation.
2. Register a dedicated agent with an Omnigent `pi-native` executor, no model override, no bundled MCP servers, and `os_env` using `caller_process` with `sandbox.type: none`. The disposable Docker workspace provides isolation. Leave the interactive Pi profile and its credential configuration on the interactive host.
3. Create a separate internal IPv4 Docker bridge in isolated gateway mode with IPv6 disabled. Give it only a relay for Omnigent and a relay for the private Neon gateway socket. Mount only the appropriate socket into each relay. The worker receives a short-lived, single-model job token. Keep the real Neon invocation token on the gateway service and keep the worker off any network with an uncapped inference endpoint.
4. Configure `factorydocker.neon_pi` with `image`, `network`, `server_url`, and `gateway`. Use the final image ID, isolated bridge, Omnigent relay URL, and exact `worker_origin` for those fields. Use the same daemon and Factory spool as the controller. For split Codex alongside Pi, put two mappings under `sandbox.providers`. The first mapping has `provider: factorycodex` and the `factorycodex` settings. The second has `provider: factorydocker` and the `factorydocker` settings. Remove the single `sandbox.provider` field.
5. On the controller host, create the socket's private parent directory. Run `python -m factory.neon_gateway --config /private/factory.json --data /path/to/factory-data` in the release environment with `FACTORY_NEON_GATEWAY_TOKEN` supplied to that service. Relay the socket at `worker_origin` on the isolated bridge. Before enabling paid choices, exercise a disposable workspace with a mock upstream and verify that requests on the bridge can reach only the two approved relays. Then verify the enabled model with a small, explicitly capped acceptance run.

The gateway reserves spend before forwarding each request and settles against successful upstream usage. It retains the reservation when final usage is missing. Every worker in a plan revision shares the same ledger. Stop the gateway with Factory before backups or restores and preserve `neon-spend.sqlite3` with the controller data. Use refreshed provider prices when enabling or changing a model. Send offs shows the remaining plan budget and links to Neon Console Billing for the organization credit balance. [Neon prepaid credits](https://neon.com/docs/ai-gateway/prepaid-credits) · [Chat completions](https://neon.com/docs/ai-gateway/chat-completions)

When Neon returns HTTP 429 before streaming starts, Factory can make up to two retry attempts on the same active lease and reservation. It honors a valid `Retry-After` within a one-minute window and uses short backoff for other transient rate limits. The controller checks the private socket for a matching gateway configuration and retry capability before binding a worker. Pi keeps its existing retry settings when an older gateway or controller supplies no capability. Account blocks without a recovery time and waits beyond the window return a rate-limit error. [Neon rate limits](https://neon.com/docs/ai-gateway/chat-completions#rate-limiting)
