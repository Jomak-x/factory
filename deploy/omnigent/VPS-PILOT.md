# Private Omnigent VPS pilot

The VPS pilot uses a disposable, accounts-authenticated Omnigent instance and the Factory Orders fixture. The controller API binds to loopback. The fixture exercises real Git workspaces and the review loop with deterministic responses and simulated PRs.

| Component | Pilot setting |
| --- | --- |
| VPS | `coding-agent-vps`, Ubuntu 24.04.5 LTS, x86-64 |
| Capacity at preflight | 10 CPUs, 19,992,704 kB of RAM, 482 GB of disk free |
| Pilot directory | `/home/ubuntu/factory-pilot-20261201.kk9BhJ`, mode 700 |
| Ports | Omnigent on `127.0.0.1:13010`, Factory on `127.0.0.1:13011` |
| Omnigent revision | `b4d8705dd968b128a50344d66ca866643fd9ef5b` |
| Local tools | uv 0.13.9, Node 24.22.3, pnpm 11.15.1, Codex CLI 0.172.0 |
| Worker runtime | Rootless Docker 29.9.2, Buildx 0.31.0, Unix socket at `run/docker.sock` |
| Fixture login | `factory-operator`, credential stored in `operator/fixture-login.env` with mode 600 |

The existing VPS host key and SSH authentication were verified through the managed Codex Cloud Tailscale TCP proxy. Source, tools, package caches, and fixture credentials live inside the pilot directory. The fixture launch uses an isolated data directory and retains logs under `log/`.

The r3 preview is running on the two loopback ports. Both health endpoints returned 200 after cutover, which preserved the r2 fixture account and run data. The served native chat JavaScript matched the compiled asset containing **Discuss in chat** and **Reverify**. The authenticated r3 smoke passed Plan, single and stacked drafts, bounded Auto, stale board claims, investigator–builder–reviewer handoff, and a pinned read-only swarm.

The rootless VPS passed the standalone smoke with the pinned Goose and verifier images. It exercised a real Goose tool call against a local mock model, an expected baseline failure and passing repair in the offline verifier, and a stopped backup and restore. The full managed fixture also passed on the VPS. The source chat launched two real Omnigent worker sessions, the independent verifier reproduced the reviewer's objection, and the repaired commit was attached to a draft and mock CI in the same chat. The verified fixture commit was `d604329c5cc8f41aa60334b1b12ab52d93b8f26c`.

## Restart rehearsal preview

The updated build ran beside r3 on VPS loopback ports `13012` (Omnigent) and `13013` (Factory). It uses separate state under `/home/ubuntu/factory-pilot-20261201.kk9BhJ/run/nightly-rehearsal.TqKZJw`. On the VPS, authenticated Chromium sent off a plan at desktop width and opened the verified result at 390 px. A separate stacked Auto job had one verified simulated draft and two queued tasks when its controller was killed. User systemd restarted the test service. The first draft kept its PR number and commit, and all three tasks finished with one stored draft each. The dependent branch used its parent's recovered commit. Both r3 services returned 200 afterward.

The idle rehearsal was then updated with the tested checkpoint and renewal UI. The prior build remains available for rollback. Both private previews passed their health checks after the update.

The idle rehearsal also received the reported-token view and updated controller. Its native app assets match the combined Codex and MLflow test build. Both preview instances passed their health checks.

For desktop review while the rehearsal service is running, an owner with tailnet SSH access can use `ssh -NT -L 127.0.0.1:13012:127.0.0.1:13012 ubuntu@100.106.190.25`, then open `http://127.0.0.1:13012/c/2ab838f69cdd4332958b0c081fc7cd4d`. The synthetic login stays in `operator/login.env` under the rehearsal directory. The service restart test used the existing user manager. A host reboot and mobile tailnet login remain part of live acceptance.

## Run the fixture checks

