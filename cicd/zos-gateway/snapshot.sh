#!/bin/bash
# snapshot.sh <port> — stream the last gateway build tree to the bump-fix
# agent.
#
# Writes a gzipped tar of the build workspace to stdout (diagnostics to
# stderr), so the remote side can do:
#   ssh ... agent-gateway.sh snapshot curlport > snapshot.tar.gz
#
# Heavy/irrelevant trees are excluded; everything needed to debug a z/OS
# build (config.log, generated Makefiles, test output, logs) is included.

set -u

PORT="${1:?port name required}"
WORK_ROOT="${ZOS_FIX_WORK_ROOT:-$HOME/work}"
# rebuild.sh clones the port into build/<port>/<port>; snapshot the port tree.
WS="$WORK_ROOT/build/$PORT/$PORT"

if [ ! -d "$WS" ]; then
  echo "[snapshot] no build workspace at $WS (run a rebuild first)" >&2
  exit 3
fi

cd "$WS" || exit 3
tar czf - \
  --exclude='./.git' \
  --exclude='./.zopen' \
  --exclude='./tmp' \
  .
exit $?
