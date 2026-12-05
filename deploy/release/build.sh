#!/usr/bin/env bash
set -euo pipefail
umask 077

factory="$(git rev-parse --show-toplevel)"
revision="$(git rev-parse HEAD)"
output="$(realpath -m "${1:?Supply an output archive path}")"
[[ "$revision" == "${GITHUB_SHA:-$revision}" ]]
test "$(git status --porcelain --untracked-files=no)" = ""
test "$(python --version | cut -d' ' -f2 | cut -d. -f1-2)" = 3.12

scratch="$(mktemp -d)"
trap 'rm -rf -- "$scratch"' EXIT
payload="$scratch/payload"
mkdir -p "$payload/factory" "$payload/host-wheels" "$payload/controller-wheels" "$payload/bootstrap"
git archive "$revision" | tar -x -C "$payload/factory"
# Systemd and the controller's startup check invoke this launcher directly.
chmod 0755 "$payload/factory/deploy/omnigent/relay.sh"
overlays="$payload/factory/integrations/omnigent/native"
bash "$payload/factory/deploy/release/prepare-host.sh" "$scratch/omnigent"
host_revision="$(git -C "$scratch/omnigent" rev-parse HEAD)"
patched_tree="$(git -C "$scratch/omnigent" write-tree)"
(
    cd "$scratch/omnigent"
    uv export --frozen --no-dev --no-emit-local -o "$scratch/host.requirements"
)
export OMNIGENT_SKIP_WEB_UI=true
SOURCE_DATE_EPOCH="$(git show -s --format=%ct "$revision")"
export SOURCE_DATE_EPOCH
for package in "$scratch/omnigent" "$scratch/omnigent/sdks/python-client" \
    "$scratch/omnigent/sdks/ui" "$payload/factory/integrations/omnigent" "$overlays"; do
    uv build --wheel --python "$(command -v python)" --out-dir "$payload/host-wheels" "$package"
done
python -m pip download --only-binary=:all: --no-deps --require-hashes \
    --dest "$payload/host-wheels" -r "$scratch/host.requirements"
python -m pip download --only-binary=:all: --no-deps --require-hashes \
    --dest "$payload/controller-wheels" -r "$payload/factory/deploy/controller.requirements.lock"
python -m pip download --only-binary=:all: --no-deps --require-hashes \
    --dest "$payload/bootstrap" -r "$payload/factory/deploy/release/pip.requirements.lock"

python - "$payload" "$revision" "$host_revision" "$patched_tree" <<'PY'
import json
from pathlib import Path
import sys

root = Path(sys.argv[1])
manifest = {
    "schema": 1,
    "factory_commit": sys.argv[2],
    "omnigent_commit": sys.argv[3],
    "omnigent_tree": sys.argv[4],
    "python": "3.12",
    "platform": "linux-x86_64",
}
(root / "manifest.json").write_text(json.dumps(manifest, sort_keys=True) + "\n")
PY
mkdir -p "$(dirname "$output")"
tar -C "$payload" -czf "$output" manifest.json factory host-wheels controller-wheels bootstrap
# Reinstall the exact offline payload before publishing it.
verify=(verify-bundle "$output" "$revision")
if [[ "${FACTORY_RELEASE_BROWSER:-0}" == 1 ]]; then
    verify+=(--browser)
fi
if [[ "${FACTORY_RELEASE_FIRSTMATE:-0}" == 1 ]]; then
    verify+=(--firstmate)
fi
python "$factory/deploy/release/main_release.py" "${verify[@]}"
