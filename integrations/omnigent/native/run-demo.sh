#!/usr/bin/env bash
set -euo pipefail
umask 077

if [ "$#" -ne 1 ]; then
  printf 'Usage: %s /absolute/path/to/patched/omnigent\n' "$0" >&2
  exit 2
fi

native_root="$(cd -- "$(dirname -- "$0")" && pwd)"
factory_root="$(cd -- "$native_root/../../.." && pwd)"
omni_root="$(cd -- "$1" && pwd)"
omni_python="$omni_root/.venv/bin/python"
omni_assets="$omni_root/omnigent/server/static/web-ui"
factory_python="${FACTORY_PYTHON:-python3}"
data_dir="${FACTORY_NATIVE_DATA:-$factory_root/.factory-data/native-demo}"
omni_port="${FACTORY_NATIVE_OMNIGENT_PORT:-3010}"
factory_port="${FACTORY_NATIVE_API_PORT:-3011}"
omni_bind="${FACTORY_NATIVE_OMNIGENT_BIND:-127.0.0.1}"
public_origin="${OMNIGENT_FACTORY_PUBLIC_ORIGIN:-http://127.0.0.1:$omni_port}"
owner="${FACTORY_NATIVE_USER:-factory-operator}"
: "${FACTORY_NATIVE_API_PASSWORD:?Set a strong password for the local Factory API}"

if [ ! -x "$omni_python" ] || [ ! -s "$omni_assets/index.html" ]; then
  printf 'Prepare the patched Omnigent venv and web build first. See the native integration guide.\n' >&2
  exit 2
fi
if [ "${#FACTORY_NATIVE_API_PASSWORD}" -lt 20 ]; then
  printf 'Use at least 20 characters for FACTORY_NATIVE_API_PASSWORD.\n' >&2
  exit 2
fi
if [ ! -f "$data_dir/omnigent/chat.db" ] && [ -z "${FACTORY_NATIVE_ADMIN_PASSWORD:-}" ]; then
  printf 'Set FACTORY_NATIVE_ADMIN_PASSWORD to choose the first sign-in password.\n' >&2
  exit 2
fi
if [ "${FACTORY_NATIVE_ADMIN_PASSWORD:-}" = "$FACTORY_NATIVE_API_PASSWORD" ]; then
  printf 'Use separate Omnigent account and Factory API passwords.\n' >&2
  exit 2
fi

mkdir -p -- "$data_dir/omnigent" "$data_dir/factory"
data_dir="$(cd -- "$data_dir" && pwd)"
cookie_file="$data_dir/omnigent/session-cookie-key"
if [ ! -f "$cookie_file" ]; then
  "$factory_python" - "$cookie_file" <<'PY'
from pathlib import Path
from secrets import token_hex
import sys

with Path(sys.argv[1]).open("x") as file:
    file.write(token_hex(32))
PY
fi

factory_proc=''
omni_proc=''
stop_services() {
  if [ -n "$omni_proc" ]; then kill "$omni_proc" 2>/dev/null || true; fi
  if [ -n "$factory_proc" ]; then kill "$factory_proc" 2>/dev/null || true; fi
  if [ -n "$omni_proc" ]; then wait "$omni_proc" 2>/dev/null || true; fi
  if [ -n "$factory_proc" ]; then wait "$factory_proc" 2>/dev/null || true; fi
}
trap stop_services EXIT
trap 'exit 130' INT TERM

(
  cd -- "$factory_root"
  export FACTORY_CONFIG="$factory_root/profiles.example.json"
  export FACTORY_DATA="$data_dir/factory" FACTORY_USER="factory" FACTORY_PASSWORD="$FACTORY_NATIVE_API_PASSWORD"
  exec "$factory_python" -m uvicorn factory.app:app --host 127.0.0.1 --port "$factory_port"
) &
factory_proc=$!

(
  cd -- "$omni_root"
  unset OMNIGENT_OIDC_ISSUER
  export OMNIGENT_DATA_DIR="$data_dir/omnigent" OMNIGENT_CONFIG_HOME="$data_dir/omnigent/config"
  export OMNIGENT_AUTH_PROVIDER="accounts" OMNIGENT_WEB_UI_DIST="$omni_assets"
  export OMNIGENT_ACCOUNTS_BASE_URL="$public_origin" OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME="$owner"
  export OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD="${FACTORY_NATIVE_ADMIN_PASSWORD:-}"
  export OMNIGENT_ACCOUNTS_COOKIE_SECRET="$(< "$cookie_file")"
  export OMNIGENT_ADMIN_CREDENTIALS_PATH="$data_dir/omnigent/admin-creds"
  export OMNIGENT_FACTORY_OWNER="$owner" OMNIGENT_FACTORY_PUBLIC_ORIGIN="$public_origin"
  export OMNIGENT_FACTORY_API_ORIGIN="http://127.0.0.1:$factory_port"
  export OMNIGENT_FACTORY_API_USER="factory" OMNIGENT_FACTORY_API_PASSWORD="$FACTORY_NATIVE_API_PASSWORD"
  exec "$omni_python" -m omnigent.cli server --host "$omni_bind" --port "$omni_port" \
    --database-uri "sqlite:///$data_dir/omnigent/chat.db" --artifact-location "$data_dir/omnigent/artifacts" --no-open
) &
omni_proc=$!

printf 'Open %s and sign in as %s. Select Plan work in an owned chat.\n' "$public_origin" "$owner"
wait -n "$factory_proc" "$omni_proc"
