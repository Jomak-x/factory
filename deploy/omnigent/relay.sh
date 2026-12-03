#!/usr/bin/env bash
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
image="docker.io/library/caddy@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0"
docker_command=(docker)
if [[ -n ${FACTORY_DOCKER_HOST:-} ]]; then
    [[ $FACTORY_DOCKER_HOST = unix:///* ]] || { printf '%s\n' "Use a local Unix Docker socket." >&2; exit 1; }
    docker_command+=(--host "$FACTORY_DOCKER_HOST")
fi
label="io.jomak.factory.omnigent-relay"
name="${FACTORY_OMNI_RELAY_NAME:-factory-omnigent-relay}"
network="${FACTORY_OMNI_RELAY_NETWORK:-factory-omnigent-private}"
socket_path="${FACTORY_OMNI_RELAY_SOCKET:-${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/factory-omnigent-relay/omnigent.sock}"
container_user="${FACTORY_OMNI_RELAY_USER:-$(id -u):$(id -g)}"
[[ $name =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}$ && $network =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}$ &&
   $container_user =~ ^[0-9]{1,10}:[0-9]{1,10}$ ]] || {
    printf '%s\n' "Invalid relay name, network, or UID:GID." >&2
    exit 1
}

check_socket() {
    local parent
    parent="$(dirname -- "$socket_path")"
    [[ $socket_path = /* && $socket_path != *,* && $socket_path != *$'\n'* && -S $socket_path && ! -L $socket_path &&
       -d $parent && ! -L $parent ]] &&
        [[ $(stat -c '%u:%a' "$socket_path") = "$(id -u):600" ]] &&
        [[ $(stat -c '%u:%a' "$parent") = "$(id -u):700" ]]
}

check_network() {
    local state
    state="$("${docker_command[@]}" network inspect --format \
      '{{.Internal}} {{.EnableIPv6}} {{index .Options "com.docker.network.bridge.gateway_mode_ipv4"}} {{index .Options "com.docker.network.bridge.gateway_mode_ipv6"}}' "$network")"
    [[ $state = "true false isolated "* || $state = "true true isolated isolated" ]]
}

owns_container() {
    [[ $("${docker_command[@]}" inspect --type container --format \
       '{{index .Config.Labels "io.jomak.factory.omnigent-relay"}}' "$name" 2>/dev/null) = "$socket_path" ]]
}

wait_http() {
    local attempt
    for attempt in {1..30}; do
        if "$@"; then return 0; fi
        sleep 1
    done
    return 1
}

case "${1:-}" in
    image)
        printf '%s\n' "$image"
        ;;
    wait-server)
        loopback="${FACTORY_OMNI_LOOPBACK:-http://127.0.0.1:3010}"
        [[ $loopback =~ ^http://127\.0\.0\.1:[0-9]{1,5}$ ]] || { printf '%s\n' "Use an IPv4 loopback Omnigent origin." >&2; exit 1; }
        wait_http curl --noproxy '*' --fail --silent --max-time 2 --output /dev/null "$loopback/v1/info"
        ;;
    run|preflight)
        check_socket || { printf '%s\n' "Expected a controller-owned 0600 Unix socket inside a private 0700 directory." >&2; exit 1; }
        check_network || { printf '%s\n' "The worker network must be an isolated Docker internal bridge." >&2; exit 1; }
        "${docker_command[@]}" image inspect "$image" >/dev/null
        if [[ $container_user = 0:* ]]; then
            "${docker_command[@]}" info --format '{{json .SecurityOptions}}' | grep -Fq '"name=rootless"' || {
                printf '%s\n' "Container UID 0 requires rootless Docker." >&2; exit 1;
            }
        fi
        if [[ $1 = preflight ]]; then
            curl --unix-socket "$socket_path" --noproxy '*' --fail --silent --show-error --max-time 3 \
                --output /dev/null http://localhost/v1/info
            printf '%s\n' "Pinned relay image, Unix socket, Omnigent and worker network checks passed."
            exit 0
        fi
        exec "${docker_command[@]}" run --rm --name "$name" --label "$label=$socket_path" \
            --pull never --network "$network" --network-alias omnigent --user "$container_user" \
            --cap-drop ALL --read-only --security-opt no-new-privileges --pids-limit 64 \
            --memory 128m --cpus 0.5 --tmpfs /tmp:rw,nosuid,nodev,size=16m,mode=1777 \
            --log-driver local --log-opt max-size=1m --log-opt max-file=1 --log-opt compress=false \
            --env XDG_DATA_HOME=/tmp/caddy-data --env XDG_CONFIG_HOME=/tmp/caddy-config \
            --env HTTP_PROXY= --env HTTPS_PROXY= --env ALL_PROXY= --env NO_PROXY='*' \
            --env http_proxy= --env https_proxy= --env all_proxy= --env no_proxy='*' \
            --mount "type=bind,src=$socket_path,dst=/relay/omnigent.sock,readonly" \
            --mount "type=bind,src=$here/Caddyfile,dst=/etc/caddy/Caddyfile,readonly" \
            "$image" caddy run --config /etc/caddy/Caddyfile --adapter caddyfile
        ;;
    wait)
        until_http() {
            owns_container && [[ $("${docker_command[@]}" inspect --type container --format '{{len .HostConfig.PortBindings}}' "$name") = 0 ]] &&
                "${docker_command[@]}" exec "$name" wget -q -O /dev/null -T 2 http://127.0.0.1:6767/v1/info
        }
        wait_http until_http || { printf '%s\n' "The Omnigent relay did not pass its private upstream probe." >&2; exit 1; }
        printf '%s\n' "Private Omnigent HTTP relay is ready with zero published ports."
        ;;
    check-model)
        model_origin="${FACTORY_OMNI_MODEL_ORIGIN:-http://model-gateway:9080}"
        model_id="${FACTORY_OMNI_MODEL_ID:?Set the approved model ID in the relay environment}"
        [[ $model_origin =~ ^https?://[a-zA-Z0-9][a-zA-Z0-9_.-]*(:[0-9]{1,5})?$ ]] || {
            printf '%s\n' "Use the private model gateway origin without a path or credentials." >&2
            exit 1
        }
        owns_container || { printf '%s\n' "The relay container is not ready." >&2; exit 1; }
        "${docker_command[@]}" exec "$name" wget -q -O - -T 5 --header='Authorization: Bearer factory-gateway-placeholder' \
            "$model_origin/v1/models" | python3 -c '
import json, sys
ids = {model["id"] for model in json.load(sys.stdin)["data"]}
if sys.argv[1] not in ids:
    sys.exit("The private gateway does not advertise the approved model")
print("The private gateway advertised the approved model from the worker network.")
' "$model_id"
        ;;
    stop)
        if owns_container; then
            "${docker_command[@]}" stop --time 10 "$name" >/dev/null
        fi
        ;;
    *)
        printf '%s\n' "Usage: $0 image|wait-server|preflight|run|wait|check-model|stop" >&2
        exit 2
        ;;
esac
