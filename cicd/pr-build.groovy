properties([
  parameters([
    string(
      name: 'PORT_REPOSITORY',
      defaultValue: '',
      description: 'Repository under zopencommunity, e.g. opensslport'
    ),
    string(
      name: 'PR_NUMBER',
      defaultValue: '',
      description: 'Pull request number in the selected repository'
    ),
    string(
      name: 'PR_HEAD_SHA',
      defaultValue: '',
      description: 'Exact 40-character lowercase PR head commit SHA'
    )
  ])
])

def portRepository = params.PORT_REPOSITORY?.trim() ?: ''
def prNumber = params.PR_NUMBER?.trim() ?: ''
def expectedSha = params.PR_HEAD_SHA?.trim() ?: ''

if (!(portRepository ==~ /[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/)) {
  error 'PORT_REPOSITORY must be a repository name, not a URL or path'
}

if (!(prNumber ==~ /[1-9][0-9]{0,9}/)) {
  error 'PR_NUMBER must be a positive pull request number'
}

if (!(expectedSha ==~ /[0-9a-f]{40}/)) {
  error 'PR_HEAD_SHA must be a full lowercase commit SHA'
}

node('pr-zos') {
  timeout(time: 180, unit: 'MINUTES') {
    try {
      stage('Prepare workspace') {
        deleteDir()
      }

      stage('Checkout trusted tooling') {
        dir('tooling') {
          // Uses the reviewed meta revision configured in Jenkins.
          checkout scm
        }
      }

      withEnv([
        "PORT_REPOSITORY=${portRepository}",
        "PR_NUMBER=${prNumber}",
        "EXPECTED_SHA=${expectedSha}",
        'NO_COLOR=1',
        'ZOPEN_IS_BOT=1',
        'GIT_UTF8_CCSID=819'
      ]) {
        stage('Checkout PR commit') {
          sh '''#!/usr/bin/env bash
set -euo pipefail

mkdir -p source
cd source
mkdir "$PORT_REPOSITORY"
cd "$PORT_REPOSITORY"

git init
git remote add origin \
  "https://github.com/zopencommunity/${PORT_REPOSITORY}.git"
git fetch --no-tags --depth=1 origin "refs/pull/${PR_NUMBER}/head"

actual_sha="$(git rev-parse --verify 'FETCH_HEAD^{commit}')"
if [ "$actual_sha" != "$EXPECTED_SHA" ]; then
  printf 'ERROR: PR head changed. Expected %s; fetched %s\\n' \
    "$EXPECTED_SHA" "$actual_sha" >&2
  exit 1
fi

git -c advice.detachedHead=false checkout --detach "$EXPECTED_SHA"
printf 'Building zopencommunity/%s PR #%s at %s\\n' \
  "$PORT_REPOSITORY" "$PR_NUMBER" "$EXPECTED_SHA"

if [ ! -f buildenv ]; then
  printf 'ERROR: Selected PR does not contain a port buildenv file\\n' >&2
  exit 1
fi
'''
        }

        stage('Build and test') {
          sh '''#!/usr/bin/env bash
set -euo pipefail

# Configure the credential-free toolchain on the agent, not via /jenkins/.env.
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
