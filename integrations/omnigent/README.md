# Factory for Omnigent

An Omnigent sidebar page for finding and resuming planning sessions, a staging-only MCP tool, and a managed worker provider, and an opt-in session smoke command. The [Factory controller](../../README.md) owns plans, exact-revision approvals, worker execution, and publication.

## Install and open

Use an Omnigent installation with its V1 extension API. The browser bundle ships with the extension, so installation needs no Node build. Install into the Omnigent server's Python environment. If the planning runner uses a separate environment, install the package there too.

```sh
python -m pip install ./integrations/omnigent
omni extensions doctor jomak.factory
```

Restart the Omnigent server after installation. When running the standalone integration, use **Factory** in the sidebar to open `/extensions/jomak.factory/home`. When the native Factory Board is installed, open **Recent sessions** from its header to reach the same monitor. The page can open the Omnigent composer and recent sessions permitted by the host.

## Stage a chat plan

1. Create a random, distinct `FACTORY_STAGE_TOKEN` of at least 20 characters. Bind it in the Factory service and trusted Omnigent planning runner secret configuration. Set `FACTORY_URL` on the planning runner to the operator-approved Factory HTTPS origin. Local development can use an HTTP loopback origin. Keep these settings out of agent prompts and checked-in configuration.
2. Merge [factory-tool.yaml](factory-tool.yaml) into an operator-trusted planning profile. Ensure `factory-stage-mcp` resolves in the runner environment. Restart or reload the planning agent.
3. Ask the planning agent to call `stage_factory_plan` with a title, goal, optional task dependencies, and the source session ID if it knows it. Its result includes the approval URL and exact revision. Open the URL, check the mode and budget, and use the human approval action in Factory.

For the operator-installed native Factory board, set `FACTORY_APPROVAL_PAGE` to the complete private Omnigent page URL ending in `/extensions/jomak.factory-board/home` and uncomment the optional env entry in the planning profile. Staging returns a direct link to the project in Omnigent.

The stage token only authenticates the staging route. It grants no approval, publication, or general dashboard permission. The source session ID records provenance supplied by the planning tool. Factory approval comes from the separately authenticated web action. When the source session identity is unavailable, the tool can stage the plan without the reference.

## Check a real Omnigent runner

With a trusted read-only agent already registered, a connected host, and an existing disposable workspace, the optional command creates one session, subscribes to its event stream, and verifies the expected smoke response. Configure `OMNIGENT_URL` and the applicable `OMNIGENT_TOKEN` in the operator's environment.

```sh
factory-omnigent-smoke --agent-id AGENT_ID --host-id HOST_ID --workspace /path/on/host
```

Run it with the SDK version that matches the server. This command can consume inference and leaves a real session in Omnigent. It uses the documented session API directly through the SDK, outside the Factory queue. It does not test the managed provider. Use the following setup for live Factory-managed Omnigent build sessions.

## Use Omnigent as the live Factory builder

The optional `factorydocker` provider uses Omnigent's managed session contract with a disposable same-host Docker worker. Factory prepares the approved snapshot and opts into an exact managed host ID. Omnigent starts the registered agent in that snapshot and shows the running chat. Factory revokes admission and confirms the Docker worker stopped before importing its writes. The controller commits the sealed snapshot and runs its independent verifier. Each new build round uses a new worker and session.

### Same-host prerequisites

- Install the extension package into the Omnigent server and Factory controller Python environments. Install the same-release `omnigent-client` and compatible core package in the controller environment. Use the upstream revision checked below or validate a newer version's managed-host API.
- Run a single authenticated Omnigent server replica and the Factory service on the same VPS, with access to the same dedicated Docker daemon. Give the services a private, quota-limited spool directory with mode `0700`, visible at the same absolute path to the two services and the daemon. Keep it outside Factory's data directory. Use a dedicated service UID. Match the worker container's UID:GID to the spool file mapping. Container UID 0 is accepted only when the daemon identifies itself as rootless. Test bind writes once during deployment.
- [Build the pinned worker image](worker/README.md) with the matching Omnigent host CLI and Goose ACP. The build prints a local image ID for the provider config. Register a builder with access to the worker workspace and an inference route inside a dedicated Docker internal network. Use a capped model gateway and configure the harness in the trusted image. The internal network should reach only private Omnigent and the capped inference endpoint. The worker has no Docker socket, owner programmatic token, publisher token, or controller data mount.
- Use an Omnigent automation account without connected GitHub credentials or other provider secrets accessible through the managed host credential broker. Use the same identity for native Factory access and these chats, or explicitly grant the native Factory operator access to both builder and review sessions. Test that operator’s session navigation before enabling live jobs. Configure the account expected by the provider. Set its supported bearer as `FACTORY_OMNIGENT_API_TOKEN` or use the renewable Accounts credential below. Omnigent mints its own short-lived host-specific launch token.

Add the following provider to the Omnigent server's configuration. If other providers are configured, add it alongside them using Omnigent's `sandbox.providers` list syntax.

