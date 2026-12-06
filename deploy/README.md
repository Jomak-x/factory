# Private one-VPS deployment

Run Factory as a dedicated unprivileged VPS user. Its Python controller stays on the host and uses that user's Docker engine. Only the controller can use the Docker socket or read the GitHub App key. Goose and the independent verifier receive disposable source snapshots. They get no Docker socket, host home directory, or publishing key.

Use CPython 3.12, Git, OpenSSL, a dedicated Docker engine, and private HTTPS access. The build script supports Linux x86-64 and ARM64. Its release asset, checksum, and parent image are pinned. Place the checkout at `~/factory` for the provided unit or adjust the unit's working directory to match. Keep the live data and secrets outside the checkout.

## Test with no provider account

From the checkout, run this before allowing live work. It uses real Goose and a fake model in a private Docker network. The Docker engine has to see the scratch directory used for bind mounts. On Cloud, use a private directory under `/workspace/scratch`.

```sh
scratch="$(mktemp -d)"
deploy/install-controller.sh "$scratch/venv"
deploy/build-images.sh > "$scratch/images.json"
"$scratch/venv/bin/python" -m deploy.smoke --images "$scratch/images.json" --scratch "$scratch"
"$scratch/venv/bin/python" -m deploy.smoke_live_controller --images "$scratch/images.json" --scratch "$scratch"
```

The smoke tests the authenticated loopback app, stopped backup and restore, a real Goose file edit through a mock model tool call, expected failure on the fixture base, passing checks in an offline verifier, and a structured reviewer response. It makes no GitHub requests or paid model calls. Set `FACTORY_DOCKER_HOST` to your dedicated Unix Docker socket if the default endpoint points elsewhere.

The live-controller smoke uses the same Goose and verifier images with a local bare Git remote and a GitHub API double. It exercises plan generation and approval, reproduces a reviewer challenge, verifies the repaired candidate, and kills the controller immediately after the local forge saves a draft. A fresh controller must recover that draft and its verified commit from disk without creating a duplicate.

## Exercise the full native path

First prepare the [native board checkout](../integrations/omnigent/native/README.md) and the [pinned Omnigent worker image](../integrations/omnigent/worker/README.md). From the Factory checkout, run the combined smoke with the same image receipt and a writable scratch directory visible to Docker.

```sh
PYTHONPATH="$PWD/integrations/omnigent/src:$PWD/integrations/omnigent/native/src" \
  "$OMNI_CHECKOUT/.venv/bin/python" -m deploy.smoke_native_controller "$OMNI_CHECKOUT" \
  --images "$scratch/images.json" \
  --worker-image factory-omnigent-worker:b4d8705-goose-1.61.1 \
  --scratch "$scratch"
```

The smoke sends approval through the authenticated Omnigent board API. It verifies two native worker chats, the reproduced reviewer challenge, the repaired candidate and draft head SHA, and the CI result from the local forge. It uses a disposable accounts server and model gateway. The [native PR browser check](../integrations/omnigent/native/tests/smoke_native_pr.py) exercises draft attachment, Omnigent's PR panel, and the Changes tab through a disposable review host.

## Provision the VPS

For the native board and managed workers, use the [Omnigent one-VPS service guide](omnigent/README.md). It provides the ordered service units and an isolated worker-to-Omnigent relay.

1. Prepare the dedicated service account, preferably with rootless Docker. Use the account's Docker socket for the build and controller. On a typical rootless install that is `unix:///run/user/<uid>/docker.sock`. Confirm the Docker user can read and write a controller-owned scratch mount before arming jobs. Keep the data directory private and on storage with a quota or separate bounded filesystem.
2. Install the controller and the sample images. On the VPS, run `deploy/install-controller.sh` with no arguments. Run `deploy/build-images.sh`, then copy the two printed immutable image IDs to an operator-owned copy of the [live config](../live.example.json). The example verifier is for the orders fixture. Build a separate pinned image for your repository's checks.
3. Install a GitHub App only on the chosen repository. Allow Contents write, Pull requests write, and Checks read. Allow Issues read only for labeled intake. Keep the private key as a controller-owned `0600` file. Grant the App no branch protection bypass. Keep workflows triggered by Factory branches read-only and free of privileged secrets, since test code can access any credentials granted to a workflow.
4. Configure the model gateway and verify access before approval. Review the gateway requirements below. Set `docker_host` to the dedicated Unix socket and `goose_network` to its internal model network. The controller rejects a non-internal network.
5. Save the environment file and install the user service. Fill the password before permitting tailnet access. Use private inputs for the account password, optional staging token, and provider credentials.

