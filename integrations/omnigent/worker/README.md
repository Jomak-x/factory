# Managed Omnigent worker image

This image runs the same Omnigent source revision used by the Factory integration and adds Goose ACP 1.61.1. It is for the `factorydocker` provider on a same-host Linux Docker deployment. It uses Omnigent's headless `goose` harness. Terminal-specific harnesses and repository-specific toolchains need their own image additions.

## Build

Use Linux with Python 3.12, pip, uv, Git, Docker, curl, tar, and bzip2. The build host and Docker daemon need the same CPU architecture. The recipe selects the Linux amd64 or arm64 Goose archive and selects Bookworm-compatible Python wheels. The official Omnigent checkout must contain commit `b4d8705dd968b128a50344d66ca866643fd9ef5b`. Local checkout edits do not enter the worker image.

```sh
integrations/omnigent/worker/build.sh /path/to/omnigent
```

Use `FACTORY_DOCKER_HOST` to select the same local Docker socket as Factory and Omnigent if the default differs. The recipe fetches official source dependencies using the upstream hash-locked requirements and validates the release archive checksum. Docker installs the prepared files without network access. It uses a pinned official Python Bookworm image, runs `pip check`, then runs `omni host --help` and `goose acp --help` with networking disabled. The final stdout line contains the local `worker_image` ID and its source versions. Copy the `worker_image` value into `sandbox.factorydocker.worker_image` on the host running that same daemon.

The published Omnigent host image carries an upstream high sandbox UID and GID for OpenShell. Standard subordinate UID mappings on the Cloud rootless Docker daemon could not unpack it. This worker image uses the provider's configured container UID:GID and omits the separate OpenShell user. [Official host images](https://github.com/omnigent-ai/omnigent/blob/b4d8705dd968b128a50344d66ca866643fd9ef5b/deploy/docker/README.md) · [Goose release](https://github.com/aaif-goose/goose/releases/tag/v1.61.1)

