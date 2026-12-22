#!/bin/bash
# rebuild.sh <port-repo-url> <port-name> <branch> — rebuild a port on z/OS
# for the bump-fix agent.
#
# Reads a git patch (unified diff) on stdin, applies it on top of the PR
# branch, and rebuilds. Build log goes to stdout; diagnostics to stderr.
# Exit code: 0 = build+test succeeded, non-zero = failed.
#
# Requires on the z/OS host: git, curl, and a working zopen environment
# (see README.md in this directory for setup).
#
# Modeled on cicd/pr_build_test.groovy so gateway builds match CI builds.

set -u

PORT_REPO="${1:?port repo url required}"
PORT_NAME="${2:?port name required}"
BRANCH="${3:?branch required}"
WORK_ROOT="${ZOS_FIX_WORK_ROOT:-$HOME/work}"
BUILD_LOG="$WORK_ROOT/rebuild.log"

# Environment with git/curl and zopen prerequisites (PATH etc.).
[ -f "$HOME/.env" ] && . "$HOME/.env"

export _BPXK_AUTOCVT=ON
export NO_COLOR=1
export ZOPEN_IS_BOT=1
export TMPDIR="$WORK_ROOT/tmp"

META_REPO="${ZOS_FIX_META_REPO:-https://github.com/zopencommunity/meta.git}"
META_BRANCH="${ZOS_FIX_META_BRANCH:-main}"

WS="$WORK_ROOT/build/$PORT_NAME"
mkdir -p "$TMPDIR" "$WORK_ROOT"

log() { echo "[rebuild] $*" >&2; }

# Fresh clone of meta with zopen-build, then the port branch.
log "preparing workspace for $PORT_NAME @ $BRANCH"
rm -rf "$WS"
mkdir -p "$WS"
cd "$WS" || exit 10

git init -q
git remote add origin "$META_REPO"
git fetch -q --tags --force --depth=1 origin "${META_BRANCH}:refs/remotes/origin/${META_BRANCH}" || exit 11
git checkout -q -f "origin/${META_BRANCH}" || exit 12
export PATH="$WS/bin:$PATH"

# Minimal workspace rootfs, same as the Jenkins job.
BUILD_ROOTFS="$WS/.zopen"
export ZOPEN_ROOT_PATH="$BUILD_ROOTFS"
"$WS/bin/zopen-init" --yes --minimal "$BUILD_ROOTFS" || exit 13
unset ZOPEN_ROOT_PATH
. "$BUILD_ROOTFS/etc/zopen-config" || exit 14
export PATH="$WS/bin:$PATH"

git clone -q -b "$BRANCH" "$PORT_REPO" "$PORT_NAME" || exit 15
cd "$PORT_NAME" || exit 16

# Apply the agent's working-tree patch from stdin.
PATCH="$WORK_ROOT/agent.patch"
cat > "$PATCH"
if [ -s "$PATCH" ]; then
  log "applying agent patch ($(wc -c < "$PATCH") bytes)"
  git apply --whitespace=nowarn "$PATCH" || { echo "PATCH_APPLY_FAILED" >&2; exit 20; }
fi

log "building (this can take a while)"
zopen-build -v -b release -u --no-set-active > "$BUILD_LOG" 2>&1
BUILD_RC=$?

if [ $BUILD_RC -ne 0 ]; then
  log "build failed (rc=$BUILD_RC)"
  cat "$BUILD_LOG"
  exit 1
fi

# Test status file, same artifact the Jenkins job archives.
if [ -f test.status ] && ! grep -q "PASS" test.status 2>/dev/null; then
  log "build succeeded but tests failed"
  cat "$BUILD_LOG"
  cat test.status 2>/dev/null
  exit 2
fi

log "build and tests passed"
echo "REBUILD_OK"
exit 0
