#!/usr/bin/env bash
set -euo pipefail

factory="$(cd -- "$(dirname -- "$0")/../.." && pwd)"
host="${1:?Supply a new Omnigent checkout path}"
host_revision="$(cat "$factory/deploy/release/omnigent.ref")"
[[ "$host_revision" =~ ^[a-f0-9]{40}$ ]]
mkdir -- "$host"
host="$(cd -- "$host" && pwd)"
git -C "$host" -c core.hooksPath=/dev/null init -q
git -C "$host" -c core.hooksPath=/dev/null fetch --depth=1 --no-tags \
    https://github.com/omnigent-ai/omnigent.git "$host_revision"
git -C "$host" -c core.hooksPath=/dev/null checkout -q --detach FETCH_HEAD
test "$(git -C "$host" rev-parse HEAD)" = "$host_revision"

overlays="$factory/integrations/omnigent/native"
for name in upstream.patch chat-ui.patch; do
    git -C "$host" apply --index "$overlays/$name"
done
node "$overlays/build.mjs" "$host"

cd "$host"
manager="$(node -p 'require("./package.json").packageManager')"
[[ "$manager" =~ ^pnpm@[0-9]+\.[0-9]+\.[0-9]+$ ]]
npm exec --yes --package="$manager" -- pnpm install --frozen-lockfile --filter web
npm exec --yes --package="$manager" -- pnpm --dir web run build
test -s omnigent/server/static/web-ui/index.html