The image includes the host CLI and ACP harness and uses no model credentials. Finish the [managed provider setup](../README.md#use-omnigent-as-the-live-factory-builder) to attach it to the private Omnigent server and an approved capped model route. Validate a real inference turn on an owned demo repository before enabling unattended builds.

## Private worker access to Omnigent

Factory and Omnigent can stay on VPS loopback. A worker on Docker's isolated bridge needs a separate `worker_server_url` that reaches just Omnigent. The Cloud rootless test used a host-local Unix socket relay to Omnigent's loopback port. A small sidecar on the isolated bridge mounted that socket, listened only on the Docker network, and forwarded HTTP and WebSocket bytes. It published no TCP port to the host. Point `sandbox.factorydocker.worker_server_url` at that sidecar's internal address. Keep model calls on the same isolated network through the capped gateway. Give the bridge sidecar only the relay socket and keep the Docker daemon socket outside it and the worker.

The pinned image uses Docker as the workspace isolation boundary. In the registered Goose builder profile, use `executor.harness: goose` and `os_env.sandbox.type: none` for this provider. Trying to add a second host-level sandbox inside this image requires additional tools and can fail at turn startup. The provider still enforces a bounded read-only Docker container with a single writable workspace mount.

## Capped Goose ACP route

For an internal OpenAI-compatible gateway that injects its own provider authorization, build a thin derivative of the local pinned worker image. Use the tag produced by the image build for the `FROM` reference. Keep provider credentials in the gateway. The client value below is a placeholder.

```dockerfile
FROM factory-omnigent-worker:b4d8705-goose-1.61.1
ENV GOOSE_PROVIDER=openai \
    HARNESS_GOOSE_PROVIDER=openai \
    GOOSE_MODEL=approved-model-name \
    GOOSE_MODE=auto \
    OPENAI_HOST=http://model-gateway:9080 \
    OPENAI_BASE_PATH=v1/chat/completions \
    OPENAI_API_KEY=factory-gateway-placeholder \
    OMNIGENT_RUNNER_ENV_PASSTHROUGH=OPENAI_HOST,OPENAI_BASE_PATH,GOOSE_PROVIDER,GOOSE_MODEL,GOOSE_MODE,HARNESS_GOOSE_PROVIDER
```

Pin the resulting derivative's local image ID in the provider config. Use a provider-approved agent profile with the same model name and the three specific gateway variables:

```yaml
name: factory-goose-builder
description: Build approved plans in the Factory-managed workspace.
executor:
  harness: goose
  model: approved-model-name
os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: none
  env_passthrough: [OPENAI_HOST, OPENAI_BASE_PATH, OPENAI_API_KEY]
```

The Cloud smoke used a disposable Omnigent accounts server and the real managed provider with these settings. The gateway returned a test tool call. Goose edited a fresh fixture through the native Omnigent session. The controller stopped the worker, imported the sealed file, preserved its Git metadata, and removed the spool job. The test used local fixture authentication and a mock model.

## Optional Codex-native worker image

Build the pinned Omnigent base image first, then build the credential-free Codex variant on the same Docker daemon.

```sh
integrations/omnigent/worker/build-codex.sh
```

The variant uses OpenAI Codex 0.172.0 from the official platform-specific npm distribution. The build verifies the pinned npm integrity before unpacking the native CLI, its sandbox helper, code-mode host, and ripgrep. It also verifies the Debian Bookworm tmux dependencies. The Docker build runs without network access. At the end it runs the CLI checks as a non-root user in a read-only container and validates the included agent bundle with Omnigent's registration parser. Linux x86-64 and arm64 downloads are pinned. The Cloud build was verified on x86-64. [OpenAI Codex releases](https://github.com/openai/codex/releases/tag/rust-v0.172.0) · [Official npm package](https://www.npmjs.com/package/@openai/codex/v/0.172.0)

The agent profile is in [codex-agent/config.yaml](codex-agent/config.yaml). Register it through Omnigent and connect the registered agent ID to the matching account route. It selects native Codex and opts out of Omnigent's unattended full-bypass mode. The provider fences each disposable workspace and mounts planner and reviewer snapshots read-only. The app-server and credentials remain deployment setup. See [Model accounts](../../../docs/accounts.md) for the route contract and live checks.

Treat the app-server status socket as a privileged local connection. The official CLI proxy exposes app-server RPC, including turn creation. A socket on an account host can report quota to Factory, while a Codex turn started on that host would execute tools there. Keep the socket outside job containers. Omnigent's device login signs in one connected host, and its native integration resolves the account from that host's Codex installation. This image adds the native runtime and profile without copying login files into the workspace or image. Before enabling subscription jobs, prove that the chosen host or provider can sign in, allow only approved egress, and run repository tools within a sandbox that cannot read credential files or the full RPC socket. [Omnigent owner-host device login](https://github.com/omnigent-ai/omnigent/blob/b4d8705dd968b128a50344d66ca866643fd9ef5b/omnigent/server/routes/hosts.py#L2088) · [Codex permissions schema](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/config.schema.json)

The Cloud and VPS smokes both built the image and verified it was signed out. A separate fake-credential test applied an explicit Codex filesystem profile under the existing read-only, dropped-capability worker flags. On both daemons Bubblewrap could not create a nested user namespace, so the tool never ran. Live credential isolation still needs a supported host or provider where the tool sandbox can be proved with substitute credentials before operator sign-in. [VPS pilot evidence](../../../deploy/omnigent/VPS-PILOT.md)

Codex 0.172.0 requires Bubblewrap for filesystem-restricted policies that isolate app-server sockets. With legacy Landlock selected, the unchanged Cloud worker rejected explicit credential denial, a narrow read allowlist, and workspace-only writes before executing a tool. [Pinned sandbox policy](https://github.com/openai/codex/blob/3d86e43b075adeba2193ec5c22ac92f55afd82e6/codex-rs/linux-sandbox/src/linux_run_main.rs#L465)

From the Factory checkout, run the offline preflight with the same local image, Docker daemon, and numeric UID:GID as the managed worker.

```sh
python3 -m integrations.omnigent.worker.check_codex_isolation \
  --image factory-omnigent-worker:b4d8705-codex-0.172.0 --worker-user 0:0
```

The example uses the dedicated rootless pilot's worker UID. Specify `--docker-host` for a dedicated socket or set `FACTORY_DOCKER_HOST`. The preflight first checks that the outer container can read its private dummy credential. It then requires the restricted tool to read and write the disposable workspace while denying the dummy credential. Exit 0 means both conditions passed. Exit 1 means the isolation check failed. Exit 2 means the runtime or test setup was unavailable. The command uses a network-disabled disposable container and synthetic data.

## Optional split Codex worker image

Build the pinned Codex worker first. The split image adds the Factory extension wheel and the official Agent Client Protocol Python wheel at version 1.1.0. Use Python 3.12 with pip, setuptools 77 or later, and wheel on the build host.

```bash
integrations/omnigent/worker/build-codex-split.sh
```

For an offline build, set `FACTORY_ACP_WHEEL` to a prefetched PyPI wheel. The script verifies its pinned SHA-256, builds the local extension wheel without a package index, installs both wheels in the existing Omnigent environment with Docker networking disabled, and validates the agent bundle in an offline test container. The output gives the image ID for `factory-omnigent-worker:b4d8705-codex-split-0.172.0`.

The `factorycodex` fixture provider launches three separate instances of the image. The native Omnigent chat host sees its own configuration and a read-only bind of the one-job ACP socket directory. The account broker runs the ACP adapter and official Codex AppServer on a dedicated internal mock-model network. The Codex tool executor alone receives the repository and has no network. Factory stops all three before returning the sealed workspace.

The split broker enables Codex's native subagents and allows five concurrent children per session. Codex V1 also limits nesting to one level. Builders delegate independent discovery while keeping edits in the primary worker. Reviewers can delegate focused regression analysis and confirm each blocking finding themselves. Factory disables native delegation in controller-dispatched read-only helper jobs so an approved helper cannot start additional model work. Worker chats show typed collaboration events and count distinct children reported as started and completed. The primary thread's totals stay separate from any observed child usage, with coverage recorded for the children that supplied a usage sample. [Pinned Codex agent settings](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/config.schema.json)

Split Codex builders and reviewers retain their own native conversation across rounds of the same attempt. Each round launches a new disposable host and pins its new executor before sending feedback. The private worker spool retains the matching completed rollout and its token totals after fencing, scoped to the run, attempt, pinned base, role, account, and model. Ordinary review returns to the approved split Codex builder. A separately approved required-CI model escalation uses its own conversation. Pi retains its approved repair routing. The board records when a new worker chat continued an existing native conversation. Deleting a Send off removes its retained context.

Run the isolated fixture from the Factory checkout with the digest-pinned `models.json` in `evidence/codex-exec-fixture` of the review bundle. Install the same pinned Omnigent CLI and preload the Python relay image referenced in `deploy/smoke.py`.

```sh
PYTHONPATH="integrations/omnigent/src" \
  /path/to/omnigent/.venv/bin/python -m integrations.omnigent.worker.smoke_split_codex \
  --omni /path/to/omnigent/.venv/bin/omni --models /path/to/pinned/models.json \
  --scratch /tmp
```

The smoke registers `acp:factory-codex-split` through the included agent bundle and creates a disposable Omnigent account. Use `--container-user` to match the daemon's host bind owner when auto-detection is unsuitable. The provider uses a local model fixture and remains unavailable through the production controller's normal configuration.

### Repeat the account gate check

Run the pinned CLI in a network-disabled container with loopback mock account and quota endpoints. The probe writes its synthetic identity and token fixtures into the container's disposable `/tmp`. It checks that exactly the same AppServer admits a permitted account and refuses missing quota, high usage, and mismatched identity before a thread starts.

```sh
docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --user "$(id -u):$(id -g)" \
  --tmpfs /tmp:rw,nosuid,nodev,size=64m,mode=1777 \
  --tmpfs /workspace:rw,nosuid,nodev,size=8m,mode=1777 \
  --mount "type=bind,src=$PWD/integrations/omnigent/src,dst=/factory-source,readonly" \
  --mount "type=bind,src=$PWD/integrations/omnigent/worker/smoke_codex_account.py,dst=/probe.py,readonly" \
  --mount "type=bind,src=/absolute/path/to/pinned/models.json,dst=/models.json,readonly" \
  --env PYTHONPATH=/factory-source --entrypoint /opt/omnigent/bin/python \
  factory-omnigent-worker:b4d8705-codex-split-0.172.0 /probe.py --models /models.json
```

Use the same bind owner verified for your daemon. The dedicated rootless VPS pilot uses `0:0`.

[Omnigent custom ACP agents](https://github.com/omnigent-ai/omnigent/blob/b4d8705dd968b128a50344d66ca866643fd9ef5b/docs/AGENT_YAML_SPEC.md#custom-acp-agents) · [Agent Client Protocol 1.1.0 on PyPI](https://pypi.org/project/agent-client-protocol/1.1.0/)

## Delegation in the managed Pi image

The managed Pi image registers `factory_delegate`. A builder or reviewer can send up to three distinct focused questions per worker session with bounded repository excerpts to fresh model contexts. Each delegate returns a text finding and reported usage. All requests share the parent worker's exact model, Neon lease, and approved spending cap. The worker continues with available evidence when a delegated request is denied or interrupted. Rebuild and pin the managed Pi image to make the tool available.

Run the delegation fixture from the Factory checkout with Node 22.

```sh
node --test deploy/omnigent/pi-neon/factory-delegate.test.mjs
```

## Repeat the Cloud worker smoke

Run the smoke from the Factory repository root with a matching Omnigent installation and its SDK. The CLI path below is an example. The fixture builds the extension wheel with the Python 3 available on PATH, which needs pip, setuptools, and wheel. It reuses the pinned Python image used by `deploy/smoke.py` for the mock gateway and socket bridge.

```sh
PYTHONPATH="integrations/omnigent/src" \
  /path/to/omnigent/.venv/bin/python -m integrations.omnigent.worker.smoke \
  --omni /path/to/omnigent/.venv/bin/omni
```

Pass `--docker-host unix:///path/to/docker.sock` when needed. With `--image`, use the worker recipe's preloaded local image tag, for example `factory-omnigent-worker:b4d8705-goose-1.61.1`. The fixture builds a smoke-only derivative and records its local ID in the sandbox provider configuration.

The fixture creates a disposable accounts server on loopback, runs Goose against the local mock gateway on an isolated Docker network, and verifies both the edit and sealed handback. It removes the temporary server, relay, workspace, network, and derivative image on exit.

A controller test can import `managed_worker_fixture` from `integrations.omnigent.worker.smoke`. Use `controller_flow=True` to share the existing planner, reviewer, and builder mock. The fixture exposes `config`, `auth_token`, `api_url`, `spool`, and `network`. With patched Omnigent, the optional `board_origin`, `board_user`, `board_password`, and `web_dist` arguments also configure a private test board backed by an explicitly supplied loopback Factory service.
