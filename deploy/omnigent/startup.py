"""Check the model contract selected by the controller's private configuration."""

import json
import os
from pathlib import Path
import subprocess
import sys


def uses_split_subscription(config_path):
    if config_path is None:
        return False
    try:
        config = json.loads(config_path.read_text())
    except (OSError, ValueError):
        raise ValueError("FACTORY_CONFIG must name a readable JSON configuration") from None
    if not isinstance(config, dict):
        raise ValueError("The Factory configuration must be a JSON object")
    live = config.get("live")
    omnigent = live.get("omnigent") if isinstance(live, dict) else None
    return isinstance(omnigent, dict) and omnigent.get("split_codex") == "subscription"


def main():
    configured = os.getenv("FACTORY_CONFIG")
    config_path = Path(configured) if configured else None
    try:
        if uses_split_subscription(config_path):
            from deploy.manage import preflight

            data = Path(os.environ["FACTORY_DATA"])
            preflight(config_path, data, check_github=False)
            return 0
        relay = Path(__file__).with_name("relay.sh")
        return subprocess.run([relay, "check-model"], check=False).returncode
    except (ValueError, RuntimeError, KeyError, OSError) as error:
        print(f"Factory startup check failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
