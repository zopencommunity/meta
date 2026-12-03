// Copy this reviewed pipeline into Jenkins Config File Management.
// Update this trusted meta revision only after review.
def toolingSha = 'b005471b32de96894be9c62e956f746097acb886'
def changeUrl = env.CHANGE_URL ?: ''
def changeId = env.CHANGE_ID ?: ''
def match = changeUrl =~ /^https:\/\/github\.com\/zopencommunity\/([A-Za-z0-9][A-Za-z0-9_.-]{0,99})\/pull\/([1-9][0-9]*)\/?$/
if (!(changeId ==~ /[1-9][0-9]*/) || !match.matches() || match.group(2) != changeId) {
  error 'This pipeline only builds pull requests in zopencommunity'
}
def portRepository = match.group(1)

node('pr-zos') {
  timeout(time: 180, unit: 'MINUTES') {
    try {
      stage('Prepare workspace') {
        deleteDir()
      }

      stage('Checkout PR revision') {
        dir("source/${portRepository}") {
          def revision = checkout scm
          def commit = revision.GIT_COMMIT ?: ''
          if (!(commit ==~ /[0-9a-f]{40}/)) {
            error 'SCM checkout did not return a valid commit SHA'
          }
          withEnv(["EXPECTED_SHA=${commit}"]) {
            sh '''#!/usr/bin/env bash
set -euo pipefail
actual_sha="$(git rev-parse --verify 'HEAD^{commit}')"
if [ "$actual_sha" != "$EXPECTED_SHA" ]; then
  echo "ERROR: checkout does not match the selected PR revision" >&2
  exit 1
fi
if [ ! -f buildenv ]; then
  echo "ERROR: selected PR does not contain a port buildenv file" >&2
  exit 1
fi
printf 'Building PR revision %s\\n' "$actual_sha"
'''
          }
        }
      }

      stage('Checkout trusted tooling') {
        dir('tooling') {
          withEnv(["TOOLING_SHA=${toolingSha}"]) {
            sh '''#!/usr/bin/env bash
set -euo pipefail
git init
git remote add origin https://github.com/zopencommunity/meta.git
git fetch --no-tags origin "$TOOLING_SHA"
git -c advice.detachedHead=false checkout --detach "$TOOLING_SHA"
actual_sha="$(git rev-parse --verify 'HEAD^{commit}')"
if [ "$actual_sha" != "$TOOLING_SHA" ]; then
  echo "ERROR: tooling checkout does not match the reviewed revision" >&2
  exit 1
fi
'''
          }
        }
      }

      stage('Build and test') {
        withEnv([
          "PORT_REPOSITORY=${portRepository}",
          'NO_COLOR=1',
          'ZOPEN_IS_BOT=1',
          'GIT_UTF8_CCSID=819'
        ]) {
          sh '''#!/usr/bin/env bash
set -euo pipefail
export PATH="${WORKSPACE}/tooling/bin:${PATH}"
export TMPDIR="${WORKSPACE}/tmp"
mkdir -p "$TMPDIR"
cd "${WORKSPACE}/source/${PORT_REPOSITORY}"
zopen-build -v -b release -u --no-set-active
'''
        }
      }
    } finally {
      stage('Clean workspace') {
        deleteDir()
      }
    }
  }
}