```sh
umask 077
mkdir -p "$HOME/.config/factory" "$HOME/.config/systemd/user" "$HOME/.local/share/factory/data"
cp -n deploy/controller.env.example "$HOME/.config/factory/controller.env"
install -m 0644 deploy/factory.service "$HOME/.config/systemd/user/factory.service"
```

Edit `~/.config/factory/controller.env` and set a strong random password and the absolute `FACTORY_CONFIG` path. Use a separate random staging token if enabling Omnigent plan staging. If both tools run on one VPS, configure staging through the private operator-approved Omnigent origin.

After the repository owner installs the GitHub App, set `live.repository`, `live.github_app_id`, and `live.github_private_key_file` in the private config. Leave `live.github_installation_id` unset or at the example value `0` and run this setup check from the Factory checkout on the VPS.

```sh
"$HOME/.local/share/factory/venv/bin/python" -m deploy.manage github-installation \
  --config "$HOME/.config/factory/live.json"
```

The command prints the installation ID after confirming the account, permissions, and single-repository access. Copy that ID into `live.github_installation_id` before running the full preflight or starting the service. If the config already contains an installation ID, discovery requires it to match the verified ID.

```sh
"$HOME/.local/share/factory/venv/bin/python" -m deploy.manage preflight \
  --config "$HOME/.config/factory/live.json" \
  --data "$HOME/.local/share/factory/data" --check-github
systemctl --user daemon-reload
systemctl --user enable --now factory
curl --fail --silent --show-error http://127.0.0.1:3000/healthz
```

The preflight checks profile skill digests and local check selections before checking the configured images, network, and account. With `--check-github`, it verifies the configured App and installation IDs, account, permissions, and that the installation can access exactly the configured repository. It uses a short-lived read-only token for the installation inventory, then verifies read-only access to the configured base branch. The [managed Omnigent service chain](omnigent/README.md) also supports a split Codex subscription. Its optional `--check-account` flag verifies the default subscription’s identity and included quota without inference. An administrator can enable lingering for the dedicated user if its services must survive logout. Check `journalctl --user -u factory` for startup failures.

For private browser access, serve the authenticated Omnigent origin through your private HTTPS access layer and keep the Factory controller on loopback. See the [Omnigent deployment guide](omnigent/README.md) for listener and bridge settings.

## Model gateway and verifier boundary

Provision an internal Docker bridge for the model route, for example:

```sh
docker network create --internal --opt com.docker.network.bridge.gateway_mode_ipv4=isolated factory-model
```

Attach the model gateway to that network. Its separate egress connection may reach only the approved provider destination with verified TLS. The gateway has no published port. The Goose container joins only the internal network and receives a dummy API key. The verifier starts with no network interface other than loopback.

