#!/usr/bin/env bash
set -euo pipefail
image_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/images" && pwd)"
docker_command=(docker)
if [[ -n ${FACTORY_DOCKER_HOST:-} ]]; then
    docker_command+=(--host "$FACTORY_DOCKER_HOST")
fi

goose_version=1.61.1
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
        exit 1
        ;;
esac

goose_asset="goose-${architecture}-unknown-linux-musl.tar.bz2"
release="https://github.com/aaif-goose/goose/releases/download/v${goose_version}"
scratch="$(mktemp -d)"
trap 'rm -rf -- "$scratch"' EXIT
curl --fail --silent --show-error --location --max-time 180 --proto '=https' --proto-redir '=https' \
    "$release/$goose_asset" -o "$scratch/$goose_asset"
(
    cd "$scratch"
    printf '%s  %s\n' "$goose_hash" "$goose_asset" | sha256sum --check >&2
    tar --extract --bzip2 --file "$goose_asset" --no-same-owner --no-same-permissions ./goose
    rm -- "$goose_asset"
)

# Resolve the pinned parent before the offline build stages.
python_base="python@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89"
"${docker_command[@]}" pull "$python_base" >&2
"${docker_command[@]}" build --network none --file "$image_dir/goose.Dockerfile" \
    --tag "factory-goose:$goose_version" "$scratch" >&2
"${docker_command[@]}" build --network none --file "$image_dir/verifier.Dockerfile" \
    --tag factory-example-verifier:1 "$image_dir" >&2

goose_id="$("${docker_command[@]}" image inspect --format '{{.Id}}' "factory-goose:$goose_version")"
verifier_id="$("${docker_command[@]}" image inspect --format '{{.Id}}' factory-example-verifier:1)"
printf '{"goose_image":"%s","verifier_image":"%s"}\n' "$goose_id" "$verifier_id"
