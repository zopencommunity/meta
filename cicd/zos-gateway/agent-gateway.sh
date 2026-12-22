#!/bin/bash
# agent-gateway.sh — forced-command SSH gateway for the bump-fix Copilot agent.
#
# Install as ~zosbuild/bin/agent-gateway.sh and force it in authorized_keys:
#   command="/home/zosbuild/bin/agent-gateway.sh",no-port-forwarding,\
#   no-X11-forwarding,no-agent-forwarding,no-pty ssh-ed25519 AAAA... bump-fix
#
# The key can then run ONLY:
#   agent-gateway.sh snapshot <port>              -> tar.gz of the last build tree on stdout
#   agent-gateway.sh rebuild <port> <branch>      -> applies the git patch on stdin,
#                                                   rebuilds, build log on stdout
# <port> is a zopencommunity port repo name (e.g. curlport); anything else is
# refused. Logs go to stderr; stdout carries data only.

set -u

LOG_PREFIX="[gateway]"
log() { echo "$LOG_PREFIX $(date -u +%FT%TZ) $*" >&2; }

COMMAND="${1:-}"
PORT="${2:-}"
ARG3="${3:-}"

# Only zopencommunity port repos may be built here.
case "$PORT" in
  ''|*[!a-z0-9-]*) log "refused: bad port name '$PORT'"; exit 110 ;;
esac

BASE_URL="https://github.com/zopencommunity/${PORT}.git"

COMMANDS_DIR="$(cd "$(dirname "$0")" && pwd)"

case "$COMMAND" in
  snapshot)
    exec "$COMMANDS_DIR/snapshot.sh" "$PORT"
    ;;
  rebuild)
    BRANCH="$ARG3"
    [ -n "$BRANCH" ] || { log "rebuild: branch required"; exit 2; }
    exec "$COMMANDS_DIR/rebuild.sh" "$BASE_URL" "$PORT" "$BRANCH"
    ;;
  *)
    log "refused: ${COMMAND:-<empty>}"
    echo "refused" >&2
    exit 111
    ;;
esac
