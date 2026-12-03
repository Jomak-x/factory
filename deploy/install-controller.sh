#!/usr/bin/env bash
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
venv="${1:-$HOME/.local/share/factory/venv}"
python="${FACTORY_PYTHON:-python3}"
"$python" -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 12) else "Factory deployment lock requires Python 3.12")'
"$python" -m venv "$venv"
"$venv/bin/python" -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: \
    -r "$here/controller.requirements.lock"
"$venv/bin/python" -m pip check
