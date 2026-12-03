#!/usr/bin/env bash
set -euo pipefail
umask 022

here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
revision=b4d8705dd968b128a50344d66ca866643fd9ef5b
codex_version=0.172.0
base="factory-omnigent-worker:${revision:0:7}-goose-1.61.1"
tag="factory-omnigent-worker:${revision:0:7}-codex-$codex_version"
docker_command=(docker)
if [[ -n ${FACTORY_DOCKER_HOST:-} ]]; then
    docker_command+=(--host "$FACTORY_DOCKER_HOST")
fi
base_revision="$("${docker_command[@]}" image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$base")"
if [[ "$base_revision" != "$revision" ]]; then
    printf '%s\n' 'Build the pinned Omnigent worker with build.sh first.' >&2
    exit 2
fi

case "$("${docker_command[@]}" info --format '{{.Architecture}}')" in
    amd64|x86_64)
        apt_arch=amd64
        npm_arch=x64
        target=x86_64-unknown-linux-musl
        codex_sha512='YJq6Wz3PFXV5LZ0OQc3/o+gpM3pLmQ/8n8uM2zF/m0O/8zED+uSPT8Ln1KGRrqR8Q6eon9YdWlhueAunVTZ+eg=='
        tmux_sha256=6bd1558face5e145d66d72c9557cbc7ff5ad66701e94dcd568e6daf081269018
        libutempter_sha256=e2bf3c7fb0ebd7d7966166d98320767adcd35a6d1eabc32220d8219c9efb1c0f
        ;;
    arm64|aarch64)
        apt_arch=arm64
        npm_arch=arm64
        target=aarch64-unknown-linux-musl
        codex_sha512='qLH5VdeTkPlknWgKkU11IlGMyyxKXp9vcj65libT3Zp4P3Kt7gEbK4YDXlDBqWtA09+fGnIUpWERs6BaNo86DA=='
        tmux_sha256=bbf91233312841253fb0c79c28d28d08680d23056674b4499aac14bd4831ac28
        libutempter_sha256=7e637ec93daa487f5729640da48a059f4c960dbf6d56d53a711e3200e0b8b4b7
        ;;
    *)
        printf '%s\n' 'Unsupported Docker engine architecture.' >&2
        exit 2
        ;;
esac

scratch="$(mktemp -d)"
trap 'rm -rf -- "$scratch"' EXIT
context="$scratch/image"
mkdir -p "$context/codex" "$context/agent"

download() {
    curl --fail --silent --show-error --location --max-time 180 --proto '=https' --proto-redir '=https' \
        "$1" -o "$2"
}

download "https://registry.npmjs.org/@openai/codex/-/codex-$codex_version-linux-$npm_arch.tgz" "$scratch/codex.tar.gz"
actual_sha512="$(openssl dgst -sha512 -binary "$scratch/codex.tar.gz" | base64 -w0)"
if [[ "$actual_sha512" != "$codex_sha512" ]]; then
    printf '%s\n' 'The official Codex CLI archive failed its pinned npm integrity check.' >&2
    exit 1
fi
prefix="package/vendor/$target"
tar --extract --gzip --directory "$context/codex" --file "$scratch/codex.tar.gz" \
    --no-same-owner --no-same-permissions --strip-components=3 \
    "$prefix/bin/codex" "$prefix/bin/codex-code-mode-host" "$prefix/codex-path/rg" \
    "$prefix/codex-resources/bwrap" "$prefix/codex-package.json"

download "https://raw.githubusercontent.com/openai/codex/rust-v$codex_version/LICENSE" "$context/CODEX-LICENSE"
download "https://deb.debian.org/debian/pool/main/t/tmux/tmux_3.3a-3_${apt_arch}.deb" "$context/tmux.deb"
download "https://deb.debian.org/debian/pool/main/libu/libutempter/libutempter0_1.2.1-3_${apt_arch}.deb" "$context/libutempter.deb"
(
    cd "$context"
    printf '%s  %s\n' \
        'd17f227e4df5da1600391338865ce0f3055211760a36688f816941d58232d8dc' CODEX-LICENSE \
        "$tmux_sha256" tmux.deb "$libutempter_sha256" libutempter.deb | sha256sum --check >&2
)
cp -- "$here/codex-agent/config.yaml" "$context/agent/config.yaml"

"${docker_command[@]}" build --network none --file "$here/Dockerfile.codex" --tag "$tag" \
    --build-arg "FACTORY_WORKER_BASE=$base" --build-arg "CODEX_VERSION=$codex_version" "$context" >&2
id="$("${docker_command[@]}" image inspect --format '{{.Id}}' "$tag")"
"${docker_command[@]}" run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
    --user "$(id -u):$(id -g)" --tmpfs /tmp:rw,nosuid,nodev,size=64m,mode=1777 \
    --entrypoint /bin/sh "$id" -ec '
        codex --version
        codex app-server --help >/dev/null
        tmux -V
        /opt/omnigent/bin/python - <<'"'"'PY'"'"'
from io import BytesIO
from pathlib import Path
from tarfile import open as tar_open
from omnigent.server.bundles import validate_agent_bundle

config = Path("/opt/factory-codex/factory-agent.yaml")
bundle = BytesIO()
with tar_open(fileobj=bundle, mode="w:gz") as archive:
    archive.add(config, arcname="config.yaml")
spec = validate_agent_bundle(bundle.getvalue())
assert spec.name == "factory-codex-worker"
assert spec.executor.config["harness"] == "codex-native"
assert str(spec.executor.config["yolo"]).lower() == "false"
assert spec.executor.config["permission_mode"] == "default"
print("Omnigent loaded the Codex worker agent")
PY
' >&2
printf '{"worker_image":"%s","tag":"%s","omnigent_revision":"%s","codex_version":"%s"}\n' \
    "$id" "$tag" "$revision" "$codex_version"