The test connects to an already running Omnigent overlay and verifies that the backend is the Orders fixture before staging a plan. It exercises source-chat approval, an exact-commit review challenge and result, Plan-only, single draft, stacked drafts, and Auto. It also checks stale board claims, a linked investigator–builder–reviewer thread, and a read-only swarm over the pinned Git tree.

```bash
pilot=/home/ubuntu/factory-pilot-20261201.kk9BhJ
omni_checkout="$pilot/sources/omnigent-chat-r3"
factory_checkout="$pilot/sources/factory-chat-r3"
"$omni_checkout/.venv/bin/python" "$factory_checkout/deploy/smoke_vps_chat.py" \
  --operator-env "$pilot/operator/fixture-login.env"
```

Run the separate managed-worker fixture from that Factory checkout. It creates its own accounts server and a temporary Git repository and uses the pinned image receipt. It exercises actual worker containers with mock model and forge endpoints.

```bash
cd "$factory_checkout"
export PATH="$pilot/run/worker-build-venv/bin:$pilot/tools/docker-engine:$pilot/tools:$PATH"
export DOCKER_CONFIG="$pilot/run/docker-cli"
export FACTORY_DOCKER_HOST="unix://$pilot/run/docker.sock"
export PYTHONPATH="$factory_checkout/integrations/omnigent/src:$factory_checkout/integrations/omnigent/native/src"
"$omni_checkout/.venv/bin/python" -m deploy.smoke_native_controller "$omni_checkout" \
  --images "$pilot/run/images.json" \
  --worker-image factory-omnigent-worker:b4d8705-goose-1.61.1 \
  --scratch "$pilot/run/smokes"
```

An operator who already has tailnet SSH access can use a local port forward while the fixture is loopback-only. Keep the local port the same as the application origin.

```bash
ssh -NT -L 13010:127.0.0.1:13010 ubuntu@100.106.190.25
```

Then open `http://127.0.0.1:13010/c/e58f4f8bbe7e4bcebc0cd9928a2d8192` in that computer's browser and sign in with the fixture account to inspect the r3 test runs.

## Private phone access

