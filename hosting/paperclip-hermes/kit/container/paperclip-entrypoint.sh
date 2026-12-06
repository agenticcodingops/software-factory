#!/bin/sh
set -eu
# Server credentials reach every child; API-key agents carry keys in agent env.
# https://github.com/paperclipai/paperclip/blob/v2026.1117.0/packages/adapters/claude-local/src/server/execute.ts
# https://docs.paperclip.ing/reference/adapters/claude-code/
/bin/sh /kit/claude-subscription.sh --server-check
# Directory metadata only, never recursive: the kit never handles login files.
install -d -m 0700 -o 1000 -g 1000 /claude-auth /claude-auth/.claude
/bin/sh /kit/fixture-credentials.sh 1000
for key in BETTER_AUTH_SECRET PAPERCLIP_AGENT_JWT_SECRET PAPERCLIP_TOOL_ACTION_SIGNING_SECRET PAPERCLIP_SECRETS_MASTER_KEY; do
    file=$(printf '%s' "$key" | tr '[:upper:]' '[:lower:]')
    value=$(cat "/run/secrets/$file")
    export "$key=$value"
done
password=$(cat /run/secrets/postgres_password)
export DATABASE_URL="postgres://paperclip:$password@postgres:5432/paperclip"
test -s /caddy-ca/root.crt
# Keep the upstream ownership repair and privilege drop, and the image CMD.
exec docker-entrypoint.sh "$@"
