#!/bin/sh
# Opt-in gate for one agent. /usr/local/bin/claude remains upstream's unmodified
# binary with every authentication method available for other uses:
# https://code.claude.com/docs/en/legal-and-compliance
# --server-check is reserved for the kit entrypoint, never a Paperclip CLI arg.
set -eu

# Issue 55 operator decision, 2026-12-05: refuse only these names (even empty).
# Child env inherits server env plus adapter env:
# https://github.com/paperclipai/paperclip/blob/v2026.1214.0/packages/adapters/claude-local/src/server/execute.ts
# Server ACP credentials affect every agent:
# https://docs.paperclip.ing/reference/adapters/claude-code/
REFUSED_AUTH_NAMES='ANTHROPIC_API_KEY|ACPX_AUTH_[A-Za-z0-9_]*'
CLAUDE_BIN=/usr/local/bin/claude
CLAUDE_CODE_VERSION=2.1.346
CLAUDE_AUTH_DIR=/claude-auth/.claude
STRAY_CLAUDE_DIR=/paperclip/.claude
# Dispatch addendum, 2026-12-06, rechecked 2026-12-23 in the v2026.1214.0 source: these reasons
# permit board-user actions, but ALSO permit agents. No caller identity is in
# the run env, and an unset reason does not prove an interactive session.
ALLOWED_WAKE_REASONS='issue_commented task_retry retry_failed_run'
# Operator-started use only (issue 55); automated work uses cloud sessions/API:
# https://www.anthropic.com/legal/consumer-terms
# https://code.claude.com/docs/en/legal-and-compliance

refuse_auth() {
    printf '%s\n' "claude-subscription: refused: $1 is set; the subscription agent runs only without API or ACP credentials (see the kit README, \"Billing path per agent\")" >&2
}
refuse_config() {
    printf '%s\n' 'claude-subscription: refused: CLAUDE_CONFIG_DIR must be the owned, non-symlink credential directory on the unbacked volume' >&2
}

refused=0
# env emits one NAME=value per line. Match names only; a newline in a value
# forging a refused name also refuses (fail closed). Never print env values.
names=$({
    # Explicit presence check includes empty ANTHROPIC_API_KEY.
    if [ "${ANTHROPIC_API_KEY+set}" = set ]; then printf '%s\n' ANTHROPIC_API_KEY; fi
    env | sed -nE "s/^($REFUSED_AUTH_NAMES)=.*/\\1/p"
} | sort -u)
for name in $names; do
    refuse_auth "$name"
    refused=1
done
if [ "${1:-}" = --server-check ]; then
    [ "$refused" = 0 ] || exit 2
    exit 0
fi
if [ "$refused" != 0 ]; then
    # Managed AI connections also relocate config. Diagnose both names without
    # probing Claude, even when the earlier auth refusal already stops the run.
    if [ "${CLAUDE_CONFIG_DIR+set}" = set ] && [ "$CLAUDE_CONFIG_DIR" != "$CLAUDE_AUTH_DIR" ]; then
        refuse_config
    fi
    exit 2
fi

# Root-owned /usr/local binary, execed by absolute path: an update elsewhere
# cannot replace it. Disable checks AND explicit updates before --version too.
# https://code.claude.com/docs/en/setup
# https://code.claude.com/docs/en/env-vars
export DISABLE_AUTOUPDATER=1 DISABLE_UPDATES=1
# Upstream installs @latest during image build; agent-merged digest bumps can
# change the bundled binary. Fix a mismatch with a reviewed constant/README pin
# update, never by removing this guard:
# https://github.com/paperclipai/paperclip/blob/v2026.1214.0/Dockerfile
found=unparseable
if output=$("$CLAUDE_BIN" --version 2>/dev/null); then
    parsed=$(printf '%s\n' "$output" | sed -n 's/^\([0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\) (Claude Code)$/\1/p')
    # Reject extra lines as well as an unexpected format; never echo raw output.
    if [ -n "$parsed" ] && [ "$output" = "$parsed (Claude Code)" ]; then found=$parsed; fi
fi
if [ "$found" != "$CLAUDE_CODE_VERSION" ]; then
    printf '%s\n' "claude-subscription: refused: expected Claude Code $CLAUDE_CODE_VERSION; found $found; review the bundled version pin" >&2
    exit 2
fi

# Filesystem scopes and managed AI connections would put credentials in a
# backed-up or managed home. Only this wrapper selects the unbacked directory.
if { [ "${CLAUDE_CONFIG_DIR+set}" = set ] && [ "$CLAUDE_CONFIG_DIR" != "$CLAUDE_AUTH_DIR" ]; } \
    || [ ! -d "$CLAUDE_AUTH_DIR" ] || [ -L "$CLAUDE_AUTH_DIR" ] \
    || [ "$(stat -c %u -- "$CLAUDE_AUTH_DIR")" != "$(id -u)" ]; then
    refuse_config
    exit 2
fi
export CLAUDE_CONFIG_DIR="$CLAUDE_AUTH_DIR"
# Fixed image HOME, not a possibly sandbox-relocated HOME. Test existence only.
# https://github.com/paperclipai/paperclip/blob/v2026.1214.0/Dockerfile
# https://github.com/paperclipai/paperclip/blob/v2026.1214.0/packages/adapters/claude-local/src/server/claude-config.ts
if [ ! -d "$STRAY_CLAUDE_DIR" ] \
    || [ "$(stat -Lc '%d:%i' -- "$STRAY_CLAUDE_DIR")" != "$(stat -Lc '%d:%i' -- "$CLAUDE_AUTH_DIR")" ]; then
    for file in .credentials.json credentials.json; do
        if [ -e "$STRAY_CLAUDE_DIR/$file" ]; then
            printf '%s\n' "claude-subscription: refused: $STRAY_CLAUDE_DIR/$file exists in a backed-up home; delete it and sign in again through claude-subscription (see the kit README)" >&2
            exit 2
        fi
    done
fi
if [ "${PAPERCLIP_WAKE_REASON+set}" = set ]; then
    allowed=0
    for reason in $ALLOWED_WAKE_REASONS; do
        if [ "$PAPERCLIP_WAKE_REASON" = "$reason" ]; then allowed=1; fi
    done
    if [ "$allowed" = 0 ]; then
        printf '%s\n' 'claude-subscription: refused: PAPERCLIP_WAKE_REASON is not allowed; use the API-key agent or cloud sessions for automatic wakes' >&2
        exit 2
    fi
fi
# This proves only these checks, never the auth source Claude ultimately uses.
printf '%s\n' "claude-subscription: preflight passed (Claude Code $CLAUDE_CODE_VERSION; refused variables absent; config dir $CLAUDE_AUTH_DIR)" >&2
exec "$CLAUDE_BIN" "$@"
