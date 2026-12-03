'use strict';

const fs = require('node:fs');
const { createBroker } = require('./broker');

function required(name) {
  const value = process.env[name];
  if (!value) throw new Error(`Missing ${name}`);
  return value;
}

function secret(name) {
  const value = fs.readFileSync(required(name), 'utf8').trim();
  if (!value) throw new Error(`Empty secret in ${name}`);
  return value;
}

function number(name) {
  const raw = required(name);
  const value = Number(raw);
  if (!/^[1-9][0-9]*$/.test(raw) || !Number.isSafeInteger(value)) throw new Error(`Invalid ${name}`);
  return value;
}

const owner = required('GITHUB_OWNER');
const repos = required('ALLOWED_REPOSITORIES').split(',').map((x) => x.trim().toLowerCase());
const jenkinsUrl = new URL(required('JENKINS_URL'));
if (owner.toLowerCase() !== 'zopencommunity') throw new Error('GITHUB_OWNER must be zopencommunity');
if (!repos.length || repos.some((x) => !/^[a-z0-9][a-z0-9_.-]{0,99}$/.test(x))) throw new Error('Invalid ALLOWED_REPOSITORIES');
if (jenkinsUrl.protocol !== 'https:' || jenkinsUrl.username || jenkinsUrl.password || jenkinsUrl.search || jenkinsUrl.hash) {
  throw new Error('JENKINS_URL must be an HTTPS URL without credentials, query, or fragment');
}
const port = Number(process.env.PORT || 8080);
if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('Invalid PORT');

const broker = createBroker({
  appId: required('GITHUB_APP_ID'),
  installationId: number('GITHUB_INSTALLATION_ID'),
  privateKey: secret('GITHUB_APP_PRIVATE_KEY_FILE'),
  webhookSecret: secret('GITHUB_WEBHOOK_SECRET_FILE'),
  owner,
  repos: new Set(repos),
  jenkinsUrl: jenkinsUrl.toString().replace(/\/$/, ''),
  jenkinsUser: required('JENKINS_USER'),
  jenkinsToken: secret('JENKINS_TOKEN_FILE'),
  dbPath: required('SQLITE_PATH'),
});

broker.server.listen(port, '0.0.0.0', () => console.log(`Listening on port ${port}`));
const timer = setInterval(() => {
  broker.tick().catch((error) => console.error('Broker tick failed:', error.message));
}, 5000);
timer.unref();
