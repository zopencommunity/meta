'use strict';

const crypto = require('node:crypto');
const http = require('node:http');
const { DatabaseSync } = require('node:sqlite');

const shaPattern = /^[0-9a-f]{40}$/;
const repoPattern = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$/;
const loginPattern = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$/;
const positiveInt = (value) => Number.isSafeInteger(value) && value > 0;
const enc = (value) => encodeURIComponent(value);
const now = () => Math.floor(Date.now() / 1000);

function verifySignature(body, signature, secret) {
  if (typeof signature !== 'string' || !/^sha256=[0-9a-f]{64}$/.test(signature)) return false;
  const expected = crypto.createHmac('sha256', secret).update(body).digest();
  return crypto.timingSafeEqual(expected, Buffer.from(signature.slice(7), 'hex'));
}

function appJwt(appId, privateKey) {
  const header = Buffer.from(JSON.stringify({ alg: 'RS256', typ: 'JWT' })).toString('base64url');
  const payload = Buffer.from(JSON.stringify({ iat: now() - 60, exp: now() + 540, iss: appId })).toString('base64url');
  const input = `${header}.${payload}`;
  return `${input}.${crypto.sign('RSA-SHA256', Buffer.from(input), privateKey).toString('base64url')}`;
}

function createBroker(config, fetchImpl = fetch) {
  const db = new DatabaseSync(config.dbPath);
  db.exec(`
    PRAGMA journal_mode = WAL;
    CREATE TABLE IF NOT EXISTS deliveries (
      id TEXT PRIMARY KEY, event TEXT NOT NULL, payload TEXT NOT NULL,
      done INTEGER NOT NULL DEFAULT 0, retry_at INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS builds (
      repo TEXT NOT NULL, pr INTEGER NOT NULL, sha TEXT NOT NULL, review_id INTEGER,
      state TEXT NOT NULL, queue_id INTEGER, build_id INTEGER, result TEXT,
      retry_at INTEGER NOT NULL DEFAULT 0,
      PRIMARY KEY (repo, pr, sha)
    );
  `);
  // A crash during submission leaves its outcome unknown. Never submit twice.
  db.prepare("UPDATE builds SET state='unknown', result='Jenkins submission outcome unknown' WHERE state='submitting'").run();

  let tokenCache;
  let working = false;
  const request = async (url, options = {}) => {
    const response = await fetchImpl(url, {
      ...options,
      redirect: 'error',
      signal: AbortSignal.timeout(15000),
    });
    if (!response.ok) {
      const error = new Error(`HTTP ${response.status} for ${new URL(url).pathname}`);
      error.status = response.status;
      throw error;
    }
    return response;
  };
  const github = async (path, options = {}) => {
    if (!tokenCache || tokenCache.expires <= now() + 120) {
      const response = await request(`https://api.github.com/app/installations/${config.installationId}/access_tokens`, {
        method: 'POST',
        headers: {
          authorization: `Bearer ${appJwt(config.appId, config.privateKey)}`,
          accept: 'application/vnd.github+json',
          'x-github-api-version': '2022-11-28',
          'user-agent': 'zopen-pr-build-broker',
        },
      });
      const data = await response.json();
      const expires = Date.parse(data.expires_at) / 1000;
      if (typeof data.token !== 'string' || !Number.isFinite(expires)) throw new Error('Invalid GitHub installation token response');
      tokenCache = { value: data.token, expires };
    }
    const response = await request(`https://api.github.com${path}`, {
      ...options,
      headers: {
        authorization: `Bearer ${tokenCache.value}`,
        accept: 'application/vnd.github+json',
        'x-github-api-version': '2022-11-28',
        'user-agent': 'zopen-pr-build-broker',
        ...options.headers,
      },
    });
    return response.json();
  };
  const ghBase = (repo, pr) => `/repos/${enc(config.owner)}/${enc(repo)}/pulls/${pr}`;
  const currentPr = (repo, pr) => github(ghBase(repo, pr));
  const isCurrent = (pr, repo, sha) =>
    pr.state === 'open' && pr.base?.repo?.full_name?.toLowerCase() === `${config.owner}/${repo}`.toLowerCase()
      && pr.head?.sha === sha;
  const isFork = (pr) => pr.head?.repo?.id !== pr.base?.repo?.id;

  async function approved(repo, number, pr, reviewId) {
    if (!positiveInt(reviewId)) return false;
    const review = await github(`${ghBase(repo, number)}/reviews/${reviewId}`);
    const login = review.user?.login;
    if (review.state !== 'APPROVED' || review.commit_id !== pr.head.sha
        || review.user?.type !== 'User' || !loginPattern.test(login || '')
        || review.user.id === pr.user?.id) return false;
    const permission = await github(`/repos/${enc(config.owner)}/${enc(repo)}/collaborators/${enc(login)}/permission`);
    return ['write', 'admin', 'maintain'].includes(permission.role_name)
      || ['write', 'admin'].includes(permission.permission);
  }

  async function processDelivery(delivery) {
    const payload = JSON.parse(delivery.payload);
    if (payload.installation?.id !== config.installationId) return;
    const repo = payload.repository?.name;
    if (!repoPattern.test(repo || '') || !config.repos.has(repo.toLowerCase())
        || payload.repository?.owner?.login?.toLowerCase() !== config.owner.toLowerCase()) return;
    const number = payload.pull_request?.number;
    if (!positiveInt(number)) return;
    const reviewId = delivery.event === 'pull_request_review' ? payload.review?.id : null;
    const pr = await currentPr(repo, number);
    const sha = pr.head?.sha;
    if (!shaPattern.test(sha || '') || !isCurrent(pr, repo, sha)) return;

    if (delivery.event === 'pull_request') {
      if (!['opened', 'reopened', 'synchronize'].includes(payload.action)
          || payload.pull_request?.head?.sha !== sha || isFork(pr)) return;
    } else if (delivery.event === 'pull_request_review') {
      if (payload.action !== 'submitted' || !isFork(pr) || !await approved(repo, number, pr, reviewId)) return;
    } else {
      return;
    }
    db.prepare("INSERT OR IGNORE INTO builds(repo, pr, sha, review_id, state) VALUES (?, ?, ?, ?, 'queued')")
      .run(repo, number, sha, reviewId);
  }

  async function status(build, state, description) {
    await github(`/repos/${enc(config.owner)}/${enc(build.repo)}/statuses/${build.sha}`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        state,
        context: 'Build and Test',
        description,
        ...(build.build_id ? { target_url: `${config.jenkinsUrl}/job/PR-Port-Build/${build.build_id}/` } : {}),
      }),
    });
  }
  const jenkins = (path, options = {}) => request(`${config.jenkinsUrl}${path}`, {
    ...options,
    headers: {
      authorization: `Basic ${Buffer.from(`${config.jenkinsUser}:${config.jenkinsToken}`).toString('base64')}`,
      ...options.headers,
    },
  });

  async function processBuild(build) {
    if (build.state === 'queued') {
      const pr = await currentPr(build.repo, build.pr);
      if (!isCurrent(pr, build.repo, build.sha)
          || (isFork(pr) && !await approved(build.repo, build.pr, pr, build.review_id))) {
        db.prepare("UPDATE builds SET state='done', result='stale or approval revoked' WHERE repo=? AND pr=? AND sha=?")
          .run(build.repo, build.pr, build.sha);
        return;
      }
      await status(build, 'pending', 'Waiting for PR Jenkins build');
      // Commit this state before sending: on an ambiguous response, do not retry.
      const claimed = db.prepare("UPDATE builds SET state='submitting' WHERE repo=? AND pr=? AND sha=? AND state='queued'")
        .run(build.repo, build.pr, build.sha);
      if (claimed.changes !== 1) return;
      try {
        const body = new URLSearchParams({
          PORT_REPOSITORY: build.repo,
          PR_NUMBER: String(build.pr),
          PR_HEAD_SHA: build.sha,
        });
        const response = await jenkins('/job/PR-Port-Build/buildWithParameters', {
          method: 'POST',
          headers: { 'content-type': 'application/x-www-form-urlencoded' },
          body,
        });
        const location = new URL(response.headers.get('location'), config.jenkinsUrl);
        const base = new URL(config.jenkinsUrl);
        const prefix = base.pathname.replace(/\/$/, '');
        const match = location.pathname.match(new RegExp(`^${prefix.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}/queue/item/([1-9][0-9]*)/?$`));
        if (location.origin !== base.origin || !match || !positiveInt(Number(match[1]))) throw new Error('Invalid Jenkins queue location');
        db.prepare("UPDATE builds SET state='submitted', queue_id=? WHERE repo=? AND pr=? AND sha=?")
          .run(Number(match[1]), build.repo, build.pr, build.sha);
      } catch (error) {
        console.error('Jenkins submission outcome unknown:', error.message);
        db.prepare("UPDATE builds SET state='unknown', result='Jenkins submission outcome unknown' WHERE repo=? AND pr=? AND sha=?")
          .run(build.repo, build.pr, build.sha);
      }
    } else if (build.state === 'submitted') {
      let response;
      try {
        response = await jenkins(`/queue/item/${build.queue_id}/api/json`);
      } catch (error) {
        if (error.status !== 404) throw error;
        db.prepare("UPDATE builds SET state='unknown', result='Jenkins queue item unavailable' WHERE repo=? AND pr=? AND sha=?")
          .run(build.repo, build.pr, build.sha);
        return;
      }
      const queue = await response.json();
      if (queue.cancelled) {
        db.prepare("UPDATE builds SET state='finishing', result='Jenkins queue cancelled' WHERE repo=? AND pr=? AND sha=?")
          .run(build.repo, build.pr, build.sha);
      } else if (queue.executable && positiveInt(queue.executable.number)) {
        db.prepare("UPDATE builds SET state='running', build_id=? WHERE repo=? AND pr=? AND sha=?")
          .run(queue.executable.number, build.repo, build.pr, build.sha);
      }
    } else if (build.state === 'running') {
      const response = await jenkins(`/job/PR-Port-Build/${build.build_id}/api/json`);
      const result = await response.json();
      if (result.building === false && typeof result.result === 'string') {
        db.prepare("UPDATE builds SET state='finishing', result=? WHERE repo=? AND pr=? AND sha=?")
          .run(result.result, build.repo, build.pr, build.sha);
      }
    } else if (build.state === 'finishing' || build.state === 'unknown') {
      const state = build.result === 'SUCCESS' ? 'success' : build.state === 'unknown' ? 'error' : 'failure';
      await status(build, state, build.state === 'unknown' ? 'Jenkins submission uncertain; contact admin' : `Jenkins: ${build.result}`);
      db.prepare("UPDATE builds SET state='done' WHERE repo=? AND pr=? AND sha=?")
        .run(build.repo, build.pr, build.sha);
    }
  }

  async function tick() {
    if (working) return;
    working = true;
    try {
      const deliveries = db.prepare('SELECT * FROM deliveries WHERE done=0 AND retry_at<=? ORDER BY rowid LIMIT 20').all(now());
      for (const delivery of deliveries) {
        try {
          await processDelivery(delivery);
          db.prepare('UPDATE deliveries SET done=1 WHERE id=?').run(delivery.id);
        } catch (error) {
          console.error(`Delivery ${delivery.id} failed:`, error.message);
          db.prepare('UPDATE deliveries SET retry_at=? WHERE id=?').run(now() + 60, delivery.id);
        }
      }
      const builds = db.prepare("SELECT * FROM builds WHERE state!='done' AND retry_at<=? ORDER BY retry_at, rowid LIMIT 20").all(now());
      for (const build of builds) {
        try {
          await processBuild(build);
          db.prepare("UPDATE builds SET retry_at=? WHERE repo=? AND pr=? AND sha=? AND state!='done'")
            .run(now() + 10, build.repo, build.pr, build.sha);
        } catch (error) {
          console.error(`Build ${build.repo}#${build.pr} ${build.sha} failed:`, error.message);
          db.prepare('UPDATE builds SET retry_at=? WHERE repo=? AND pr=? AND sha=?')
            .run(now() + 60, build.repo, build.pr, build.sha);
        }
      }
    } finally {
      working = false;
    }
  }

  const server = http.createServer((req, res) => {
    if (req.method === 'GET' && req.url === '/health') {
      res.writeHead(200).end('ok');
      return;
    }
    if (req.method !== 'POST' || req.url !== '/webhook') {
      res.writeHead(404).end();
      return;
    }
    let size = 0;
    const chunks = [];
    req.on('data', (chunk) => {
      size += chunk.length;
      if (size > 1024 * 1024) {
        res.writeHead(413).end();
        req.destroy();
      } else chunks.push(chunk);
    });
    req.on('end', () => {
      if (res.writableEnded) return;
      const body = Buffer.concat(chunks);
      if (!verifySignature(body, req.headers['x-hub-signature-256'], config.webhookSecret)) {
        res.writeHead(401).end('invalid signature');
        return;
      }
      const id = req.headers['x-github-delivery'];
      const event = req.headers['x-github-event'];
      if (typeof id !== 'string' || !/^[a-f0-9-]{36}$/i.test(id) || typeof event !== 'string') {
        res.writeHead(400).end('invalid delivery');
        return;
      }
      try {
        const payload = JSON.parse(body.toString('utf8'));
        if (!payload || typeof payload !== 'object' || Array.isArray(payload)) throw new Error('Expected object');
      } catch {
        res.writeHead(400).end('invalid JSON');
        return;
      }
      try {
        db.prepare('INSERT OR IGNORE INTO deliveries(id, event, payload) VALUES (?, ?, ?)')
          .run(id, event, body.toString('utf8'));
        res.writeHead(202).end('accepted');
      } catch (error) {
        console.error('Unable to persist webhook:', error.message);
        res.writeHead(503).end('unable to persist delivery');
      }
    });
  });
  return { server, tick, db };
}

module.exports = { createBroker, verifySignature };
