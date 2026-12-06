# One VPS with the native Omnigent Factory board

Run Omnigent and Factory as separate user services under the same dedicated VPS account. Omnigent listens on `127.0.0.1:3010`. Factory's authenticated board API stays on `127.0.0.1:3000`. Private HTTPS serves the Omnigent UI to your phone. Split Codex uses a private account network, an independent chat host, and a repository executor with networking disabled.

## Harness accounts and limits

On an owner-connected host with harness setup enabled, open **Settings → Harnesses → Codex** to add and name accounts through Codex device sign-in. The existing CLI sign-in is the initial default. A new default applies when a new chat starts on this host. Existing chats keep their account. Removing a named account removes its local credential and prevents new launches for chats assigned to it. The existing CLI sign-in is managed through the Codex CLI.

Omnigent keeps named account credentials and host-local session bindings under its private data directory. Factory's separate [broker enrollment](../../docs/accounts.md#connect-a-split-codex-subscription) makes an account available in **Send off**.

For Claude usage on the credential host, install the locked [Quota Axi package](quota-axi/package.json) with Node 22.19 or later. Run these commands from the Factory checkout as the Omnigent host owner.

```sh
quota_dir="$HOME/.local/share/omnigent-quota-axi"
install -d -m 700 "$quota_dir"
cp deploy/omnigent/quota-axi/package*.json "$quota_dir"
npm ci --ignore-scripts --prefix "$quota_dir"
```

