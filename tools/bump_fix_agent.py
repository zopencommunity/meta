#!/usr/bin/env python3
"""Copilot agent that fixes failed bump-PR builds for zopen ports.

Runs on a GitHub Actions runner (started by .github/workflows/bump_fix.yml,
which is inherited by every port repo through build_and_test.yml).  The agent
brain is GitHub Copilot's chat-completions API (same COPILOT_TOKEN secret the
CodeQL triage workflows use); the hands are:

  run_command    arbitrary shell in the checked-out PR workspace (the entire
                 code base is available locally)
  zos_rebuild    commit the working tree to a temporary branch, rebuild it on
                 z/OS through the existing Jenkins PR-Build-Test job (same
                 JENKINS_USER/JENKINS_API_TOKEN/JENKINS_HOST_URL the normal
                 pipeline uses), and return the full build log plus the
                 archived artifacts (config.log etc.) as a local zip
  finish         stop the loop; report fixed/not-fixed with a summary

On success the verified temporary-branch commit is pushed to the PR branch;
the normal BuildAndTest pipeline then re-validates (and auto-merges through
the existing gate).  The LLM never pushes itself: this script does, as part
of tool execution.

Environment:
  GITHUB_REPOSITORY, GITHUB_TOKEN, PR_NUMBER, HEAD_BRANCH
  COPILOT_TOKEN (existing Copilot secret, as used by the CodeQL workflows)
  COPILOT_MODEL (default gpt-4.1)
  MAX_TOOL_CALLS (default 40)
  JENKINS_HOST_URL, JENKINS_USER, JENKINS_API_TOKEN

The Copilot token exchange is the same one editors use:
  GET  api.github.com/copilotInternal/v2/token   -> short-lived token
  POST api.enterprise.githubcopilot.com/chat/completions
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

GITHUB_API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
COPILOT_TOKEN_URL = GITHUB_API + "/copilotInternal/v2/token"
COPILOT_CHAT_URL = "https://api.enterprise.githubcopilot.com/chat/completions"

MAX_TOOL_CALLS = int(os.environ.get("MAX_TOOL_CALLS") or "40")
MODEL = os.environ.get("COPILOT_MODEL") or "gpt-4.1"
WORKSPACE = os.getcwd()
LOG_DIR = Path(".bump-fix")
JENKINS_POLL = 15
OUTPUT_LIMIT = 24000


def run(cmd: list[str], timeout: int = 300, stdin: bytes = None):
    """Run a command; return truncated combined output and exit code."""
    try:
        proc = subprocess.run(
            cmd,
            cwd=WORKSPACE,
            input=stdin,
            timeout=timeout,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        out = proc.stdout.decode(errors="replace")
        code = proc.returncode
    except subprocess.TimeoutExpired:
        return f"(command timed out after {timeout}s)", -1
    return _truncate(out), code


def _truncate(out: str) -> str:
    if len(out) > OUTPUT_LIMIT:
        out = (
            f"(output truncated: {len(out)} bytes total)\n"
            + out[: OUTPUT_LIMIT // 2]
            + "\n...[truncated]...\n"
            + out[-OUTPUT_LIMIT // 2 :]
        )
    return out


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


def load_prompt() -> str:
    prompt = Path(__file__).resolve().parent.parent / "cicd" / "bump_fix_prompt.md"
    text = prompt.read_text(encoding="utf-8", errors="replace")
    # Drop YAML front matter if present.
    import re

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


class JenkinsZos:
    """z/OS builds through the existing Jenkins PR-Build-Test job.

    Same credentials and polling pattern as build_and_test.yml, so no new
    hosts, keys or tokens are needed.
    """

    JOB = "PR-Build-Test"

    def __init__(self):
        self.host = (os.environ.get("JENKINS_HOST_URL") or "").rstrip("/")
        self.user = os.environ.get("JENKINS_USER", "")
        self.token = os.environ.get("JENKINS_API_TOKEN", "")
        self.available = bool(self.host and self.user and self.token)
        if not self.available:
            print("[bump-fix] Jenkins credentials not set; z/OS rebuild disabled", file=sys.stderr)

    def _get(self, path: str, raw: bool = False):
        import base64

        auth = base64.b64encode(f"{self.user}:{self.token}".encode()).decode()
        req = urllib.request.Request(
            self.host + path,
            headers={
                "Authorization": f"Basic {auth}",
                "User-Agent": "Mozilla/5.0",
            },
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = resp.read()
            return data if raw else json.loads(data.decode())

    def _post(self, path: str, fields: dict):
        import base64

        auth = base64.b64encode(f"{self.user}:{self.token}".encode()).decode()
        body = urllib.parse.urlencode(fields).encode()
        req = urllib.request.Request(
            self.host + path,
            data=body,
            headers={
                "Authorization": f"Basic {auth}",
                "User-Agent": "Mozilla/5.0",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.headers.get("Location", "")

    def build(self, repo_url: str, branch: str) -> tuple[str, int]:
        """Trigger a build of <branch> and wait; return (log, exit code)."""
        if not self.available:
            return "Jenkins not configured for this run.", 1
        cause = urllib.parse.quote(
            f"bump-fix verification build: {repo_url} @ {branch}"
        )
        location = self._post(
            f"/job/{self.JOB}/buildWithParameters?token=jenkinstest&cause={cause}",
            {"PORT_GITHUB_REPO": repo_url, "PORT_BRANCH": branch},
        )
        queue_url = location.rstrip("/")
        if not queue_url:
            return "Could not queue Jenkins build (no Location header).", 1

        # Wait for the queue item to become a build.
        number = None
        deadline = time.time() + 1800
        while time.time() < deadline:
            try:
                item = self._get(f"{queue_url.split(self.host, 1)[1]}/api/json")
                number = (item.get("executable") or {}).get("number")
                if number:
                    break
            except Exception:
                pass
            time.sleep(JENKINS_POLL)
        if not number:
            return "Jenkins build never left the queue.", 1
        print(f"[bump-fix] Jenkins build #{number} running", file=sys.stderr)

        while time.time() < deadline:
            try:
                info = self._get(f"/job/{self.JOB}/{number}/api/json")
                if info.get("building") is not True:
                    break
            except Exception:
                pass
            time.sleep(JENKINS_POLL)
        else:
            return f"Jenkins build #{number} timed out.", 1

        try:
            log = self._get(f"/job/{self.JOB}/{number}/consoleText", raw=True).decode(
                errors="replace"
            )
        except Exception as e:
            log = f"(could not fetch console output: {e})"

        # Archived artifacts (config.log, build logs, test.status) if any.
        try:
            import io

            zip_bytes = self._get(
                f"/job/{self.JOB}/{number}/artifact/*zip*/archive.zip", raw=True
            )
            artifacts = LOG_DIR / f"jenkins-{number}-artifacts"
            artifacts.mkdir(parents=True, exist_ok=True)
            zipfile.ZipFile(io.BytesIO(zip_bytes)).extractall(artifacts)
            note = f"\nArchived build artifacts extracted to {artifacts}/ (config.log etc.)."
        except Exception:
            note = "\n(No archived artifacts available for this build.)"

        result = info.get("result", "UNKNOWN")
        ok = 0 if result == "SUCCESS" else 1
        return (
            f"Jenkins build #{number} result: {result}.{note}\n"
            f"----- console output (tail) -----\n{_truncate(log[-OUTPUT_LIMIT:])}",
            ok,
        )


class Git:
    """Local git operations; pushes use the workflow's GITHUB_TOKEN."""

    def __init__(self):
        self.repo = os.environ.get("GITHUB_REPOSITORY", "")
        self.token = os.environ.get("GITHUB_TOKEN", "")
        self.head_branch = os.environ.get("HEAD_BRANCH", "")
        self.verified_branch = None

    def _url(self):
        return f"https://x-access-token:{self.token}@github.com/{self.repo}.git"

    def working_tree_dirty(self) -> bool:
        out, code = run(["git", "status", "--porcelain"])
        return code == 0 and bool(out.strip())

    def push_verification_branch(self) -> tuple[str, int]:
        """Commit the working tree to a temp branch and push it (no PR, so the
        pipeline is not re-triggered). Returns branch name."""
        if not self.working_tree_dirty():
            return "Working tree is clean; nothing to verify. Edit files first.", 1
        branch = f"bump-fix/pr{os.environ.get('PR_NUMBER', 'x')}-{int(time.time())}"
        for cmd in (
            ["git", "config", "user.name", "zopen-bump-fix[bot]"],
            ["git", "config", "user.email", "bump-fix@zopen.community"],
            ["git", "checkout", "-b", branch],
            ["git", "add", "-A"],
            ["git", "commit", "-m", f"bump-fix verification snapshot"],
            ["git", "push", self._url(), f"HEAD:{branch}"],
        ):
            out, code = run(cmd)
            if code != 0:
                run(["git", "checkout", self.head_branch])
                return f"git step failed ({' '.join(cmd[:3])}): {out}", code
        self.verified_branch = branch
        run(["git", "checkout", self.head_branch])  # keep editing the PR branch
        return branch, 0

    def push_to_pr_branch(self) -> tuple[str, int]:
        """Push the verified commit onto the PR branch (this re-triggers the
        normal BuildAndTest pipeline, which gates the auto-merge)."""
        if not self.verified_branch:
            return "No verified branch to push.", 1
        out, code = run(
            ["git", "push", self._url(), f"{self.verified_branch}:{self.head_branch}"]
        )
        if code != 0:
            return f"push to PR branch failed: {out}", code
        return f"Pushed {self.verified_branch} to {self.head_branch}.", 0


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": (
                "Run a shell command in the checked-out PR workspace (the full "
                "port source tree). Use it to inspect files, search the code "
                "base, apply edits and read the z/OS logs under .bump-fix/."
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
                "Verify your current working-tree changes on z/OS: they are "
                "committed to a temporary branch and built by the same Jenkins "
                "job the CI pipeline uses. Returns the build result, the "
                "console log tail, and archived artifacts (config.log etc.) "
                "under .bump-fix/. Each call takes minutes; batch your edits "
                "before calling. Call this before finish when Jenkins is "
                "available."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": (
                "End the fix attempt. fixed=true means the working tree "
                "contains a complete fix (verified by zos_rebuild when Jenkins "
                "is available); it will be pushed to the PR branch and the "
                "normal pipeline will re-validate. fixed=false means giving "
                "up; the summary becomes a triage comment for maintainers."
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
    pat = os.environ.get("COPILOT_TOKEN", "")
    if not pat:
        print("[bump-fix] COPILOT_TOKEN not set; nothing to do", file=sys.stderr)
        return 1

    jenkins = JenkinsZos()
    git = Git()
    repo_url = f"https://github.com/{git.repo}.git"
    initial_log = LOG_DIR / "initial-build.log"
    log_note = (
        f"The failed build's console output is at {initial_log}."
        if initial_log.exists()
        else "No Jenkins log was available."
    )
    zos_note = (
        "Jenkins is available: verify fixes with zos_rebuild before finishing."
        if jenkins.available
        else "Jenkins is NOT available: analyse from the log, patch, and say "
        "plainly that the fix is unverified on z/OS."
    )

    system = load_prompt()
    task = (
        f"Failed bump PR #{pr_number} on branch '{head_branch}' of "
        f"{git.repo}. {log_note} {zos_note}\n"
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
    verify_note = ""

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
            print(
                f"[bump-fix] tool {tool_calls_used}/{MAX_TOOL_CALLS}: {name} {args}",
                file=sys.stderr,
            )

            if name == "run_command":
                output, _ = run(["bash", "-c", args.get("command", "true")])
            elif name == "zos_rebuild":
                branch, code = git.push_verification_branch()
                if code != 0:
                    output = branch
                else:
                    output, code = jenkins.build(repo_url, branch)
                    if code == 0:
                        verify_note = f"Verified by Jenkins build of {branch}."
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
        if git.verified_branch:
            push_out, push_code = git.push_to_pr_branch()
            print(f"[bump-fix] push: {push_out}", file=sys.stderr)
            if push_code != 0:
                fixed = False
                summary += f"\n\nPush to the PR branch failed: {push_out}"
        else:
            summary += "\n\nNote: the fix was not verified on z/OS in this run."

    badge = "✅" if fixed else "❌"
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
