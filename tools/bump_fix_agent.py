#!/usr/bin/env python3
"""Copilot agent that fixes failed bump-PR builds for zopen ports.

Runs on a GitHub Actions runner (started by .github/workflows/bump_fix.yml,
which is inherited by every port repo through build_and_test.yml).  The agent
brain is GitHub Copilot's chat-completions API; the hands are:

  run_command   arbitrary shell in the checked-out PR workspace (the entire
                code base is available locally)
  zos_rebuild   rebuild the port on z/OS through the restricted SSH gateway
                (cicd/zos-gateway/rebuild.sh) and get the full build log
  zos_snapshot  fetch the z/OS build tree (config.log, generated files) as a
                tarball to analyse locally
  finish        stop the loop; report fixed/not-fixed with a summary

On success the agent leaves a marker at .bump-fix/push and the workflow
commits and pushes the patch to the PR branch; the normal BuildAndTest
pipeline then re-validates (and auto-merges through the existing gate).
The agent itself never pushes, merges or comments: the workflow does.

Environment:
  GITHUB_REPOSITORY, GITHUB_TOKEN, PR_NUMBER, HEAD_BRANCH
  COPILOT_PAT, COPILOT_MODEL (default gpt-4.1)
  MAX_TOOL_CALLS (default 40)
  ZOS_HOST, ZOS_PORT (default 22), ZOS_USER (default zosbuild),
  ZOS_SSH_KEY_PATH (optional: without it, no z/OS verification)

The Copilot token exchange is the same one editors use:
  GET  api.github.com/copilotInternal/v2/token   -> short-lived token
  POST api.enterprise.githubcopilot.com/chat/completions
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

GITHUB_API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
COPILOT_TOKEN_URL = GITHUB_API + "/copilotInternal/v2/token"
COPILOT_CHAT_URL = "https://api.enterprise.githubcopilot.com/chat/completions"

MAX_TOOL_CALLS = int(os.environ.get("MAX_TOOL_CALLS") or "40")
MODEL = os.environ.get("COPILOT_MODEL") or "gpt-4.1"
WORKSPACE = os.getcwd()
LOG_DIR = Path(".bump-fix")
TOOL_TIMEOUT = 1800
OUTPUT_LIMIT = 24000


def http_json(url: str, token: str, data=None, extra_headers=None):
    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": "zopen-bump-fix",
        "Accept": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:2000]
        raise RuntimeError(f"HTTP {e.code} from {url}: {detail}") from e


class CopilotClient:
    """Minimal Copilot chat-completions client with token refresh."""

    def __init__(self, pat: str):
        self.pat = pat
        self.token = None
        self.expires = 0.0

    def _copilot_token(self) -> str:
        if self.token and time.time() < self.expires - 120:
            return self.token
        data = http_json(COPILOT_TOKEN_URL, self.pat)
        self.token = data["token"]
        self.expires = time.time() + int(data.get("expires_in", 1800))
        return self.token

    def chat(self, messages, tools):
        payload = {
            "model": MODEL,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "temperature": 0.1,
            "max_tokens": 4096,
        }
        headers = {
            "Editor-Version": "zopen-bump-fix/1.0",
            "Copilot-Integration-Id": "zopen-bump-fix",
            "Openai-Intent": "conversation-panel",
        }
        for attempt in range(3):
            try:
                data = http_json(
                    COPILOT_CHAT_URL, self._copilot_token(), payload, headers
                )
                choice = data["choices"][0]["message"]
                usage = data.get("usage", {})
                if usage:
                    print(
                        f"[bump-fix] model turn: prompt={usage.get('prompt_tokens')} "
                        f"completion={usage.get('completion_tokens')} tokens",
                        file=sys.stderr,
                    )
                return choice
            except RuntimeError as e:
                if attempt == 2:
                    raise
                print(f"[bump-fix] model call failed, retrying: {e}", file=sys.stderr)
                time.sleep(5 * (attempt + 1))
                self.token = None  # force token refresh


def load_prompt() -> str:
    prompt = Path(__file__).resolve().parent.parent / "cicd" / "bump_fix_prompt.md"
    text = prompt.read_text(encoding="utf-8", errors="replace")
    # Drop YAML front matter if present.
    return re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.S)


def github_post_comment(body: str):
    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    pr = os.environ.get("PR_NUMBER", "")
    if not (token and repo and pr):
        print("[bump-fix] no GitHub context; skipping PR comment", file=sys.stderr)
        return
    url = f"{GITHUB_API}/repos/{repo}/issues/{pr}/comments"
    req = urllib.request.Request(
        url,
        data=json.dumps({"body": body}).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": "zopen-bump-fix",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
        },
    )
    try:
        urllib.request.urlopen(req, timeout=60)
    except urllib.error.HTTPError as e:
        print(f"[bump-fix] comment failed: {e.code}", file=sys.stderr)


def run(cmd: list[str], timeout: int = TOOL_TIMEOUT):
    """Run a command; return truncated combined output and exit code."""
    try:
        proc = subprocess.run(
            cmd,
            cwd=WORKSPACE,
            timeout=timeout,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        out = proc.stdout.decode(errors="replace")
        code = proc.returncode
    except subprocess.TimeoutExpired:
        return f"(command timed out after {timeout}s)", -1
    if len(out) > OUTPUT_LIMIT:
        out = (
            f"(output truncated: {len(out)} bytes total)\n"
            + out[: OUTPUT_LIMIT // 2]
            + "\n...[truncated]...\n"
            + out[-OUTPUT_LIMIT // 2 :]
        )
    return out, code


class ZosGateway:
    """SSH access to the restricted z/OS build gateway.

    The gateway (cicd/zos-gateway/) only accepts the fixed commands
    'snapshot' and 'rebuild'; the SSH key cannot run anything else.
    """

    def __init__(self):
        self.host = os.environ.get("ZOS_HOST", "")
        self.port = os.environ.get("ZOS_PORT") or "22"
        self.user = os.environ.get("ZOS_USER") or "zosbuild"
        self.key = os.environ.get("ZOS_SSH_KEY_PATH", "")
        self.available = bool(self.host and self.key and Path(self.key).is_file())

    def _ssh(self, args: list[str], stdout_file: Path = None):
        cmd = [
            "ssh",
            "-i",
            self.key,
            "-p",
            self.port,
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=30",
            f"{self.user}@{self.host}",
            "agent-gateway.sh",
            *args,
        ]
        if stdout_file:
            with open(stdout_file, "wb") as fh:
                proc = subprocess.run(
                    cmd, cwd=WORKSPACE, stdout=fh, stderr=subprocess.PIPE,
                    timeout=TOOL_TIMEOUT,
                )
            err = proc.stderr.decode(errors="replace")[-4000:]
            return f"exit={proc.returncode} stderr_tail={err}", proc.returncode
        out, code = run(cmd)
        return out, code

    def _port(self) -> str:
        """Port repo name, e.g. 'curlport' from zopencommunity/curlport."""
        repo = os.environ.get("GITHUB_REPOSITORY", "")
        return repo.split("/", 1)[1] if "/" in repo else repo

    def rebuild(self, branch: str):
        # The agent's edits are uncommitted in the working tree, so stream the
        # full diff to the gateway and have it apply the patch before building:
        # what gets verified on z/OS is exactly what finish() would push.
        run(["git", "add", "-A", "-N"])
        diff_out, code = run(["git", "diff", "HEAD"])
        if code != 0:
            return f"git diff failed: {diff_out}", code
        LOG_DIR.mkdir(exist_ok=True)
        log_file = LOG_DIR / f"zos-rebuild-{int(time.time())}.log"
        cmd = [
            "ssh",
            "-i",
            self.key,
            "-p",
            self.port,
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=30",
            f"{self.user}@{self.host}",
            "agent-gateway.sh",
            "rebuild",
            self._port(),
            branch,
        ]
        try:
            with open(log_file, "wb") as fh:
                proc = subprocess.run(
                    cmd,
                    cwd=WORKSPACE,
                    input=diff_out.encode(),
                    stdout=fh,
                    stderr=subprocess.PIPE,
                    timeout=TOOL_TIMEOUT,
                )
            err = proc.stderr.decode(errors="replace")[-4000:]
            size = log_file.stat().st_size if log_file.exists() else 0
            return (
                f"exit={proc.returncode} stderr_tail={err}\n"
                f"Full build log saved locally at {log_file} ({size} bytes) — "
                "read it with run_command.",
                proc.returncode,
            )
        except subprocess.TimeoutExpired:
            return f"z/OS rebuild timed out after {TOOL_TIMEOUT}s", -1

    def snapshot(self, branch: str):
        dest = LOG_DIR / "zos-workspace"
        dest.mkdir(parents=True, exist_ok=True)
        summary, code = self._ssh(
            ["snapshot", self._port()], stdout_file=LOG_DIR / "snapshot.tar.gz"
        )
        if code == 0 and (LOG_DIR / "snapshot.tar.gz").stat().st_size > 0:
            subprocess.run(
                ["tar", "xzf", str(LOG_DIR / "snapshot.tar.gz"), "-C", str(dest)],
                cwd=WORKSPACE,
                timeout=600,
            )
            return (
                f"Build tree extracted to {dest} — inspect it with run_command "
                "(config.log, generated Makefiles, test output).",
                0,
            )
        return summary, code


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": (
                "Run a shell command in the checked-out PR workspace (the full "
                "port source tree). Use it to inspect files, search the code "
                "base, apply edits and inspect fetched z/OS logs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The shell command to run.",
                    }
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "zos_rebuild",
            "description": (
                "Rebuild the port on z/OS with your current uncommitted working-"
                "tree changes applied (the exact diff you have made is sent to "
                "the builder). The full build log is saved locally; read it to "
                "see errors. Use this to verify a fix before calling finish."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "zos_snapshot",
            "description": (
                "Fetch the z/OS build tree (config.log, generated files, test "
                "output) of the last gateway build as a local directory."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": (
                "End the fix attempt. fixed=true means the working tree "
                "contains a complete fix (and a z/OS rebuild succeeded if the "
                "gateway is available); it will be committed and pushed to the "
                "PR branch. fixed=false means giving up; the summary becomes a "
                "triage comment for maintainers."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "fixed": {"type": "boolean"},
                    "summary": {
                        "type": "string",
                        "description": "Markdown: root cause, changes made, verification.",
                    },
                },
                "required": ["fixed", "summary"],
            },
        },
    },
]


def main() -> int:
    pr_number = os.environ.get("PR_NUMBER", "?")
    head_branch = os.environ.get("HEAD_BRANCH", "")
    pat = os.environ.get("COPILOT_PAT", "")
    if not pat:
        print("[bump-fix] COPILOT_PAT not set; nothing to do", file=sys.stderr)
        return 1

    gateway = ZosGateway()
    initial_log = LOG_DIR / "initial-build.log"
    log_note = (
        f"The failed build's console output is at {initial_log}."
        if initial_log.exists()
        else "No Jenkins log was available."
    )
    zos_note = (
        "The z/OS gateway is available: use zos_rebuild/zos_snapshot to verify."
        if gateway.available
        else "The z/OS gateway is NOT available: analyse from the log, patch, and "
        "say plainly that the fix is unverified on z/OS."
    )

    system = load_prompt()
    task = (
        f"Failed bump PR #{pr_number} on branch '{head_branch}' of "
        f"{os.environ.get('GITHUB_REPOSITORY', 'this port')}. {log_note} {zos_note}\n"
        "Diagnose the root cause, fix it in the working tree, verify if possible, "
        "then call finish."
    )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": task},
    ]

    client = CopilotClient(pat)
    tool_calls_used = 0
    result = None

    while tool_calls_used < MAX_TOOL_CALLS:
        message = client.chat(messages, TOOLS)
        calls = message.get("tool_calls") or []
        if not calls:
            content = message.get("content") or "(no content)"
            messages.append({"role": "assistant", "content": content})
            messages.append(
                {
                    "role": "user",
                    "content": "Call the finish tool with fixed=true/false and a summary.",
                }
            )
            continue

        messages.append(
            {
                "role": "assistant",
                "content": message.get("content") or None,
                "tool_calls": calls,
            }
        )
        for call in calls:
            tool_calls_used += 1
            name = call["function"]["name"]
            try:
                args = json.loads(call["function"]["args"] or "{}")
            except json.JSONDecodeError:
                args = {}
            print(f"[bump-fix] tool {tool_calls_used}/{MAX_TOOL_CALLS}: {name} {args}", file=sys.stderr)

            if name == "run_command":
                output, _ = run(["bash", "-c", args.get("command", "true")])
            elif name == "zos_rebuild":
                if gateway.available:
                    output, _ = gateway.rebuild(head_branch)
                else:
                    output = "z/OS gateway not configured for this run."
            elif name == "zos_snapshot":
                if gateway.available:
                    output, _ = gateway.snapshot(head_branch)
                else:
                    output = "z/OS gateway not configured for this run."
            elif name == "finish":
                result = args
                output = "ok"
            else:
                output = f"Unknown tool {name}."

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": output[:OUTPUT_LIMIT],
                }
            )

        if result is not None:
            break
    else:
        result = {
            "fixed": False,
            "summary": "The fix agent ran out of its tool-call budget before finishing.",
        }

    fixed = bool(result.get("fixed"))
    summary = str(result.get("summary", "")).strip() or "(no summary provided)"
    print(f"[bump-fix] finished: fixed={fixed}\n{summary}", file=sys.stderr)

    if fixed:
        marker = LOG_DIR / "push"
        marker.parent.mkdir(exist_ok=True)
        marker.write_text(summary)
        badge = "✅"
    else:
        badge = "❌"

    comment = (
        f"{badge} **Copilot bump-fix attempt** (PR #{pr_number})\n\n{summary}\n\n"
        "<sub>Automated fix attempt by the BumpFix Copilot agent · "
        "maintainers decide next steps</sub>"
    )
    github_post_comment(comment)
    # Exit 0 either way: a failed diagnosis is an outcome, not a CI error.
    return 0


if __name__ == "__main__":
    sys.exit(main())
