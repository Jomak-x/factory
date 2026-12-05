"""Read the approved Codex account from one disposable, leased AppServer."""

import argparse
from contextlib import contextmanager
from ipaddress import IPv4Address
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit

from .codex_credentials import (
    CODEX_BINARY as CODEX, CodexCredentialsBusy, CodexCredentialsMissing, CodexCredentialsUnavailable,
    codex_process_env, codex_turn_lease,
)
from .codex_split_appserver import (
    CodexAccountExpectation, CodexProtocolError, CodexSplitAppServer, account_probe_status,
)


PROBE_TIMEOUT = 15
PROBE_CONFIG = """model_provider = "openai"
chatgpt_base_url = "https://chatgpt.com/backend-api"
cli_auth_credentials_store = "file"

[features]
respect_system_proxy = true

[shell_environment_policy]
inherit = "none"
"""


def ipv4_proxy(value):
    """Require the explicit HTTP proxy address supplied by the trusted launcher."""
    if not isinstance(value, str):
        raise ValueError("Use an explicit IPv4 address and port for the Codex proxy")
    try:
        parsed = urlsplit(value)
        address = IPv4Address(parsed.hostname)
        port = parsed.port
    except (TypeError, ValueError):
        raise ValueError("Use an explicit IPv4 address and port for the Codex proxy") from None
    if port is None or port < 1 or value != f"http://{address}:{port}":
        raise ValueError("Use an explicit IPv4 address and port for the Codex proxy")
    return value


@contextmanager
def _leased_app_server(proxy, *, expectation=None, snapshot=True):
    with codex_turn_lease(lifetime=PROBE_TIMEOUT, snapshot=snapshot) as lease, TemporaryDirectory(
        prefix="factory-codex-status-", dir="/tmp",
    ) as directory:
        home = Path(directory)
        codex_home = home / "codex"
        codex_home.mkdir(mode=0o700)
        lease.link_into(codex_home)
        (codex_home / "config.toml").write_text(PROBE_CONFIG)
        isolated = lease.snapshot is not None
        env = codex_process_env(codex_home, egress_proxy=proxy, refreshless=isolated)
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / "config"), XDG_CACHE_HOME=str(home / "cache"))
        if not isolated:
            env["NO_PROXY"] = ""
        with subprocess.Popen(
            [CODEX, "app-server", "--listen", "stdio://"], cwd=home, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, pass_fds=(lease.descriptor,),
        ) as process, CodexSplitAppServer(
            process, "factory-account-probe", timeout=PROBE_TIMEOUT, account_expectation=expectation,
        ) as app_server:
            yield app_server, isolated


def probe_status(expectation, egress_proxy):
    proxy = ipv4_proxy(egress_proxy)
    try:
        with _leased_app_server(proxy, expectation=expectation) as (app_server, isolated):
            try:
                result = app_server.probe_account()
            except (CodexProtocolError, TimeoutError):
                if not isolated:
                    raise
                result = account_probe_status("unknown")
        if isolated and (result["status"] == "unknown"
                         or (result["status"] == "connected" and result["limit_status"] == "unknown")):
            with _leased_app_server(proxy, expectation=expectation, snapshot=False) as (app_server, _):
                return app_server.probe_account()
        return result
    except CodexCredentialsBusy:
        return account_probe_status("busy")
    except CodexCredentialsMissing:
        return account_probe_status("signed_out", observed_at=int(time.time()))
    except (CodexCredentialsUnavailable, CodexProtocolError, TimeoutError, OSError, ValueError):
        return account_probe_status("unknown")


def identify_status(egress_proxy):
    proxy = ipv4_proxy(egress_proxy)
    try:
        with _leased_app_server(proxy, snapshot=False) as (app_server, _):
            return app_server.identify_account()
    except (CodexCredentialsBusy, CodexCredentialsUnavailable, CodexProtocolError, TimeoutError, OSError, ValueError):
        return {"status": "unknown"}


class RedactedArgumentParser(argparse.ArgumentParser):
    def error(self, _message):
        self.exit(2, "Invalid Codex account probe arguments.\n")


def main():
    parser = RedactedArgumentParser(description=__doc__)
    parser.add_argument("--identify", action="store_true", help="Show stable IDs for owner setup")
    parser.add_argument("--workspace-id")
    parser.add_argument("--user-id")
    parser.add_argument("--pause-at-used-percent", type=int)
    parser.add_argument("--allow-prepaid-credits", action="store_true")
    parser.add_argument("--egress-proxy", required=True)
    args = parser.parse_args()
    try:
        if args.identify:
            if args.allow_prepaid_credits or any(
                value is not None for value in (args.workspace_id, args.user_id, args.pause_at_used_percent)
            ):
                parser.error("The setup mode does not accept expected IDs or a threshold")
            result = identify_status(args.egress_proxy)
        else:
            expectation = CodexAccountExpectation(
                args.workspace_id, args.user_id, args.pause_at_used_percent,
                allow_prepaid_credits=args.allow_prepaid_credits,
            )
            result = probe_status(expectation, args.egress_proxy)
    except ValueError:
        parser.error("Invalid probe configuration")
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