For `goose_gateway`, supply the credential-free origin of the gateway on that network. Allow only model discovery and the configured OpenAI-compatible chat-completions route, including tool calls and streaming. Use `goose_base_path` if the chat route uses a different path. The gateway must validate the model name, cap request size and completion tokens, and inject the provider credential itself. Keep source, prompts, request auth, and tool arguments out of unsanitized gateway logs. Reject arbitrary proxy destinations and redirects. Verify these behaviors with an operator-owned fixture before using a real repository. [Goose provider settings](https://goose-docs.ai/docs/getting-started/providers) · [Docker bridge gateway modes](https://docs.docker.com/engine/network/port-publishing/)

Use a provider account with a verified hard spending limit or prepaid credits with auto-recharge disabled. Also configure gateway quotas and confirm requests are rejected when exhausted. Treat alerts and estimated budgets as monitoring. Keep paid routes disabled until these limits are verified for your account. Factory defaults to one active controller stage and bounds work by time and round limits. Goose can make several requests in one round.

Put trusted verification scripts and all dependencies inside a pinned verifier image. Use operator-defined argv in `checks`. For regressions, set an exact `base_failure_contains` marker and scope it with `task_keys` when appropriate. Leave the evidence script outside candidate-controlled paths. Candidate programs and tests run without provider keys or access to GitHub, so bake dependencies into trusted images. [Verifier example](images/verify_orders.py) · [Goose release and checksums](https://github.com/aaif-goose/goose/releases/tag/v1.61.1)

Trusted checks that spawn Chromium or many subprocesses can set `live.verifier_pids_limit` from 1 to 4096. The default is 128. For the native Factory Chromium acceptance workload, opt in to 512. The same candidate hit the 256-process limit ten times without an OOM. Two trials with the same image, check and timeouts passed at 512, peaking at 261 and 262 processes without hitting the limit. The verifier retains its existing network and filesystem isolation.

## Parallel controller stages

Set `live.parallel_verification` to `true` to let offline verification overlap model work. This defaults to the value of `live.parallel_builds`. A running verification keeps its stage reserved through container cleanup, so Factory can report **Stopping** until it can safely hand the workspace back. A cleanup failure fences new work until the original runtime can confirm that its labeled workers stopped. Use one controller for the data directory. [Docker container resource limits](https://docs.docker.com/engine/containers/resource_constraints/)

Factory reserves the files and directories approved on each task across plans and chats on the same controller. The plan editor lists **Files and folders to edit**. Use literal repository-relative paths. Directory scopes include their descendants and paths may name files that will be added. A task without declared paths, or a standalone board builder claim, reserves the whole repository. Factory rejects candidates and retained edits outside a task's approved paths.

Workers can read the whole checkout. After inspecting it, a builder can return `keep_write_paths` to keep a smaller claim. Factory confirms that worker has stopped, saves its allowed edits, releases the unused paths in one transaction, and resumes the same run. The board records the narrower claim, and later edits must fit the retained paths.

A queued PR with a time limit starts its window when Factory admits a root task to the worker pool and reserves that task's edit paths. Work waiting for a slot or overlapping claim stays queued without consuming that window.

Set `live.parallel_builds` to `true` for concurrent builds and reviews across approved Send offs, including requests from the same Orbit chat. This defaults to `true` for managed Omnigent with `live.capacity` configured. An explicit `false` keeps model stages serial and allows one background verifier when `live.parallel_verification` is enabled. With parallel builds enabled, set `live.parallel_workers` to cap the combined build, review, and verification stages. The default is the number of smallest stage reservations that fit in the memory pool, with at least two lanes, or four with no configured pool. The memory policy and approved model routes apply to every stage. Builders use isolated checkouts with disjoint edit claims. Overlapping paths wait until the holder releases them. Choosing **Queue** still lets current work in the same chat finish first. [Approved model routing](../docs/send-off-routing.md)

Roll out the controller, Omnigent provider, and rebuilt split Codex worker image together for same-login concurrency and conversation resume. Recheck the configured host memory pool and the value of `live.parallel_builds` when upgrading an existing deployment. [Split Codex worker setup](../integrations/omnigent/worker/README.md#optional-split-codex-worker-image)

The Factory board's **Editing access** section shows reservations. A stopped builder releases its paths or transfers them into the retained checkout on **Take over**. An unconfirmed stop keeps its reservation until Factory confirms cleanup. Use **Release editing access** after stopping edits, or **Reverify workspace** to submit an exact commit and release the paths. Release any open handbacks before disabling reservations with `live.repository_write_reservations: false`. Reservations cover a single controller. Approval, verification, and GitHub merge requirements continue to govern publication.

Set `live.parallel_ci_observations` to `true` to let GitHub status reads for two different drafts progress independently. It defaults to `false` for serial CI reads. Manual Sync and background refreshes share the read limit, and refreshes for the same draft stay in order. New drafts can use a free slot immediately. The background observer still waits about a minute between checks of the same draft. Factory respects confirmed GitHub rate-limit cooldowns across its GitHub App requests. [GitHub REST guidance](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api)

Parallel mode uses SQLite rollback journaling on runtimes that report a version older than the upstream WAL-reset fix, including distributions whose version strings can hide backports. The journal switches during exclusive startup after the runtime check and worker cleanup. [SQLite WAL-reset advisory](https://sqlite.org/wal.html)

### Reserve memory and use an overflow verifier

On Linux, set `live.capacity` to enable admission control. For a host with roughly 19 GiB of RAM, a starting policy is `{"headroom_mib": 4096, "pool_mib": 12288, "model_mib": 6144, "verifier_mib": 2048}`. Size the model reservation for the sum of the configured executor, broker, and chat limits. Size the verifier reservation to cover `runner_memory`. Reservations are held until the stage exits. Protect Omnigent and Factory with systemd `MemoryLow` on their services and enough protection in each ancestor cgroup.

An approved Send off waits in the queue if the primary worker has insufficient memory at intake. With pooled builders and repository reservations, Send starts a time-limited PR immediately when there is capacity and at least one task without dependencies has free edit paths. While a sent PR waits, the scheduler checks its eligibility whenever a worker slot is free, including while other projects have runnable work. Factory pins the base and reserves the paths at builder dispatch. If another writer takes the paths after admission, the builder waits and the active deadline keeps running. Auto projects can accept new tasks as soon as Send activates them. A stage that runs short of memory waits and retries every 15 seconds.

For verification overflow, configure `live.remote_verifier` with `host` (`username@host`), absolute `identity_file` and `known_hosts` paths, the remote `image` pinned by digest, `check_names` matching the trusted checks that work there, and `memory_mib`. Changing the remote image or the eligible check list requires a fresh approval. Factory keeps both sides of a verification on the same worker for each attempt. Builder and reviewer stages run on the primary host.

Run `python -m factory.remote_verifier --state /path/to/private-state --image sha256:…` as the forced command on a dedicated unprivileged SSH account with rootless Podman. Restrict the SSH key and network ingress to the controller, and preload the digest-pinned image that implements the named checks. Give the worker no model or GitHub credentials. It accepts one bounded snapshot at a time and runs it with the network disabled. Verify the same fixture checks on the remote architecture before enabling that image for new approvals.

Checks with required output lines need a remote worker that returns matches from the full stream. If an older worker returns a tail-only receipt, affected verification waits for local capacity. Upgrade the remote worker and restart the Factory controller to restore overflow for those checks.

## Back up and restore

Back up the complete data directory when the controller is stopped. The helper holds the controller lock and checks SQLite and Git integrity before archiving. Store the private archive separately. Back up the operator config and secrets using the account's secure secret backup mechanism. Keep private keys out of the Factory data directory.

```sh
systemctl --user stop factory
"$HOME/.local/share/factory/venv/bin/python" -m deploy.manage backup \
  --data "$HOME/.local/share/factory/data" \
  --archive "$HOME/factory-data-backup.tar.gz"
systemctl --user start factory
```

Use a cleanly stopped controller for a portable backup. Backup and restore warn if the saved worker runtime is unclean or unverified. Keep that archive for recovery or inspection. Reopen the original data on its original runtime and path, stop Factory cleanly, and take a new backup before moving it.

Restore to a new path with `python -m deploy.manage restore --data /new/path --archive /path/to/backup.tar.gz`. The helper validates SQLite, verifies that the Git repository is self-contained, and checks that resumable runs still have their exact commits. Point the stopped service's `FACTORY_DATA` at that path and start it. Keep the old directory until the restored Omnigent board and target project evidence are verified.