```yaml
sandbox:
  provider: factorydocker
  server_url: https://omnigent.private.example
  factorydocker:
    spool: /var/lib/factory-omnigent
    docker_socket: unix:///run/user/1000/docker.sock
    worker_image: worker@sha256:0000000000000000000000000000000000000000000000000000000000000000
    worker_network: factory-omnigent-private
    worker_user: "1000:1000"
    owner: exact-omnigent-automation-user-id
    worker_server_url: http://omnigent-internal:6767
```

Use a real pinned worker digest and addresses. The public-facing URL should use private HTTPS. The worker URL can use HTTP on the dedicated internal network. Add these keys inside the Factory controller's `live` config and use the matching Docker endpoint:

```json
{
  "omnigent": {
    "url": "https://omnigent.private.example",
    "ui_url": "https://omnigent.private.example",
    "agent_id": "ag_registered_goose_builder",
    "spool": "/var/lib/factory-omnigent",
    "timeout_seconds": 240,
    "review_session_id": "existing_review_chat_id"
  }
}
```

For an Accounts server at a literal loopback address, set `live.omnigent.accounts_credentials_file` to an absolute path. Store exactly `username` and `password` as strings in the controller-owned mode-0600 JSON file. Use the account's canonical lowercase username and a private parent directory outside controller data and the worker spool. Omit `FACTORY_OMNIGENT_API_TOKEN` when selecting this mode. Factory authenticates via loopback `/auth/login`, verifies the returned user, and renews the cached bearer before it can expire during a managed operation. The credential file stays on the controller. For an SSH-tunneled browser, `url` and `ui_url` can use the same loopback HTTP origin, for example `http://127.0.0.1:13012`. Other UI origins require HTTPS.

`review_session_id` is optional. It points to an existing chat owned by the automation account with an online review host able to read the allowed GitHub repository. Keep that host's GitHub access host-local and separate from the worker and the account's managed credential broker. If a PR is published successfully, Factory can attach it to this chat using Omnigent's native PR API and verify the link. Open the review chat to use the Omnigent PR panel. The builder itself is offline after handback. Omnigent's attach API requires a reachable host or runner with provider access, so the separate review host maintains access after the builder stops. Rotate or prune the review chat's links when it reaches Omnigent's attachment limit.

With live resources configured, first start a disposable job on a small owned repository. Check that the builder chat uses the intended host, shutting down a run prevents further writes, and the native review chat lists the resulting draft. While signed in as the native board operator, open both links and confirm the shared or owned chats are accessible. Factory quarantines the spool job if Docker cannot confirm the fence. Resolve the daemon issue and restart Factory to recheck orphan workers before resuming.

## Upstream contract and validation

Source checked at Omnigent commit `b4d8705dd968b128a50344d66ca866643fd9ef5b`. Browser V1 uses a sandboxed, opaque-origin iframe with blocked networking and a capability-checked message bridge. The SDK's external navigation permits only host-issued URLs. The sidebar therefore uses the host only for sessions and theme. A future upstream contribution could add typed, permission-checked calls for an operator-configured service. [Extensions](https://github.com/omnigent-ai/omnigent/blob/b4d8705dd968b128a50344d66ca866643fd9ef5b/docs/extending/extensions.md) · [Browser contract](https://github.com/omnigent-ai/omnigent/blob/b4d8705dd968b128a50344d66ca866643fd9ef5b/docs/extending/browser_extensions.md) · [Sessions API](https://github.com/omnigent-ai/omnigent/blob/b4d8705dd968b128a50344d66ca866643fd9ef5b/omnigent/server/API.md#sessions-api-v1sessions)

Rebuild using an official Omnigent checkout. The build uses a version-pinned esbuild and bundles the official extension SDK. The upstream bundle notices ship with the wheel.

```sh
node integrations/omnigent/build.mjs /path/to/omnigent
```

Run the focused checks from the Factory root with Playwright and a system Chromium available. The tests exercise the packaged browser adapter in an opaque-origin iframe via a simulated host, the staging tool over real MCP stdio against a stub, and the official SDK over a simulated HTTP/SSE transport. An additional Cloud check staged a draft over real MCP stdio into the running Factory HTTP API, verified that the staging token received HTTP 401 at the approval endpoint, and verified exact-revision approval with the dashboard credential. Run the real runner smoke after configuring Omnigent.

```sh
PYTHONPATH="integrations/omnigent/src:/path/to/omnigent:/path/to/omnigent/sdks/python-client" \
  python -m unittest discover -s integrations/omnigent/tests -v
```

The managed runner checks cover SDK create/bind/stream behavior, PR attach/readback, workspace handback, failure on an unconfirmed fence, and startup recovery. For the optional real Docker writer smoke, supply an already present Python image and the daemon endpoint. It uses an isolated no-network container and removes it after confirming the worker wrote a receipt.

```sh
FACTORY_OMNIGENT_DOCKER_IMAGE=python:3.12-alpine FACTORY_OMNIGENT_DOCKER_SOCKET=unix:///run/user/1000/docker.sock PYTHONPATH="integrations/omnigent/src:/path/to/omnigent:/path/to/omnigent/sdks/python-client"   python -m unittest discover -s integrations/omnigent/tests -p test_managed_runner.py -v
```