Set `OMNIGENT_QUOTA_AXI` in the Omnigent **host daemon** environment to the absolute path of `$quota_dir/node_modules/.bin/quota-axi`, and put Node on that daemon's `PATH`. The adapter uses the selected Claude profile's credential file with the upstream read-only profile selector. Accounts without a supported reading show **Quota unavailable**. [Quota Axi profile-only reads](https://github.com/kunchenguid/quota-axi#profile-only-quota-reads)

```mermaid
flowchart LR
    Browser[Phone or browser] --> HTTPS[Private HTTPS]
    HTTPS --> Omni[Omnigent on loopback port 3010]
    Omni --> API[Factory on loopback port 3000]
    Worker[Native worker chat] --> Caddy[Caddy on isolated control bridge port 6767]
    Caddy --> Unix[Private Unix socket]
    Unix --> Omni
    Worker -->|One approved turn| Broker[Codex account broker]
    Broker --> Executor[Offline repository executor]
    Broker --> Proxy[Restricted provider egress]
    API --> Docker[Dedicated Docker daemon]
    API --> GitHub[Repository-scoped GitHub App]
```

Omnigent and Factory use the Docker socket and manage the private spool. Each worker receives only its disposable workspace. The relay container mounts its own config and one mode-`0600` Unix socket. It publishes zero ports and has a fixed upstream. Caddy forwards HTTP streams and WebSocket upgrades on the isolated bridge. Systemd's socket proxy connects only to Omnigent's loopback port. Browser clients continue to use the private HTTPS origin. Omnigent accounts authentication controls session access. [systemd socket proxy](https://www.freedesktop.org/software/systemd/man/latest/systemd-socket-proxyd.html) · [Caddy reverse proxy](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)

Factory chat and board controls require a verified password or OIDC sign-in or a first-party CLI login grant. The same credential protects account invites, password resets, and account deletions. Use the sign-in form again after an upgrade or an Accounts magic-link handoff. The worker relay forwards requests to Omnigent, which checks the signed credential. Orbit's staging route remains available to authenticated Orbit sessions.

## Prepare the VPS

1. Use a dedicated Linux account, systemd 249 or later, Git, Python 3.12, curl, and a dedicated Docker daemon. Prefer rootless Docker. Configure the same daemon in the three private configs. Confirm quota-limited storage for both data and spool and verify the worker can write to a shared bind mount.
2. Put Factory in `~/factory` and the pinned Omnigent checkout in `~/omnigent` for these units. Prepare the [native board and matching frontend](../../integrations/omnigent/native/README.md#prepare-an-omnigent-instance). Also install the [Factory extension and managed provider](../../integrations/omnigent/README.md#use-omnigent-as-the-live-factory-builder) into that Omnigent Python environment. Check `omni extensions doctor jomak.factory` and `omni extensions doctor jomak.factory-board`. The native service overlay uses this same version-pinned Omnigent environment to run Factory, so both host services share the matching SDK and provider package.
3. Build a pinned offline verifier image for the repository's trusted checks. For the subscription workflow, build the [split Codex image](../../integrations/omnigent/worker/README.md#optional-split-codex-worker-image), register its bundled Omnigent profile, and configure [the isolated account and its proxy](CODEX-EGRESS.md). Choose `live.omnigent.split_codex: "subscription"` in the private Factory config and configure the corresponding [named account routes](../../docs/accounts.md#connect-a-split-codex-subscription). For an existing Goose workflow, build the [Goose and verifier images](../README.md#provision-the-vps) and [managed worker](../../integrations/omnigent/worker/README.md#build) with the approved model gateway. Set the immutable image IDs in the operator configs.
4. Install the repository-scoped GitHub App, keep its key outside the data and spool directories, and configure the private [Factory live settings](../../live.example.json). Put the dedicated Omnigent automation credential in `FACTORY_OMNIGENT_API_TOKEN` in the controller's private environment. Keep GitHub publication credentials with the controller and Codex account files with the broker. If the board and automation use distinct Omnigent accounts, verify the board operator can open both builder and review sessions. [Managed runner setup](../../integrations/omnigent/README.md#use-omnigent-as-the-live-factory-builder)

For Neon-backed coding chats on a connected host, use the [Pi and Neon installer](pi-neon/README.md).

## Private relay and model networks

Use Docker's internal bridge with isolated gateway mode for the worker chat relay. Confirm your daemon version supports that mode. Load the pinned Caddy image before starting the relay service.

```sh
export FACTORY_DOCKER_HOST=unix:///run/user/$(id -u)/docker.sock
docker --host "$FACTORY_DOCKER_HOST" network create --internal \
  --opt com.docker.network.bridge.gateway_mode_ipv4=isolated factory-omnigent-private
docker --host "$FACTORY_DOCKER_HOST" pull "$(deploy/omnigent/relay.sh image)"
```

For split Codex, follow the [dedicated account network and proxy setup](CODEX-EGRESS.md). Set `FACTORY_OMNI_RELAY_NETWORK` to the worker chat bridge and use the account bridge for the broker and proxy. The service's deployment check selects the subscription configuration from `FACTORY_CONFIG`.

For the Goose route, attach the gateway's listener to the worker bridge with a private DNS alias such as `model-gateway`. The listener must accept connections at its **container** interface, for example `0.0.0.0:9080` inside the gateway container. Its provider egress uses a separate connection restricted to the approved HTTPS destination. Publish no host port for the gateway. The model health check reads `/v1/models` from the worker network and checks the configured model ID. Serve that discovery route locally if the upstream gateway does not implement it.

Use the same credential-free gateway origin, model ID, and approved chat-completions path in `relay.env`, the Factory live model settings, and the managed image's Goose profile. `127.0.0.1` inside a worker points to the worker's own network namespace. A loopback gateway URL works only if the gateway listens in that exact namespace. Use the private bridge alias for this deployment. Do not bind the host's provider relay to a broad interface to make it container-reachable.

The gateway injects provider credentials and enforces model allowlisting, request and completion limits, and request quotas. Verify a hard provider spending cap or a non-renewing prepaid route before authorizing live jobs. A successful model-discovery check proves reachability. Real tool calls, cost limits, and entitlement still require a disposable acceptance run against the approved route. [Gateway safeguards](../README.md#model-gateway-and-verifier-boundary) · [Docker isolated bridge mode](https://docs.docker.com/engine/network/port-publishing/#gateway-modes)

## Install and start the service chain

Run these commands as the dedicated account from `~/factory`. Preserve and inspect any existing config before making changes.

```sh
umask 077
factory_config="$HOME/.config/factory"
omni_config="$HOME/.config/factory-omnigent"
user_units="$HOME/.config/systemd/user"

mkdir -p "$factory_config" "$omni_config/agents" "$user_units/factory.service.d" \
  "$HOME/.local/share/factory/data" "$HOME/.local/share/factory-omnigent/spool"
cp -n deploy/controller.env.example "$factory_config/controller.env"
cp -n deploy/omnigent/omnigent.env.example "$omni_config/omnigent.env"
cp -n deploy/omnigent/relay.env.example "$omni_config/relay.env"
cp -n deploy/omnigent/omnigent.yaml.example "$omni_config/omnigent.yaml"

install -m 0644 deploy/factory.service "$user_units/factory.service"
install -m 0644 deploy/omnigent/units/factory-omnigent.service \
  deploy/omnigent/units/factory-omnigent-loopback.socket \
  deploy/omnigent/units/factory-omnigent-loopback.service \
  deploy/omnigent/units/factory-omnigent-relay.service \
  deploy/omnigent/units/factory-omnigent.target "$user_units/"
install -m 0644 deploy/omnigent/units/factory-omnigent.conf "$user_units/factory.service.d/"
```

For the standard rootless Docker socket at `/run/user/<uid>/docker.sock`, install the user-service drop-in below. It starts `docker.service` before Omnigent and keeps Docker up until Omnigent finishes stopping. For the separate VPS pilot daemon, use the [pilot-specific units](VPS-PILOT.md#keep-the-dedicated-pilot-daemon-across-a-reboot). For another Docker endpoint, arrange the equivalent order in its service manager.

```sh
mkdir -p "$user_units/factory-omnigent.service.d"
install -m 0644 deploy/omnigent/units/factory-omnigent-rootless-docker.conf \
  "$user_units/factory-omnigent.service.d/rootless-docker.conf"
```

Fill the operator-owned configs with your host paths, exact account, and pinned image IDs. Put the native agent profile in the private `agents` directory. Set the exact private HTTPS origin in both Omnigent origin values. Keep `OMNIGENT_FACTORY_API_PASSWORD` equal to Factory's strong Basic-auth password. Use separate credentials for Omnigent login, cookie signing, controller API, optional plan staging, GitHub App, and the provider. The upstream accounts password initializes the account on first run. Preserve the signing key and account database across restarts.

In the Factory live config, set the matching Docker endpoint and separate spool, `omnigent.url` to `http://127.0.0.1:3010`, `omnigent.ui_url` to your private HTTPS origin, and `omnigent.agent_id` to the registered builder's ID. Omnigent's provider must use `http://omnigent:6767` as its `worker_server_url`. This address is the sidecar alias and is visible only to containers on the bridge.

Start Docker and the configured model route before the service chain. Start Omnigent first so you can sign in and obtain the agent ID and dedicated automation credential. Add those to Factory's private settings before enabling its queue.

```sh
systemctl --user daemon-reload
systemctl --user start factory-omnigent.service
curl --fail --silent --show-error http://127.0.0.1:3010/v1/info >/dev/null

# After enabling tailnet HTTPS certificates and setting the phone's access policy:
tailscale serve --bg --https=443 http://127.0.0.1:3010

# After filling the private controller settings:
(
  set -a
  . "$factory_config/controller.env"
  set +a
  "$HOME/omnigent/.venv/bin/python" -m deploy.manage preflight \
    --config "$FACTORY_CONFIG" --data "$HOME/.local/share/factory/data" --check-github
)
systemctl --user enable --now factory-omnigent.target
curl --fail --silent --show-error http://127.0.0.1:3000/healthz
```

Starting the stack pulls in Factory, the relay, and the Unix socket. The socket waits for Omnigent to answer `/v1/info`. The relay verifies the upstream, socket permissions, and bridge. Factory startup checks the selected route's deployment prerequisites. A split subscription checks its isolated bridge, pinned images, and private settings. A Goose route checks gateway model discovery.

After completing Codex device sign-in, repeat `deploy.manage preflight` with `--check-account` to check the default route, or `--check-account codex-backup` to check a named route. This uses the broker’s leased account and quota probe. It starts no model turn. Run `--check-github` against the chosen acceptance repository’s base branch. A freshly created repo needs a base commit and repository-specific CI before its first Factory draft.

## Keep Auto running overnight

Enable lingering for the deployment account so its user manager starts at boot and keeps running after logout. Run `loginctl enable-linger "$(id -un)"` as that account with administrator authorization, then confirm `Linger=yes` from `loginctl show-user -p Linger "$(id -un)"`. Keep `factory-omnigent.target` enabled. The [split Codex proxy](CODEX-EGRESS.md#preload-and-start-with-rootless-docker) uses Docker's `unless-stopped` restart policy. Configure the Goose gateway to start with the host if you use that route.

Keep Factory data, the managed spool, Omnigent data, account directories, and Docker state on persistent storage. After an interruption, Factory fences its orphan workers before reopening the queue and continues active runs from their saved stage. A worker interrupted before handback may repeat the current stage from its last committed snapshot. Previously published drafts are reconciled by their existing branch. Operator pauses and the original Auto deadline still apply.

Keep the same Docker daemon, managed spool, Omnigent API origin, and Factory data path when recovering from an unclean exit. Factory retains the worker runtime in its database and checks it before clearing worker quarantines. For a planned migration, stop Factory cleanly while the old runtime is available and let its cleanup finish before moving the services or restoring data elsewhere. Before upgrading an older release with interrupted work, recover or stop those runs on their original runtime so the new release can establish its first record safely.

After boot, use `systemctl --user is-active factory-omnigent.target factory.service` and check both loopback health endpoints above. If startup stalls, use `journalctl --user -u factory-omnigent -u factory-omnigent-relay -u factory`. For planned maintenance, pause the project and use `systemctl --user stop factory-omnigent.target`. Start it again before resuming in chat. [systemd user lingering](https://www.freedesktop.org/software/systemd/man/latest/loginctl.html#enable-linger%20USER%E2%80%A6)

## Rehearse an upgrade and rollback

1. Record the running Factory revision, Omnigent revision, wheel checksums, and worker image IDs. Build the proposed host separately and run the overlay preflight and installed PR review smoke. [Native upgrade checks](../../integrations/omnigent/native/README.md)
2. Pause intake and stop the stack on its original worker runtime. After cleanup finishes, make a matched pair of backups. Use the Factory backup command for its SQLite and Git evidence. Keep a stopped snapshot of Omnigent's databases, configuration, and artifact data, plus separate copies of the operator settings and secrets that preserve authentication. Store these privately. [Factory backup command](../README.md#back-up-and-restore)
3. Rehearse with the new packages, isolated state directories, and a disposable forge. Open an existing source chat, review a verified draft at its original commit, and inspect an unapproved plan. For relocated Factory data, use the restored workspace path shown in the run receipt.
4. Rehearse rollback with the old packages and a copy of the matched pre-upgrade backups. Keep the migrated data separately. Any plans or approvals created after the backup remain in the migrated copy. Reconcile GitHub changes made since the snapshot before resuming intake during a live rollback.

## Open the planning and review chat

Use a connected Omnigent planning host for the original conversation. The host can run on the same VPS. Connect the owner’s interactive model through Omnigent. To review the Factory draft from that chat, the planning host needs GitHub read access to the selected repository. The native PR panel uses the host’s GitHub CLI. Keep the read credential on the review host and keep the publishing App key in the Factory controller. For a private repo, use the repository-scoped Omnigent GitHub connection or an owner-authorized host login. Use read permissions for contents, pull requests, and the checks you want to display. [Omnigent GitHub App setup](https://github.com/omnigent-ai/omnigent/blob/b4d8705dd968b128a50344d66ca866643fd9ef5b/docs/GITHUB_APP_SETUP.md) · [Native PR host contract](https://github.com/omnigent-ai/omnigent/blob/b4d8705dd968b128a50344d66ca866643fd9ef5b/docs/git-pull-requests.md)

From the authorized phone, open that chat at the private Omnigent origin. Select **Plan work** and send one reviewed plan on the owned acceptance repository. Verify the native builder link, independent checks, exact draft commit, and native PR review. The [staging tool](../../integrations/omnigent/README.md#stage-a-chat-plan) lets the interactive agent draft a proposal. The signed-in owner sends the exact revision. [Private fixture and VPS preflight](VPS-PILOT.md)

### Trusted CLI tool permissions

The server defaults to the existing CLI permissions and approval behavior. Set
these variables in the **Omnigent server** service environment to enable an
alternate default for new eligible sessions.

```dotenv
FACTORY_TRUSTED_NATIVE_TOOLS=1
FACTORY_TRUSTED_NATIVE_OWNERS=factory-operator
FACTORY_TRUSTED_ISOLATED_HOSTS=host_0123456789abcdef0123456789abcdef
```

- List exact authenticated Omnigent account IDs in
  `FACTORY_TRUSTED_NATIVE_OWNERS`, separated by commas. Use accounts or OIDC
  authentication, or a private authentication proxy that strips incoming
  identity headers and supplies the verified identity. Keep the upstream server
  inaccessible to clients bypassing that proxy.
- List exact registered host IDs in `FACTORY_TRUSTED_ISOLATED_HOSTS`, separated
  by commas. The server checks that each requested host is live and registered
  to the approved owner. Adding a host attests that the deployment already
  confines its runner and every CLI child process to a disposable workspace.
  Use a dedicated isolated host or container with no host filesystem or
  daemon socket access. Keep publishing credentials outside the runner.
  A VPN controls network access. Process isolation needs its own boundary.
  Leave the host list empty if only managed Sendoff workers should qualify.
- A writable Sendoff job qualifies when the server resolves the configured
  Factory Docker launcher for the authenticated owner and finds the exact
  prepared, writable job in its private spool. Factory launches the CLI in the
  existing capped, read-only container with its workspace mount. Research
  and review still receive read-only workspace mounts. The split Codex broker
  keeps its existing ACP and executor policy. Pi and other harnesses keep their
  existing launch behavior.

A fresh normal chat using the ordinary Default selection can receive Codex full
access with approval policy `never`, Claude Code `bypassPermissions`, or Goose
`auto`. Goose receives the mode on its own native or ACP process for the
authorized session. Existing session and agent permission settings take
precedence, including a configured `permission_mode` or `yolo: false`. Orbit
and Factory role restrictions take precedence as well. The server binds the
grant to the owner, session, host, agent, harness and issuing server process.
Each launch checks the current grant. A server restart or observed change to
the trust settings expires existing grants. Restoring the previous settings
requires fresh sessions to receive the elevated default. A request served by
another process uses ordinary defaults for grants issued elsewhere. Apply
trust-setting changes by restarting the service so even a session unopened
during revocation loses its grant. Factory still requires the separate human
publication action.

To roll back, set `FACTORY_TRUSTED_NATIVE_TOOLS=0` or remove it, restart the
Omnigent server, and stop any elevated CLI processes that are still running.
Use fresh sessions to verify the restored defaults. A running CLI may have
already adopted its original launch settings.

The offline smoke exercises effective launch intents and workspace mount
options with the pinned patched Omnigent Python environment and installed
Factory extension.

```sh
PYTHONPATH="$OMNI_CHECKOUT" "$OMNI_CHECKOUT/.venv/bin/python" -m deploy.smoke_native_controller "$OMNI_CHECKOUT" --offline-launch-policy
```

For disposable deployment acceptance, run each turn with the option explicitly
off and on. Use an isolated fixture with synthetic accounts and model
responses, reselect **Default** in the browser, and record the tool result plus
every approval event from the start of the turn through completion. Record zero
explicitly when none occur. Check writable builders, nonmutating research and
review, and a denied outside-workspace probe. The stock managed-worker fixture
preloads `GOOSE_MODE=auto`. Use a separate acceptance launch environment with
that setting controlled at a prompt-capable baseline and record whether Goose
ran as `goose-native` or as the `goose` ACP harness. The offline smoke fixes the
ACP baseline to `smart_approve` and does not measure live approval events.

In an isolated acceptance run, Factory dispatched a writable Sendoff for each
setting. The fixture substituted host provisioning and runner transport, then
passed each job's seeded file and resolved launch settings directly to Codex
0.172.0 in a pinned rootless Linux image with a loopback model fixture. With
the option off, the native editor requested one approval for a one-line change
and received a one-time acceptance. With the option on, it completed the edit
with zero approval requests. Both turns produced the expected file contents.

## Check the route before live use

From the checkout, use the Omnigent Python environment, an already pulled pinned Caddy image, and the [deployment build's pinned Python image](../README.md#test-with-no-provider-account).

```sh
~/omnigent/.venv/bin/python -m deploy.omnigent.smoke --scratch /path/visible/to/the/daemon --systemd
```

The smoke uses the production Caddy relay, systemd's socket proxy, a disposable loopback server, and a mock model gateway. It checks socket permissions, zero published ports, worker-network HTTP and WebSocket delivery, Goose model discovery, and split subscription startup without a gateway. `--systemd` runs the startup checks in transient user services. Omit the flag to exercise the same checks directly. The fixture uses synthetic configuration and no provider or GitHub account. The [native Omnigent acceptance](../../integrations/omnigent/worker/README.md) separately checks managed workers, workspace fencing, and sealed handback.
