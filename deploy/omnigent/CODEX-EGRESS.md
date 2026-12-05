# Private Codex account egress

Use an explicit HTTPS CONNECT proxy for the account broker. Keep the executor, Omnigent host, verifier, and publisher on their existing networks. The broker joins only the isolated account network. Squid joins that network and a dedicated uplink, and listens only at its account-network address. Give broker containers the proxy address explicitly. Keep the Codex login store on the account broker alone.

## Preload and start with rootless Docker

The pinned Canonical image contains Squid 6.13 from Ubuntu 24.04 LTS. Preload it by digest, then use `--pull never` when starting the service. Run these commands from the Factory checkout with the rootless Docker context selected. Reserve an unused subnet. If you change it, update the proxy address, source ACL, and broker proxy setting together. [Canonical Squid image](https://hub.docker.com/r/ubuntu/squid) · [Docker isolated bridge mode](https://docs.docker.com/engine/network/port-publishing/#gateway-modes)

```sh
image=ubuntu/squid@sha256:6a097f68bae708cedbabd6188d68c7e2e7a38cedd05a176e1cc0ba29e3bbe029
docker pull "$image"

policy_dir="$PWD/.local/codex-egress"
mkdir -p "$policy_dir"
install -m 0444 deploy/omnigent/codex-egress-squid.conf "$policy_dir/squid.conf"

docker run --rm --pull never --network none --user 13:13 --read-only \
  --cap-drop ALL --security-opt no-new-privileges \
  --tmpfs /tmp:rw,nosuid,nodev,size=16m,mode=1777 \
  --tmpfs /var/log/squid:ro,noexec,nosuid,nodev,size=1m \
  --tmpfs /var/spool/squid:ro,noexec,nosuid,nodev,size=1m \
  --mount "type=bind,src=$policy_dir/squid.conf,dst=/etc/squid/squid.conf,readonly" \
  --entrypoint /usr/sbin/squid "$image" -k parse -f /etc/squid/squid.conf

docker network create --driver bridge --internal --subnet 10.213.77.0/24 \
  --opt com.docker.network.bridge.gateway_mode_ipv4=isolated factory-codex-account
docker network create --driver bridge factory-codex-egress-uplink
docker create --name factory-codex-egress --pull never --restart unless-stopped \
  --network factory-codex-account --ip 10.213.77.2 --user 13:13 --read-only \
  --log-driver none --cap-drop ALL --security-opt no-new-privileges --ulimit core=0 \
  --env HTTP_PROXY= --env HTTPS_PROXY= --env ALL_PROXY= --env NO_PROXY= --env FTP_PROXY= \
  --env http_proxy= --env https_proxy= --env all_proxy= --env no_proxy= --env ftp_proxy= \
  --tmpfs /tmp:rw,nosuid,nodev,size=16m,mode=1777 \
  --tmpfs /var/log/squid:ro,noexec,nosuid,nodev,size=1m \
  --tmpfs /var/spool/squid:ro,noexec,nosuid,nodev,size=1m \
  --mount "type=bind,src=$policy_dir/squid.conf,dst=/etc/squid/squid.conf,readonly" \
  --entrypoint /usr/sbin/squid "$image" -NYC -f /etc/squid/squid.conf
docker network connect factory-codex-egress-uplink factory-codex-egress
docker start factory-codex-egress
```

Use a broker network setting of `--network factory-codex-account --dns 127.0.0.1`. Configure its Codex child process with a clean environment. Set `HTTPS_PROXY=http://10.213.77.2:3128` and `HTTP_PROXY=http://10.213.77.2:3128`, with matching lowercase values if the process needs them. Limit `NO_PROXY` to the required loopback callback addresses. Clear both cases of `ALL_PROXY` and never copy Docker client proxy settings or provider API keys from the host. Give the sidecar only its policy file, with no published ports, credentials, or Docker socket. The read-only tmpfs mounts replace the Canonical image’s declared log and cache volumes. Verify network membership and environment variable names without printing values. Docker’s embedded resolver disables forwarding for a container whose networks are all internal. [Docker resolver implementation](https://github.com/moby/moby/blob/master/daemon/libnetwork/sandbox_dns_unix.go)

## Destination policy

The approved authorities are exactly `auth.openai.com:443` and `chatgpt.com:443`. Pinned Codex 0.172.0 uses the first for OAuth issuance, device login, and token refresh, and uses `https://chatgpt.com/backend-api/codex` for ChatGPT-authenticated inference. Keep the API-key endpoint, arbitrary external browsing, and cross-origin redirects outside this account broker. The experimental `features.respect_system_proxy = true` setting explicitly resolves proxy environment variables. Verify that the broker’s pinned client routes auth, SSE, and WebSocket traffic through the intended proxy before enabling real credentials. The network isolation also blocks any direct fallback. [Codex OAuth issuer](https://github.com/openai/codex/blob/3d86e43b075adeba2193ec5c22ac92f55afd82e6/codex-rs/login/src/server.rs) · [Token refresh](https://github.com/openai/codex/blob/3d86e43b075adeba2193ec5c22ac92f55afd82e6/codex-rs/login/src/auth/manager.rs) · [ChatGPT provider](https://github.com/openai/codex/blob/3d86e43b075adeba2193ec5c22ac92f55afd82e6/codex-rs/model-provider-info/src/lib.rs) · [Proxy resolution](https://github.com/openai/codex/blob/3d86e43b075adeba2193ec5c22ac92f55afd82e6/codex-rs/http-client/src/outbound_proxy.rs)

The proxy limits the CONNECT authority and destination port. TLS remains end-to-end. Keep certificate validation enabled in the client. Path restrictions and HTTP header inspection would require a different policy layer. The `dstdomain -n` ACL keeps IP literals from matching via reverse lookup. Reject nonpublic DNS results as well. [Squid ACL reference](https://github.com/squid-cache/squid/blob/SQUID_6_13/src/cf.data.pre)

## Boundary test before login

Run the parser check above first. For a local fixture, substitute an exact fixture hostname in a disposable policy copy. Place a TLS endpoint with a short-lived fixture CA on a separate test network. Keep the broker on the isolated account network, run Squid without a published port, and pass the CA only to the fixture client. Codex accepts the fixture CA through `CODEX_CA_CERTIFICATE`, which takes precedence over `SSL_CERT_FILE`. Leave the fixture CA in the disposable test. [Codex certificate configuration](https://github.com/openai/codex/blob/3d86e43b075adeba2193ec5c22ac92f55afd82e6/codex-rs/http-client/src/custom_ca.rs)

| Request from the test broker | Expected result |
| --- | --- |
| CONNECT to the exact fixture name on 443, then validate its certificate and response | TLS response arrives through the tunnel |
| CONNECT to a child domain, lookalike suffix, unapproved host, IP literal, or port other than 443 | Squid returns 403 |
| CONNECT to an approved fixture hostname mapped to a private or link-local address | Squid returns 403 |
| Send a plain forward-proxy GET to the approved fixture | Squid returns 403 |
| Reach the fixture’s numeric upstream address without the proxy, or resolve an external domain directly | Connection or external DNS resolution fails |
| Connect to the proxy from the executor’s network or from the proxy uplink | Connection fails |

Repeat the authorized account smoke only on the intended host. Expect provider login, refresh and one bounded turn to succeed through the exact allowlist. Review failures before adding a destination and keep the two network memberships isolated.

The pinned Codex 0.172.0 AppServer reached a disposable HTTPS fixture through this proxy. The fixture saw its account lookup, quota read, and Responses inference request arrive from the proxy uplink over TLS 1.3. The same AppServer admitted the pinned account and completed a streamed reply. The test used synthetic credentials and the fixture's own CA. Provider sign-in, refresh and WebSocket compatibility still need acceptance on the live account path.

## Provision one subscription

Use the dedicated rootless daemon and the built split worker image ID. Confirm the account network passes the boundary test. Disable provider overage for the subscription. Create each private directory once and keep it on the same local filesystem. These commands open the official device flow in the operator's terminal.

```sh
account_dir=/home/factory/private/codex-primary
broker_image=sha256:REPLACE_WITH_SPLIT_IMAGE_ID
broker_user=0:0
account_network=factory-codex-account
egress_proxy=http://10.213.77.2:3128
install -d -m 0700 "$account_dir"
resolver_dir="$(mktemp -d)"
trap 'rm -rf -- "$resolver_dir"' EXIT
printf 'nameserver 127.0.0.1\n' > "$resolver_dir/resolv.conf"
chmod 0444 "$resolver_dir/resolv.conf"

codex_broker() {
  docker run --rm --pull never --init --network "$account_network" \
    --dns 127.0.0.1 --user "$broker_user" --read-only --cap-drop ALL \
    --security-opt no-new-privileges --log-driver none --ulimit core=0 \
    --tmpfs /tmp:rw,nosuid,nodev,size=64m,mode=1777 \
    --tmpfs /workspace:rw,nosuid,nodev,size=8m,mode=1777 \
    --mount "type=bind,src=$resolver_dir/resolv.conf,dst=/etc/resolv.conf,readonly" \
    --mount "type=bind,src=$account_dir,dst=/run/factory-credentials" \
    --entrypoint /opt/omnigent/bin/python "$broker_image" "$@"
}

codex_broker -m omnigent_factory_extension.codex_credentials --egress-proxy "$egress_proxy"
codex_broker -m omnigent_factory_extension.codex_split_probe --identify --egress-proxy "$egress_proxy"
```

`broker_user=0:0` applies to the dedicated rootless VPS daemon where this UID maps to the account directory's owner. Use the verified bind owner for another daemon. Enable device authorization in the account's settings and enter the displayed code on the official page. The pinned CLI can revoke a prior login when it starts a new device flow. Provision an empty directory for each distinct account. [Official Codex sign-in](https://developers.openai.com/codex/auth)

Put the two returned identifiers into the private controller and Omnigent configs. The managed worker, status probe, and device command coordinate through the account directory lock. Fresh access credentials stay in the broker’s private temporary storage during concurrent turns. Refresh credentials remain in the account-only mount. Confirm the route shows included usage before you send a small approved run. [Account settings](../../docs/accounts.md#connect-a-split-codex-subscription)
