# z/OS bump-fix gateway

A restricted SSH gateway that lets the BumpFix Copilot agent
(`tools/bump_fix_agent.py`, run by `.github/workflows/bump_fix.yml`) rebuild
and inspect ports on a z/OS system. The agent's SSH key can do exactly two
things — `snapshot` and `rebuild` — and only for `zopencommunity/*port`
repositories.

## Why a gateway

The Copilot agent runs on a GitHub-hosted Linux runner; the build must happen
on z/OS. Rather than giving the agent a shell, the forced-command pattern in
`authorized_keys` restricts the key to these scripts. The agent analyses the
*entire* code base from its local git checkout; z/OS contributes build logs
and the build tree, not a shell.

## Installation (on the z/OS host)

1. Create a dedicated user, e.g. `zosbuild`, with a USS home directory. Do
   **not** reuse the Jenkins user; this user needs no Jenkins credentials.

2. Install the scripts:

   ```sh
   mkdir -p ~/bin
   cp cicd/zos-gateway/*.sh ~/bin/
   chmod +x ~/bin/*.sh
   ```

3. Create `~/.env` if needed, exporting whatever `PATH` and environment the
   host needs for `git`, `curl` and outbound HTTPS (the rebuild script clones
   from github.com). E.g.:

   ```sh
   export PATH=/usr/lpp/rsusr/ported/bin:$PATH
   ```

4. Generate a keypair for the agent and lock it down in
   `~/.ssh/authorized_keys` (single line):

   ```
   command="/home/zosbuild/bin/agent-gateway.sh",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty ssh-ed25519 AAAA... bump-fix
   ```

5. Builds happen under `~/work` (`ZOS_FIX_WORK_ROOT` to override). Give the
   user enough disk quota for a full port build; a cron job may prune old
   `~/work/build/*` trees.

6. Record the host details as GitHub variables on the `zopencommunity`
   organization: `ZOS_BUILD_HOST`, optionally `ZOS_BUILD_PORT` (default 22)
   and `ZOS_BUILD_USER` (default `zosbuild`). Add the private key as an org
   secret `ZOS_SSH_KEY`, and a Copilot-licensed PAT as `COPILOT_PAT`
   (see below).

## Commands

- `agent-gateway.sh rebuild <port> <branch>` — reads a unified diff on stdin,
  applies it on top of `<branch>`, runs `zopen-build` (mirroring
  `cicd/pr_build_test.groovy`), prints the build log to stdout. Exit 0 only
  when build and tests pass.
- `agent-gateway.sh snapshot <port>` — streams a tar.gz of the last build
  tree (config.log, generated files, test output) to stdout.

Anything else is refused (exit 111). Port names are validated to
`zopencommunity/<port>.git`.

## Copilot access

`COPILOT_PAT` is a PAT of a GitHub account with a Copilot seat. The agent
exchanges it for a short-lived Copilot token at
`api.github.com/copilotInternal/v2/token` and calls
`api.enterprise.githubcopilot.com/chat/completions`. Default model `gpt-4.1`
(override with the `BUMP_FIX_MODEL` variable). Each fix run costs a handful
of model requests — watch usage when rolling out.
