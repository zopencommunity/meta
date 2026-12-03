'use strict';

const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { createBroker, verifySignature } = require('./broker');

const SHA = 'a'.repeat(40);
const OTHER = 'b'.repeat(40);
const keys = crypto.generateKeyPairSync('rsa', { modulusLength: 2048 });

function harness(t, { fork = false, permission = 'write', approvedSha = SHA } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'broker-test-'));
  const calls = [];
  const state = {
    sha: SHA,
    fork,
    permission,
    approvedSha,
    reviewState: 'APPROVED',
    reviewReads: 0,
    dismissAfterFirstRead: false,
    submissionError: false,
    queueMissing: false,
    result: 'SUCCESS',
  };
  const config = {
    dbPath: path.join(dir, 'broker.sqlite'),
    owner: 'zopencommunity',
    repos: new Set(['opensslport']),
    appId: '123',
    installationId: 99,
    privateKey: keys.privateKey.export({ type: 'pkcs8', format: 'pem' }),
    webhookSecret: 'test-secret',
    jenkinsUrl: 'https://jenkins.example',
    jenkinsUser: 'test',
    jenkinsToken: 'test-token',
  };
  const json = (body, options) => new Response(JSON.stringify(body), options);
  const fetchMock = async (url, options) => {
    calls.push({ url, options });
    const pathname = new URL(url).pathname;
    if (pathname === '/app/installations/99/access_tokens') {
      return json({ token: 'installation-token', expires_at: new Date(Date.now() + 3600000).toISOString() });
    }
    if (pathname === '/repos/zopencommunity/opensslport/pulls/42') {
      return json({
        state: 'open',
        user: { id: 1 },
        base: { repo: { id: 10, full_name: 'zopencommunity/opensslport' } },
        head: { sha: state.sha, repo: { id: state.fork ? 11 : 10 } },
      });
    }
    if (pathname === '/repos/zopencommunity/opensslport/pulls/42/reviews/55') {
      state.reviewReads++;
      if (state.dismissAfterFirstRead && state.reviewReads > 1) state.reviewState = 'DISMISSED';
      return json({
        state: state.reviewState,
        commit_id: state.approvedSha,
        user: { id: 2, login: 'reviewer', type: 'User' },
      });
    }
    if (pathname === '/repos/zopencommunity/opensslport/collaborators/reviewer/permission') {
      return json({ permission: state.permission, role_name: state.permission });
    }
    if (pathname.endsWith(`/statuses/${SHA}`)) return json({ id: 1 });
    if (pathname === '/job/PR-Port-Build/buildWithParameters') {
      if (state.submissionError) throw new Error('simulated connection failure');
      return new Response('', { status: 201, headers: { location: 'https://jenkins.example/queue/item/17/' } });
    }
    if (pathname === '/queue/item/17/api/json') {
      return state.queueMissing ? json({}, { status: 404 }) : json({ executable: { number: 31 } });
    }
    if (pathname === '/job/PR-Port-Build/31/api/json') return json({ building: false, result: state.result });
    throw new Error(`Unexpected request: ${url}`);
  };
  const broker = createBroker(config, fetchMock);
  t.after(() => {
    broker.server.close();
    broker.db.close();
    fs.rmSync(dir, { recursive: true, force: true });
  });
  async function send(event, action, id, options = {}) {
    const payload = {
      action,
      installation: { id: 99 },
      repository: { name: options.repo || 'opensslport', owner: { login: 'zopencommunity' } },
      pull_request: { number: 42, head: { sha: options.sha || SHA } },
      review: { id: 55 },
    };
    const body = Buffer.from(JSON.stringify(payload));
    const signature = `sha256=${crypto.createHmac('sha256', config.webhookSecret).update(body).digest('hex')}`;
    if (!broker.server.listening) await new Promise((resolve) => broker.server.listen(0, '127.0.0.1', resolve));
    const response = await fetch(`http://127.0.0.1:${broker.server.address().port}/webhook`, {
      method: 'POST',
      headers: {
        'x-hub-signature-256': options.signature || signature,
        'x-github-delivery': id,
        'x-github-event': event,
      },
      body,
    });
    return response.status;
  }
  async function tick() {
    broker.db.exec('UPDATE builds SET retry_at=0; UPDATE deliveries SET retry_at=0');
    await broker.tick();
  }
  return { broker, calls, state, send, tick, config, fetchMock };
}

test('validates webhook signature and persists a delivery only once', async (t) => {
  assert.equal(verifySignature(Buffer.from('Hello, World!'), 'sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17', "It's a Secret to Everybody"), true);
  const h = harness(t);
  const id = '00000000-0000-0000-0000-000000000001';
  assert.equal(await h.send('pull_request', 'opened', id, { signature: 'sha256=' + '0'.repeat(64) }), 401);
  assert.equal(await h.send('pull_request', 'opened', id), 202);
  assert.equal(await h.send('pull_request', 'opened', id), 202);
  await h.tick();
  assert.equal(h.broker.db.prepare('SELECT COUNT(*) AS n FROM deliveries').get().n, 1);
  assert.equal(h.calls.filter((c) => c.url.endsWith('/buildWithParameters')).length, 1);
});

