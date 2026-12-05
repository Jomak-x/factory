#!/usr/bin/env bash
set -euo pipefail
if [[ $# != 1 && ( $# != 2 || $2 != --release-host ) ]]; then
    printf '%s\n' 'Usage: build.sh /path/to/official-omnigent-checkout [--release-host]' >&2
    exit 2
fi
upstream="$1"
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
revision=b4d8705dd968b128a50344d66ca866643fd9ef5b
if [[ $# == 2 ]]; then
    revision="$(< "$here/../../../deploy/release/omnigent.ref")"
fi
goose_version=1.61.1
base=python@sha256:5f0cc9bc924d72614831d2b1575de5d7c4114609a0d42ca60dfc2f0abca10dd6
tag="factory-omnigent-worker:${revision:0:7}-goose-$goose_version"
if ! git -C "$upstream" cat-file -e "$revision^{commit}"; then
    printf 'The official checkout must contain Omnigent revision %s.\n' "$revision" >&2
    exit 2
fi

docker_command=(docker)
if [[ -n ${FACTORY_DOCKER_HOST:-} ]]; then
    docker_command+=(--host "$FACTORY_DOCKER_HOST")
fi
case "$("${docker_command[@]}" info --format '{{.Architecture}}')" in
    x86_64|amd64)
        architecture=x86_64
        goose_hash=ff0afec001b02a699ef4b9c23734f630c9b3039fc04c06e4e5c31ff5391eee73
        ;;
    aarch64|arm64)
        architecture=aarch64
        goose_hash=5922d671dc5b2c6c78226656c5aa81b80bf24f7b98e284eca8e787638c366a8c
        ;;
    *)
        printf '%s\n' 'Unsupported Docker engine architecture.' >&2
        exit 2
        ;;
esac
if [[ "$(uname -m)" != "$architecture" ]] || [[ "$(uname -s)" != Linux ]]; then
    printf '%s\n' 'Run the worker build on Linux with the same architecture as its Docker engine.' >&2
    exit 2
fi

scratch="$(mktemp -d)"
trap 'rm -rf -- "$scratch"' EXIT
source_dir="$scratch/source"
context="$scratch/image"
mkdir -p "$source_dir" "$context/source-wheels" "$context/third-party"
git -C "$upstream" archive "$revision" | tar -x -C "$source_dir"
(
    cd "$source_dir"
    uv export --python 3.12 --locked --no-default-groups --no-emit-project \
        --no-emit-package omnigent-client --no-emit-package omnigent-ui-sdk \
        --format requirements-txt --output-file "$context/dependencies.txt" >/dev/null
)
for project in "$source_dir" "$source_dir/sdks/python-client" "$source_dir/sdks/ui"; do
    OMNIGENT_SKIP_WEB_UI=true uv build --python 3.12 --wheel --no-sources \
        --out-dir "$context/source-wheels" "$project" >&2
done

# The build machine may have a newer glibc than Bookworm (2.36). Download
# compatible Linux wheels explicitly, and verify each against upstream uv.lock.
platforms=(--platform "manylinux2014_$architecture")
for (( glibc=36; glibc>=5; glibc-- )); do
    platforms+=(--platform "manylinux_2_${glibc}_$architecture")
done
if [[ "$architecture" = x86_64 ]]; then
    platforms+=(--platform manylinux2010_x86_64 --platform manylinux1_x86_64)
fi
python3.12 -m pip download --disable-pip-version-check --no-cache-dir --no-deps \
    --require-hashes --only-binary=:all: --python-version 3.12 --implementation cp --abi cp312 \
    "${platforms[@]}" --dest "$context/third-party" --requirement "$context/dependencies.txt" >&2

goose_asset="goose-$architecture-unknown-linux-musl.tar.bz2"
release="https://github.com/aaif-goose/goose/releases/download/v$goose_version"
curl --fail --silent --show-error --location --max-time 180 --proto '=https' --proto-redir '=https' \
    "$release/$goose_asset" -o "$scratch/$goose_asset"
(
    cd "$scratch"
    printf '%s  %s\n' "$goose_hash" "$goose_asset" | sha256sum --check >&2
    tar --extract --bzip2 --directory "$context" --file "$goose_asset" \
        --no-same-owner --no-same-permissions ./goose
)
curl --fail --silent --show-error --location --max-time 30 --proto '=https' --proto-redir '=https' \
    "https://raw.githubusercontent.com/aaif-goose/goose/v$goose_version/LICENSE" -o "$context/GOOSE-LICENSE"
(
    cd "$context"
    printf '%s\n' '44459b86c2e96fdbfd8a6b5c33d30d4b04b5293fcb2ec96fe4dcc4e0f90b8962  GOOSE-LICENSE' \
        | sha256sum --check >&2
)

"${docker_command[@]}" pull "$base" >&2
"${docker_command[@]}" build --network none --file "$here/Dockerfile" --tag "$tag" \
    --build-arg "OMNIGENT_REVISION=$revision" --build-arg "GOOSE_VERSION=$goose_version" \
    "$context" >&2
id="$("${docker_command[@]}" image inspect --format '{{.Id}}' "$tag")"
"${docker_command[@]}" run --rm --network none --entrypoint omni "$id" host --help >&2
"${docker_command[@]}" run --rm --network none --entrypoint goose "$id" acp --help >&2
printf '{"worker_image":"%s","tag":"%s","omnigent_revision":"%s","goose_version":"%s"}\n' \
    "$id" "$tag" "$revision" "$goose_version"
