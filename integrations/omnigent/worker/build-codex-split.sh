#!/usr/bin/env bash
set -euo pipefail
umask 022

here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
extension="$(cd -- "$here/.." && pwd)"
revision=b4d8705dd968b128a50344d66ca866643fd9ef5b
codex_version=0.172.0
acp_version=1.1.0
wheel="agent_client_protocol-$acp_version-py3-none-any.whl"
wheel_sha256=41c0860f28eee5dcc32c1e22d451008eb8280872dad5f938360a252021e52fd1
wheel_url="https://files.pythonhosted.org/packages/a9/d1/2566083a7bd351a19a68c767974167271c4cdb754443c3137fe14653deb2/$wheel"
base="factory-omnigent-worker:${revision:0:7}-codex-$codex_version"
tag="factory-omnigent-worker:${revision:0:7}-codex-split-$codex_version"
docker_command=(docker)
if [[ -n ${FACTORY_DOCKER_HOST:-} ]]; then
    docker_command+=(--host "$FACTORY_DOCKER_HOST")
fi
base_metadata="$("${docker_command[@]}" image inspect --format \
    '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}} {{index .Config.Labels "org.jomak.factory.codex-version"}}' "$base")"
read -r base_id base_revision base_codex_version <<< "$base_metadata"
if [[ ! "$base_id" =~ ^sha256:[0-9a-f]{64}$ ||
      "$base_revision" != "$revision" || "$base_codex_version" != "$codex_version" ]]; then
    printf '%s\n' 'Build the pinned Codex worker with build-codex.sh first.' >&2
    exit 2
fi
for module in codex_credentials codex_split_acp codex_split_broker codex_split_probe split_executor; do
    if [[ ! -f "$extension/src/omnigent_factory_extension/$module.py" ]]; then
        printf 'The Factory extension source is missing %s.py.\n' "$module" >&2
        exit 2
    fi
done

scratch="$(mktemp -d)"
trap 'rm -rf -- "$scratch"' EXIT
context="$scratch/image"
mkdir -p "$context/wheels" "$scratch/extension"
if [[ -n ${FACTORY_ACP_WHEEL:-} ]]; then
    cp -- "$FACTORY_ACP_WHEEL" "$context/wheels/$wheel"
else
    curl --fail --silent --show-error --location --max-time 120 --proto '=https' --proto-redir '=https' \
        "$wheel_url" -o "$context/wheels/$wheel"
fi
(
    cd "$context/wheels"
    printf '%s  %s\n' "$wheel_sha256" "$wheel" | sha256sum --check >&2
)
cp -- "$extension/pyproject.toml" "$extension/LICENSE-omnigent" "$extension/NOTICE-omnigent" \
    "$scratch/extension/"
cp -R -- "$extension/src" "$scratch/extension/"
"${FACTORY_PYTHON:-python3.12}" -m pip wheel --disable-pip-version-check --no-index \
    --no-deps --no-build-isolation --no-cache-dir --wheel-dir "$context/wheels" "$scratch/extension" >&2
cp -- "$here/codex-split-agent/config.yaml" "$context/config.yaml"

"${docker_command[@]}" build --network none --file "$here/Dockerfile.codex-split" --tag "$tag" \
    --build-arg "FACTORY_CODEX_BASE=$base" --build-arg "ACP_VERSION=$acp_version" "$context" >&2
id="$("${docker_command[@]}" image inspect --format '{{.Id}}' "$tag")"
"${docker_command[@]}" run --rm -i --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
    --user "$(id -u):$(id -g)" --tmpfs /tmp:rw,nosuid,nodev,size=64m,mode=1777 \
    --entrypoint /opt/omnigent/bin/python "$id" - >&2 <<'PY'
from importlib.metadata import version
from io import BytesIO
from pathlib import Path
from tarfile import open as tar_open
import sys

import acp
import pydantic
from omnigent.server.bundles import validate_agent_bundle
from omnigent_factory_extension import codex_credentials, codex_split_acp, codex_split_broker, codex_split_probe, split_executor

assert version("agent-client-protocol") == "1.1.0"
assert tuple(map(int, pydantic.__version__.split(".")[:2])) >= (2, 7)
for module in (acp, codex_credentials, codex_split_acp, codex_split_broker, codex_split_probe, split_executor):
    assert Path(module.__file__).resolve().is_relative_to(Path(sys.prefix))
config = Path("/opt/factory-codex/factory-split-agent.yaml")
bundle = BytesIO()
with tar_open(fileobj=bundle, mode="w:gz") as archive:
    archive.add(config, arcname="config.yaml")
spec = validate_agent_bundle(bundle.getvalue())
assert spec.name == "factory-codex-split"
assert spec.executor.config["harness"] == "acp:factory-codex-split"
print("Loaded the split executor, broker credentials and status probe, ACP adapter, and Omnigent profile.")
PY
printf '{"worker_image":"%s","tag":"%s","codex_base_image":"%s","omnigent_revision":"%s","codex_version":"%s","agent_client_protocol_version":"%s"}\n' \
    "$id" "$tag" "$base_id" "$revision" "$codex_version" "$acp_version"