test('internal PR submits exact SHA and reports Jenkins result', async (t) => {
  const h = harness(t);
  await h.send('pull_request', 'opened', '00000000-0000-0000-0000-000000000002');
  for (let i = 0; i < 4; i++) await h.tick();
  const request = h.calls.find((c) => c.url.endsWith('/buildWithParameters'));
  assert.equal(request.options.body.get('PORT_REPOSITORY'), 'opensslport');
  assert.equal(request.options.body.get('PR_NUMBER'), '42');
  assert.equal(request.options.body.get('PR_HEAD_SHA'), SHA);
  const statuses = h.calls.filter((c) => c.url.includes('/statuses/')).map((c) => JSON.parse(c.options.body));
  assert.deepEqual(statuses.map((s) => s.state), ['pending', 'success']);
  assert.equal(h.broker.db.prepare('SELECT state FROM builds').get().state, 'done');
});

test('fork requires an authorized review for the current SHA', async (t) => {
  const h = harness(t, { fork: true, permission: 'read' });
  await h.send('pull_request', 'opened', '00000000-0000-0000-0000-000000000003');
  await h.send('pull_request_review', 'submitted', '00000000-0000-0000-0000-000000000004');
  await h.tick();
  assert.equal(h.broker.db.prepare('SELECT COUNT(*) AS n FROM builds').get().n, 0);
  h.state.permission = 'write';
  h.state.approvedSha = OTHER;
  await h.send('pull_request_review', 'submitted', '00000000-0000-0000-0000-000000000005');
  await h.tick();
  assert.equal(h.broker.db.prepare('SELECT COUNT(*) AS n FROM builds').get().n, 0);
  h.state.approvedSha = SHA;
  await h.send('pull_request_review', 'submitted', '00000000-0000-0000-0000-000000000006');
  await h.tick();
  assert.equal(h.calls.filter((c) => c.url.endsWith('/buildWithParameters')).length, 1);
});

test('does not build stale heads or repositories outside the allowlist', async (t) => {
  const h = harness(t);
  h.state.sha = OTHER;
  await h.send('pull_request', 'synchronize', '00000000-0000-0000-0000-000000000007');
  await h.send('pull_request', 'opened', '00000000-0000-0000-0000-000000000008', { repo: 'otherport' });
  await h.tick();
  assert.equal(h.broker.db.prepare('SELECT COUNT(*) AS n FROM builds').get().n, 0);
});

test('an ambiguous Jenkins submission is never retried', async (t) => {
  const h = harness(t);
  h.state.submissionError = true;
  await h.send('pull_request', 'opened', '00000000-0000-0000-0000-000000000009');
  await h.tick();
  await h.tick();
  await h.send('pull_request', 'opened', '00000000-0000-0000-0000-000000000010');
  await h.tick();
  assert.equal(h.calls.filter((c) => c.url.endsWith('/buildWithParameters')).length, 1);
  const statuses = h.calls.filter((c) => c.url.includes('/statuses/')).map((c) => JSON.parse(c.options.body));
  assert.deepEqual(statuses.map((s) => s.state), ['pending', 'error']);
});

test('dismissed approval is rechecked before a queued fork build', async (t) => {
  const h = harness(t, { fork: true });
  h.state.dismissAfterFirstRead = true;
  await h.send('pull_request_review', 'submitted', '00000000-0000-0000-0000-000000000011');
  await h.tick();
  assert.equal(h.state.reviewReads, 2);
  assert.equal(h.broker.db.prepare('SELECT result FROM builds').get().result, 'stale or approval revoked');
  assert.equal(h.calls.filter((c) => c.url.endsWith('/buildWithParameters')).length, 0);
});

test('a restart during submission reports uncertainty without resubmitting', async (t) => {
  const h = harness(t);
  await h.send('pull_request', 'opened', '00000000-0000-0000-0000-000000000012');
  await h.tick();
  h.broker.db.exec("UPDATE builds SET state='submitting', retry_at=0");
  const restarted = createBroker(h.config, h.fetchMock);
  t.after(() => restarted.db.close());
  await restarted.tick();
  assert.equal(h.calls.filter((c) => c.url.endsWith('/buildWithParameters')).length, 1);
  const statuses = h.calls.filter((c) => c.url.includes('/statuses/')).map((c) => JSON.parse(c.options.body));
  assert.deepEqual(statuses.map((s) => s.state), ['pending', 'error']);
});

test('an expired Jenkins queue item is reported as uncertain', async (t) => {
  const h = harness(t);
  await h.send('pull_request', 'opened', '00000000-0000-0000-0000-000000000013');
  await h.tick();
  h.state.queueMissing = true;
  await h.tick();
  await h.tick();
  const statuses = h.calls.filter((c) => c.url.includes('/statuses/')).map((c) => JSON.parse(c.options.body));
  assert.deepEqual(statuses.map((s) => s.state), ['pending', 'error']);
  assert.equal(h.calls.filter((c) => c.url.endsWith('/buildWithParameters')).length, 1);
});

test('Jenkins failures report failure for the requested SHA', async (t) => {
  const h = harness(t);
  h.state.result = 'FAILURE';
  await h.send('pull_request', 'opened', '00000000-0000-0000-0000-000000000014');
  for (let i = 0; i < 4; i++) await h.tick();
  const statuses = h.calls.filter((c) => c.url.includes('/statuses/')).map((c) => JSON.parse(c.options.body));
  assert.deepEqual(statuses.map((s) => s.state), ['pending', 'failure']);
});
