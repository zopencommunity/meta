# PR build broker

This service connects GitHub pull requests to the restricted Jenkins
`PR-Port-Build` job described in [the Jenkins setup](../../cicd/README.md).
It is a replacement for the **PR build and status** portion of the existing
`Build and Test` workflow, not for its auto-merge behavior.

The broker verifies webhook signatures, stores deliveries and build state in
SQLite, and processes one instance at a time. PRs from the base repository
trigger builds automatically. A fork PR requires a GitHub **Approve** review
from a human with write, maintain, or admin access to the base repository.
The review must be for the current PR head SHA. A new head requires another
approval. Approval and head are checked again before submission; Jenkins
independently checks the head SHA when fetching the pull ref.

The broker submits the repo name, PR number, and exact SHA to Jenkins and
reports `Build and Test` status against that SHA. It never gives Jenkins
credentials to the PR build. The Jenkins worker must still be isolated: this
service cannot enforce z/OS filesystem, dataset, or network restrictions.

## Provisioning

1. Create and manually test `PR-Port-Build` and its restricted `pr-zos` worker.
   The job is fixed at `/job/PR-Port-Build` in this service.
2. Create a **separate GitHub App**, such as `zopen-build-bot`; keep
   `zopen-merge-bot` and its merge permissions separate. Configure:
   - Repository permissions: **Contents: read**, **Pull requests: read**,
     **Commit statuses: read and write**. GitHub grants **Metadata: read**.
   - Subscribe to **Pull request** and **Pull request review** events.
   - Enable webhooks and set a high-entropy webhook secret. Point the webhook
     URL at the HTTPS reverse proxy's `/webhook` endpoint.
   - Generate an App private key and install the App only on approved port
     repositories. Record the App ID and installation ID. Do not put keys or
     the secret into Git.
3. Give a dedicated Jenkins API user only the necessary permission to trigger
   `PR-Port-Build` and read its queue and builds. It must not be able to
   configure jobs, manage credentials, or administer Jenkins. Use a valid
   TLS certificate for Jenkins. For a private CA, mount its certificate and
   set `NODE_EXTRA_CA_CERTS` to its path; do not disable certificate checks.
4. Deploy **one** broker instance on a trusted Linux host, behind an HTTPS
   reverse proxy that forwards `/webhook`. Bind the container port to localhost
   and expose only the proxy. The broker needs outbound access to GitHub and
   Jenkins. The persistent SQLite directory and secret files must be readable
   by the container's non-root `node` user, and the SQLite directory writable
   by it. Restrict host access to both.

Example (replace paths and placeholders on the host; never commit secrets):

```sh
docker build -t zopen-pr-build-broker web/pr_build_broker
docker run -d --name zopen-pr-build-broker \
  --restart unless-stopped \
  -p 127.0.0.1:8080:8080 \
  -v /srv/zopen-pr-broker/data:/data \
  -v /srv/zopen-pr-broker/secrets:/run/secrets:ro \
  -e GITHUB_OWNER=zopencommunity \
  -e GITHUB_APP_ID=REPLACE_APP_ID \
  -e GITHUB_INSTALLATION_ID=REPLACE_INSTALLATION_ID \
  -e GITHUB_APP_PRIVATE_KEY_FILE=/run/secrets/app-private-key.pem \
  -e GITHUB_WEBHOOK_SECRET_FILE=/run/secrets/webhook-secret \
  -e ALLOWED_REPOSITORIES=opensslport,bashport \
  -e JENKINS_URL=https://jenkins.example \
  -e JENKINS_USER=REPLACE_JENKINS_USER \
  -e JENKINS_TOKEN_FILE=/run/secrets/jenkins-token \
  -e SQLITE_PATH=/data/broker.sqlite \
  zopen-pr-build-broker
```

`ALLOWED_REPOSITORIES` is an explicit comma-separated allowlist of base
repository names. App installation on a repository alone does not permit
builds. To extend it, install the App on the repository, update the list, and
restart the service. Back up the SQLite database consistently, including its
WAL, using SQLite's backup facilities. Do not run two instances against it.

Configure the proxy with rate limiting, a request-size limit of at least 1 MiB,
TLS, and no unauthenticated routes other than the broker's `/webhook` and `/health`. The
webhook signature authenticates deliveries; it does not make PR code trusted.
Monitor the service logs and webhook deliveries for errors. `GET /health`
reports only that the HTTP process is listening, not that GitHub or Jenkins is
available. GitHub does not automatically redeliver failed webhooks: inspect
and redeliver failed deliveries after correcting their cause.

## Rollout

Start with one approved test repository. Verify an internal PR, a fork PR
before and after an authorized approval, a new SHA after approval, build
failure, and broker restart. Confirm statuses appear on the exact tested SHA.
The broker does not scan existing PRs at startup; it acts on events delivered
after installation, or on an explicitly redelivered GitHub webhook.
Only then remove the old PR trigger/status path for that repository and
coordinate changes to the shared workflow and `data/build_and_test.yml`.
Running both systems can start duplicate builds or overwrite each other's
`Build and Test` status. Check branch protection if its required status is
pinned to a specific App: the new status comes from the build App, not the
old Actions workflow. This service does not use or require
`pull_request_target`.

The broker does **not** implement `/run tests`, manual dispatch, `meta`'s
alternate-source test, auto-merge, or build cancellation. Do not remove
those old paths until their replacements are designed and tested. Keep the
merge App's permissions separate. The build job supports standard port
projects, not the special `meta` PR build path.

## Operations and failure handling

Each `(repository, PR number, SHA)` is submitted at most once. Repeating an
event or review for the same SHA does not rerun it; this initial version has
no operator retry API. Queue and build polling retry transient errors. The
broker persists `submitting` **before** calling Jenkins: if the response is
ambiguous, the service restarts during submission, or Jenkins has forgotten
the queue item, it reports an error instead of risking a duplicate build.
An administrator must investigate Jenkins and resolve such cases manually.
Do not delete database rows merely to force a retry while a build might exist.

Webhook processing failures are logged and retried. The service does not
automatically cancel a Jenkins build when a PR closes or changes. A result is
always attached to the original SHA, never to the newer one. Monitor queue
delays, failed deliveries, the database volume, and error logs.

## Local checks

Requires Node.js 24:

```sh
node --test web/pr_build_broker/broker.test.js
python3 -m unittest tools.test_pr_build
```

These mock GitHub and Jenkins; they do not prove Jenkins permissions, real
webhook delivery, TLS configuration, or z/OS worker isolation.