The current Tailscale DNS name is `coding-agent-vps.tail5a8376.ts.net`. MagicDNS is active. The latest VPS preflight found zero certificate domains and zero configured web routes. A tailnet owner can enable **HTTPS Certificates** under **DNS** in Tailscale before this preview is reachable by phone. The tailnet ACL must also allow the intended device to reach the VPS on TCP 443. [Tailscale HTTPS certificates](https://tailscale.com/kb/1153/enabling-https)

After HTTPS is available, use `https://coding-agent-vps.tail5a8376.ts.net` as the rehearsal's `OMNIGENT_ACCOUNTS_BASE_URL` and `OMNIGENT_FACTORY_PUBLIC_ORIGIN`, and as its controller `omnigent.ui_url` if configured. Restart the selected services with that exact origin. Check `tailscale serve status` for an unoccupied HTTPS listener, then use `tailscale serve --bg --https=443 http://127.0.0.1:13012` for the current rehearsal. The older r3 preview uses port `13010` and its own accounts configuration. Both Factory listeners, `13011` and `13013`, stay on host loopback. Verify the Factory bridge rejects an unauthenticated request, then sign in from the authorized phone. [Tailscale Serve](https://tailscale.com/kb/1312/serve)

## Codex subscription and live draft

The official pinned Codex CLI is installed in the pilot directory. The credential-free Codex-native worker image also built on the VPS as `sha256:9302b2507c67b51478ce79f867aae8e5354f724540085f7b99d7688ed9e49191`. Its offline test confirmed it was signed out and had the bundled Bubblewrap helper. The worker's unchanged isolation rejected Bubblewrap's attempt to create a nested namespace before the workspace-write and dummy credential-denial assertions could run. A supported credential-isolated runner must pass this preflight before using subscription credentials. The running pilot continues to use the local fixtures.

The [repeatable offline isolation check](../../integrations/omnigent/worker/README.md#optional-codex-native-worker-image) confirmed that the outer VPS worker could read the synthetic credential. The inner probe exited 1 during namespace creation. A direct probe under the worker's standard profile also returned `EPERM` for `unshare(CLONE_NEWUSER)`. The pinned Docker 29.9.2 seccomp profile is sufficient to reject the namespace call with all capabilities dropped. [Pinned Docker policy](https://github.com/moby/moby/blob/docker-v29.9.2/vendor/github.com/moby/profiles/seccomp/default.json)

The new split worker fixture passed through the native Omnigent ACP profile on the VPS in a disposable accounts server. The chat host, account broker, and offline repository executor had the expected separate mounts and networks. The authenticated owner filesystem API saw the chat-host test file and returned 404 for the account directory. Native shell and patch work, the exact assistant reply, and sealed handback passed. Both r3 services remained healthy before and after. The split image ID was `sha256:fba7a094331c2b9e342dc0e981c202e88e16141d5963e1479cf6d5507400c9e7`. The model was a local fixture. [Repeat the split smoke](../../integrations/omnigent/worker/README.md#optional-split-codex-worker-image)

The updated image `sha256:594af8f2dda0997a2b3e21646a04d52c4d4a8dbd6c9e81ad396258a6ce18bcde` also passed the persistent subscription fixture on the VPS. The real AppServer used a synthetic account over TLS through Squid, ran the native tool and patch cycle, and left the account untouched after fencing. A second probe saw the held lease during inference. The configured quota threshold stopped a fresh turn before further inference. A separate credential-free VPS test verified TLS to both official provider hosts through the production proxy policy, and direct access from the account network was blocked. Both tests used disposable services. [Persistent accounts](../../docs/accounts.md#connect-a-split-codex-subscription)

The full controller then passed with the split Codex route and no Goose gateway. A browser approved the pinned plan with **Send off**. The real Codex AppServer used the isolated synthetic TLS provider, ran two builders and two read-only reviewers in separate native sessions, and applied both candidate edits in the isolated executor. The production verifier reproduced the first objection and verified the repaired commit `f3d63c73509cbc3de05e720c7242f09010c2996e`. The local forge returned the draft and simulated CI at that commit. Desktop and 390 px Chromium reopened the receipt in the original chat. The review bundle includes the run receipt, screenshots and the repeatable test harness.

A second full controller test raised synthetic usage at the repair worker's own Codex preflight. The worker was fenced before repair inference, retaining the reproduced challenge and the failed workspace at `d60a19b7e65345a9d7f5fa560e6499cf345fbf6a`. The original chat blocked early resume and required explicit renewal when the synthetic test aged the project window. From its 390 px drawer, the operator renewed the same 30-minute window and then separately resumed the same run and account. The repaired result passed trusted checks and returned once with simulated CI at `f5de41ec3f8c5a67420a439b05a97158e0b996db`.

The next full controller test repeated quota recovery and exported OpenTelemetry to a disposable loopback MLflow 3.18.0 server. The 11 retained traces include nine workflow stages, planning and replay. Desktop and 390 px Omnigent showed the same 250 reported tokens as the completed workflow stages. The published draft, linked by the original chat and approved revision, matched `cd7e2276b0610eaddd8a95ea6191e4fab06f9cf6`. The replay checked the failed and repaired candidates and passed the separate pinned control. Its improvement plan awaited approval. The same traces survived a tracking restart. [MLflow service and trace setup](../../docs/observability.md)

The board-to-Codex fixture found one seeded TODO in two overlapping read-only scopes, approved it as one task, and reproduced its line digest when staging. **Send off** launched two real Codex builder attempts that both received the pinned investigation receipt. The native board thread recorded the investigator, first build, reproduced reviewer challenge, repair, and acceptance. The reviewed draft and simulated CI matched `6ae95cdc56d1ef0de18754361dfe0e20a4ee864b`. This fixture still uses the isolated synthetic provider and forge.

The takeover fixture held the synthetic model after the real Codex executor patched its checkout. **Pause queue** held future stages, and **Take over** fenced all three managed containers before exposing the exact edit. The operator edited the private host checkout. **Reverify workspace** queued the operator commit while paused. **Resume queue** started independent verification and read-only review. Desktop and 390 px Chromium displayed one simulated draft with CI on that same commit. Local regression tests covered edits arriving at worker handback and separate checkouts after retry.

The bounded Auto stack test used native **Send off**, the real isolated Codex runtime, and a disposable local Git forge. A simulated owner squash-merged the parent into a distinct `main` commit. The child rebuilt on that commit and received fresh trusted checks and read-only review. The forge recorded two draft creations and one update to the same child draft, with simulated CI at `433d8204fa3e127ccc15fda5f100492383ca5047`. Desktop and 390 px Chromium saw the evidence in the original chat. The stable private rehearsal was updated after the test passed, and both previews returned healthy responses.

The real Codex runtime also ran a repair in a disposable VPS controller with synthetic model responses and a local forge. The first controller exited after the forge created its draft and before Factory received the response. A fresh process recovered its durable publication intent, verified SQLite integrity, and showed the existing draft and simulated CI at `664ba2089803fb9f71d5e3bcdca0a80762aa2074` in the original chat on desktop and 390 px Chromium. The forge saw one draft creation and recovery made zero model requests. The review bundle includes the independent restart receipt.

With the runtime check enabled, the same VPS path recovered the existing Codex fixture draft and simulated CI after a hard exit. In a separate smoke, an owned networkless Docker container outlived a disposable controller process. Factory rejected startup from the moved data directory, preserved the old record, and stopped the container after the original path was restored. The private rehearsal was updated, and both current previews passed their health checks. [Overnight startup and migration](README.md#keep-auto-running-overnight)

The expired-window rehearsal repeated the hard exit with the real Codex runtime and a simulated provider and forge. The harness aged the disposable project's window after the forge saved the draft. A fresh process returned the exact existing draft at `137d54bd1b1a9f0b66f48896a6688f94ecfe809b` to the original chat. Native desktop and 390 px Chromium showed simulated CI while the window remained expired. The forge logged one total draft creation and recovery made zero model requests.

The VPS also ran the startup dispatcher in transient user systemd units. Split subscription configuration passed its local deployment checks. The Goose path required the advertised gateway model, including after switching the fixture back to Goose. The production relay carried HTTP and WebSocket traffic over its mode-0600 Unix socket with zero host ports. The two r3 health checks returned 200 before and after. [Service chain and smoke](README.md#check-the-route-before-live-use)

Provision the live account in a dedicated broker container using the restricted egress policy. Use a mode-0700 directory such as `$pilot/operator/codex-primary` with the pilot's verified rootless Docker user `0:0`. The setup prints the official time-limited device code and provides a separate identity probe for the two route identifiers. The running VPS preview uses the isolated fixture. The authorized subscription still needs device sign-in and a bounded live acceptance run. [Egress preflight and broker login](CODEX-EGRESS.md#provision-one-subscription) · [Controller and Omnigent account settings](../../docs/accounts.md#connect-a-split-codex-subscription)

The VPS has no configured GitHub App for the pilot. The selected `Jomak-x/factory` repository had no branch refs in the Cloud connector check. Live draft acceptance needs a repository with a base commit and a scoped installation, plus a trusted verifier with repository-specific checks. Follow the [production VPS setup](README.md) for worker isolation and scoped publication. The pilot does no external PR mutation.

Docker was absent during preflight. The VPS added Ubuntu's signed `uidmap`, `rootlesskit`, and `slirp4netns` packages and their two direct library dependencies, with zero package upgrades or removals. The official Docker 29.9.2 static release runs in the pilot with Ubuntu's stock RootlessKit AppArmor profile. Set `DOCKERD_ROOTLESS_ROOTLESSKIT_DETACH_NETNS=false` to match Ubuntu's packaged RootlessKit. The daemon reports rootless mode and supports an internal isolated bridge, with data and socket in the pilot directory. Its standard host daemon socket is unused. [Docker rootless prerequisites](https://docs.docker.com/engine/security/rootless/#prerequisites) · [Ubuntu AppArmor and rootless Docker](https://docs.docker.com/engine/security/rootless/troubleshoot/)

The bind-mount check showed that container UID 0 maps to the unprivileged VPS user on this dedicated rootless daemon. Use `docker_user: "0:0"` for Factory, `worker_user: "0:0"` for the Omnigent managed provider, and `FACTORY_OMNI_RELAY_USER=0:0` for the relay when reusing this daemon. The test harness selects that mapping automatically. Private files retain their original ownership and modes.

The detached fixture survived SSH disconnect. The restart test did not reboot the host. The read-only enrollment preflight reported `Linger=no`.

## Keep the dedicated pilot daemon across a reboot

The generic rootless drop-in targets `docker.service` at the standard runtime socket. Use these templates when moving the pilot's separate Docker socket and CLI into the user service chain. Review them before installing. Preserve the existing daemon data directory to retain its images, isolated bridges, and proxy restart policy.

```sh
umask 077
templates=deploy/omnigent/units/pilot-rootless
omni_config="$HOME/.config/factory-omnigent"
user_units="$HOME/.config/systemd/user"
mkdir -p "$omni_config" "$user_units"
cp -n "$templates/pilot-docker.env.example" "$omni_config/pilot-docker.env"
cp -n "$templates/pilot-daemon.json.example" "$omni_config/pilot-daemon.json"
```

Set the absolute Docker tools path and JSON path in `pilot-docker.env`. Set `hosts` to the approved Unix socket only and preserve its private parent directory. For an existing daemon, keep its `DockerRootDir`, storage driver, and snapshotter settings. `docker --host "$pilot_socket" info --format '{{.DockerRootDir}} {{.Driver}} {{json .DriverStatus}}'` reports that state when `pilot_socket` is the approved Unix URI. Set `exec-root` and `pidfile` inside this user's `/run/user/<uid>/factory-pilot-docker` directory. The service creates that directory with mode `0700`. Match the daemon endpoint in Factory's `live.docker_host`, Omnigent's provider `docker_socket`, and the relay's `FACTORY_DOCKER_HOST`.

Select the same socket explicitly when running the Docker commands for the [account proxy and device enrollment](CODEX-EGRESS.md). In that operator shell, clear `DOCKER_CONTEXT`, export `DOCKER_HOST` with the approved `unix:///` URI, and verify `docker info --format '{{json .SecurityOptions}}'` reports `name=rootless`. Run `dockerd --validate --config-file <absolute-path-to-pilot-daemon.json>` using the pinned pilot executable and review the settings before cutover.

```sh
install -m 0644 "$templates/factory-pilot-docker.service" "$user_units/"
for service in factory factory-omnigent factory-omnigent-relay; do
  install -d "$user_units/$service.service.d"
  install -m 0644 "$templates/docker-client.conf" \
    "$user_units/$service.service.d/pilot-docker.conf"
done
```

Use the pilot drop-in in place of the generic rootless drop-in. Stage these files before a maintenance window. During cutover, pause the queue, stop the stack and the old detached daemon, and confirm that the new unit exclusively owns its socket and data. After `systemctl --user daemon-reload`, start `factory-pilot-docker.service` and verify its dedicated socket and data root. Then start the Factory stack and verify both health endpoints before resuming. Enable the Factory target and obtain administrator authorization for [user lingering](README.md#keep-auto-running-overnight) when scheduling an unattended boot test. The pinned Docker setup uses user-service notification and delegated cgroups. [Docker rootless service template](https://github.com/moby/moby/blob/docker-v29.9.2/contrib/dockerd-rootless-setuptool.sh#L341-L367)
