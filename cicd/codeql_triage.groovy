// CodeQL alert triage job: https://cicd.zopen.community/
// Runs tools/codeql_alert_triage.py and tools/codeql_alert_actions.py straight from the checked-out
// meta branch, so a fork/branch can be iterated on without a PR to zopencommunity/meta.
// Point the Jenkins job's SCM at your fork and branch.
//
// Inputs:
//   TARGET_REPO             : port repo to triage, e.g. meta or curlport or zopencommunity/curlport
//   ALERT_NUMBER            : optional single alert number (default: all open alerts, max 15)
//   PR_NUMBER               : optional PR number in TARGET_REPO; triages that PR's alerts and labels new vs pre-existing
//   NODE_LABEL              : Jenkins node label (default: linux)
//   GITHUB_TOKEN_CREDENTIAL : Jenkins "secret text" credential ID for a read-only token that can read
//                             code-scanning alerts (default: GITHUB_TOKEN3)
//   COPILOT_TOKEN_CREDENTIAL: Jenkins "secret text" credential ID for the Copilot CLI token (default: COPILOT_TOKEN_ZOPEN)
// Output:
//   triage_report.md (summary table + details) archived as a Jenkins artifact

def target_repo         = params.TARGET_REPO ?: ""
def alert_number        = params.ALERT_NUMBER ?: ""
def pr_number           = params.PR_NUMBER ?: ""
def node_label          = params.NODE_LABEL ?: "linux"
def github_token_cred   = params.GITHUB_TOKEN_CREDENTIAL ?: "GITHUB_TOKEN3"
def copilot_token_cred  = params.COPILOT_TOKEN_CREDENTIAL ?: "COPILOT_TOKEN_ZOPEN"

node(node_label) {
  try {
    stage('Validate') {
      if (!(target_repo ==~ /^[A-Za-z0-9_.-]+(\/[A-Za-z0-9_.-]+)?$/)) {
        error "TARGET_REPO is required and may only contain letters, digits, '.', '_', '-' and one '/'"
      }
      if (alert_number && !(alert_number ==~ /^\d+$/)) {
        error "ALERT_NUMBER must be a number"
      }
      if (pr_number && !(pr_number ==~ /^\d+$/)) {
        error "PR_NUMBER must be a number"
      }
    }

    stage('Checkout') {
      deleteDir()
      checkout scm
    }

    stage('Install Copilot CLI') {
      sh '''bash -e -s << 'BASH'
        npm install --prefix "${WORKSPACE}/.copilot" @github/copilot@1.0.102
BASH'''
    }

    stage('Triage') {
      withCredentials([
        string(credentialsId: github_token_cred, variable: 'GITHUB_TOKEN'),
        string(credentialsId: copilot_token_cred, variable: 'COPILOT_GITHUB_TOKEN')
      ]) {
        // Parameters go through the environment, never interpolated into the script text.
        withEnv([
          "TARGET_REPO=${target_repo}",
          "ALERT_NUMBER=${alert_number}",
          "PR_NUMBER=${pr_number}"
        ]) {
          sh '''bash -e -s << 'BASH'
            export COPILOT_BIN="${WORKSPACE}/.copilot/node_modules/.bin/copilot"
            mkdir -p "${WORKSPACE}/out"

            python3 tools/codeql_alert_triage.py \
              --repo "${TARGET_REPO}" \
              ${ALERT_NUMBER:+--alert-number "$ALERT_NUMBER"} \
              ${PR_NUMBER:+--pr "$PR_NUMBER"} \
              --output out/triage_facts.md \
              --json-output out/alerts.json

            python3 tools/codeql_alert_actions.py \
              --facts out/triage_facts.md \
              --alerts-json out/alerts.json \
              --report out/triage_report.md

            cat out/triage_report.md
BASH'''
        }
      }
    }

    stage('Archive') {
      archiveArtifacts artifacts: 'out/*', allowEmptyArchive: true
    }
  } finally {
    deleteDir()
  }
}
