#!/usr/bin/env python3
"""Gather CodeQL alert facts and code context for AI security triage.

This script fetches open CodeQL scanning alerts from a target repository, extracts the relevant
source code around each flagged location (read at the commit that was actually scanned), resolves
the declarations of the variables used on the flagged line, and formats a fact sheet for the AI
agent to separate false positives from real issues.

Modes:
  - Full repository (default): open alerts on the default branch.
  - Pull request (--pr N): open alerts on refs/pull/N/merge, each labelled "new" (introduced by the
    PR) or "pre-existing" (also open on the default branch).

Usage:
  python3 tools/codeql_alert_triage.py --repo zopencommunity/curlport --output /tmp/gh-aw/codeql/triage_facts.md
  python3 tools/codeql_alert_triage.py --repo curlport --alert-number 15 --output /tmp/gh-aw/codeql/triage_facts.md
  python3 tools/codeql_alert_triage.py --repo curlport --pr 42 --output /tmp/gh-aw/codeql/triage_facts.md
"""

from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

# Only repos owned by this org/user may be triaged. The workflow sets CODEQL_TRIAGE_ORG to the
# repository owner (zopencommunity upstream, the fork owner on forks).
ORG = os.environ.get("CODEQL_TRIAGE_ORG", "").strip() or "zopencommunity"
API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
CONTEXT_WINDOW = 100  # Number of lines before and after the alert line
MAX_FETCH = 300  # Upper bound on alerts fetched (and compared) per list
PAGE_SIZE = 100
MAX_DECLARATIONS = 20  # Declarations/#defines shown per alert
MAX_IDENTIFIERS = 15  # Identifiers looked up per alert
MAX_FLAGGED_LINES = 5  # Alerts spanning more lines are not eligible for a one-click suggestion
REPO_NAME_RE = re.compile(r"^[a-zA-Z0-9_.-]+$")
IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
SEVERITY_RANK = {"critical": 0, "high": 1, "error": 1, "medium": 2, "warning": 2, "low": 3, "note": 3}
# Words that are never a buffer or limit variable worth looking up.
NOISE_WORDS = {
    "if", "else", "for", "while", "do", "return", "sizeof", "switch", "case", "default", "break",
    "continue", "goto", "typedef", "struct", "enum", "union", "const", "static", "extern", "volatile",
    "unsigned", "signed", "void", "char", "short", "int", "long", "float", "double", "size_t",
    "ssize_t", "NULL", "true", "false", "def", "import", "from", "in", "and", "or", "not", "is",
    "elif", "None", "True", "False", "self", "try", "except", "with", "as", "lambda", "pass",
}


def get_token(args_token: str | None) -> str:
    token = args_token or os.environ.get("GITHUB_TOKEN") or os.environ.get("ISSUE_TOKEN") or ""
    return token.strip()


def github_request(endpoint: str, token: str, method: str = "GET",
                   body: dict | None = None) -> tuple[dict | list | None, str | None]:
    url = f"{API}/{endpoint.lstrip('/')}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "zopen-codeql-triage",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=payload, headers=headers, method=method)
    ctx = None
    cert_path = Path(__file__).resolve().parent.parent / "cacert.pem"
    if cert_path.exists():
        import ssl
        ctx = ssl.create_default_context(cafile=str(cert_path))

    try:
        with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
            data = resp.read()
            return json.loads(data.decode("utf-8") or "{}"), None
    except urllib.error.HTTPError as e:
        msg = f"HTTP {e.code} ({e.reason})"
        sys.stderr.write(f"HTTPError {e.code} fetching {url}: {e.reason}\n")
        return None, msg
    except Exception as e:
        msg = str(e)
        sys.stderr.write(f"Error fetching {url}: {e}\n")
        return None, msg


def fetch_raw_file(owner: str, repo: str, path: str, refs: list[str], token: str) -> str | None:
    """Fetch a file at the first ref that works (scanned commit first, then branch fallbacks)."""
    for ref in refs:
        if not ref:
            continue
        endpoint = f"repos/{owner}/{repo}/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref, safe='/')}"
        res, _ = github_request(endpoint, token)
        if isinstance(res, dict) and "content" in res and res.get("encoding") == "base64":
            try:
                return base64.b64decode(res["content"]).decode("utf-8", errors="replace")
            except Exception:
                continue
    return None


def window_bounds(total_lines: int, start_line: int, end_line: int) -> tuple[int, int]:
    return max(1, start_line - CONTEXT_WINDOW), min(total_lines, end_line + CONTEXT_WINDOW)


def extract_code_snippet(file_content: str, start_line: int, end_line: int) -> str:
    lines = file_content.splitlines()
    total_lines = len(lines)
    first_line, last_line = window_bounds(total_lines, start_line, end_line)

    snippet_lines = []
    for lno in range(first_line, last_line + 1):
        idx = lno - 1
        line_str = lines[idx] if idx < total_lines else ""
        if start_line <= lno <= end_line:
            prefix = f"👉 {lno:5d} | "
        else:
            prefix = f"   {lno:5d} | "
        snippet_lines.append(f"{prefix}{line_str}")

    return "\n".join(snippet_lines)


def find_declarations(file_content: str, start_line: int, end_line: int) -> list[tuple[str, int, str]]:
    """Locate declarations/#defines of identifiers on the flagged line that lie outside the snippet.

    Buffer sizes and limits are often declared far from the flagged line. Reading the real
    declaration (instead of guessing) is what makes a false-positive verdict trustworthy.
    """
    lines = file_content.splitlines()
    first_line, last_line = window_bounds(len(lines), start_line, end_line)
    flagged = " ".join(lines[max(0, start_line - 1):end_line])

    identifiers: list[str] = []
    for ident in IDENT_RE.findall(flagged):
        if ident not in NOISE_WORDS and ident not in identifiers:
            identifiers.append(ident)
    identifiers = identifiers[:MAX_IDENTIFIERS]

    found: list[tuple[str, int, str]] = []
    seen: set[str] = set()
    queue = list(identifiers)
    while queue and len(found) < MAX_DECLARATIONS:
        ident = queue.pop(0)
        if ident in seen:
            continue
        seen.add(ident)
        name = re.escape(ident)
        pattern = re.compile(
            rf"^\s*(?!return\b|else\b)(?:#\s*define\s+{name}\b"
            rf"|(?:[A-Za-z_]\w*[\s*]+)+{name}\s*(?:\[[^\]]*\])?\s*(?:=|;|,|\)))"
            rf"|^\s*{name}\s*=[^=]"
        )
        hits = 0
        for lno, line in enumerate(lines, 1):
            if first_line <= lno <= last_line or len(line) > 300:
                continue
            if pattern.search(line):
                found.append((ident, lno, line.rstrip()))
                hits += 1
                # One level deeper: a buffer's size is usually a constant named in its declaration.
                for dep in IDENT_RE.findall(line):
                    if dep not in NOISE_WORDS and dep not in seen and len(queue) < MAX_IDENTIFIERS * 2:
                        queue.append(dep)
                if hits >= 2:
                    break
    return found[:MAX_DECLARATIONS]


def parse_repo_name(raw_repo: str) -> tuple[str, str]:
    raw = raw_repo.strip().strip("/")
    if "/" in raw:
        parts = raw.split("/")
        if len(parts) == 2 and parts[0] and parts[1]:
            return parts[0], parts[1]
    return ORG, raw


def normalize_repo_name(repo_name: str) -> str:
    """Add the 'port' suffix to short names ('curl' -> 'curlport'); 'meta' is left alone."""
    if repo_name.lower().endswith("port") or repo_name.lower() == "meta":
        return repo_name
    return f"{repo_name}port"


def normalize_alert_path(path: str, repo: str) -> str:
    """Normalize file paths by removing leading './' and redundant '<repo>/' prefixes."""
    cleaned = path.strip()
    # Strip only literal "./" segments; lstrip("./") would also eat the dots of ".github/".
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    prefix = f"{repo}/"
    if cleaned.lower().startswith(prefix.lower()):
        return cleaned[len(prefix):]
    return cleaned


def parse_slash_command_args(comment_body: str) -> tuple[str | None, int | None, int | None]:
    """Extract repo name, optional alert number, and optional PR number from a slash command comment.
    Example:
      /codeql curlport
      /analyze-codeql zopencommunity/curlport 42
      /codeql alert:15
      /codeql curlport pr:42
      /codeql curlport --pr 42
    Returns:
      (repo, alert_no, pr_no)
    """
    cleaned = re.sub(r"^/(?:analyze-codeql|codeql|triage-security)\s*", "", comment_body.strip(), flags=re.IGNORECASE)
    parts = cleaned.split()
    repo = None
    alert_no = None
    pr_no = None

    idx = 0
    while idx < len(parts):
        part = parts[idx]
        if part in ("--pr", "-p") and idx + 1 < len(parts) and parts[idx + 1].isdigit():
            pr_no = int(parts[idx + 1])
            idx += 2
            continue
        if part.startswith("--pr="):
            val = part.split("=", 1)[1]
            if val.isdigit():
                pr_no = int(val)
            idx += 1
            continue
        if part in ("--alert", "--alert-number", "-a") and idx + 1 < len(parts) and parts[idx + 1].isdigit():
            alert_no = int(parts[idx + 1])
            idx += 2
            continue
        if part.startswith("--alert=") or part.startswith("--alert-number="):
            val = part.split("=", 1)[1]
            if val.isdigit():
                alert_no = int(val)
            idx += 1
            continue
        if part.lower().startswith("pr:") or part.lower().startswith("pr#"):
            num_str = re.sub(r"[^\d]", "", part)
            if num_str.isdigit():
                pr_no = int(num_str)
            idx += 1
            continue
        if part.lower().startswith("alert:") or part.startswith("#"):
            num_str = re.sub(r"[^\d]", "", part)
            if num_str.isdigit():
                alert_no = int(num_str)
            idx += 1
            continue
        if part.isdigit():
            if alert_no is None:
                alert_no = int(part)
            idx += 1
            continue
        # Options (e.g. a dangling "--pr") are never a repository name.
        if not repo and not part.startswith("-") and re.match(r"^[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)?$", part):
            repo = part
            idx += 1
            continue
        idx += 1

    return repo, alert_no, pr_no


def fetch_alerts(owner: str, repo: str, token: str, ref: str | None = None,
                 limit: int = MAX_FETCH) -> tuple[list[dict], str | None]:
    """Fetch open code-scanning alerts, following pagination. ref=None means the default branch.

    Returns an error string alongside the alerts when the list may be incomplete, including when the
    limit is reached while more pages may exist.
    """
    alerts: list[dict] = []
    page = 1
    while len(alerts) < limit:
        endpoint = f"repos/{owner}/{repo}/code-scanning/alerts?state=open&per_page={PAGE_SIZE}&page={page}"
        if ref:
            endpoint += f"&ref={urllib.parse.quote(ref, safe='/')}"
        res, err = github_request(endpoint, token)
        if err:
            return alerts, err
        if not isinstance(res, list):
            return alerts, "unexpected response from the code-scanning alerts API"
        alerts.extend(res)
        if len(res) < PAGE_SIZE:
            return alerts, None
        page += 1
    return alerts[:limit], f"reached the {limit}-alert fetch limit"


def alert_severity(alert: dict) -> str:
    rule = alert.get("rule", {})
    return str(rule.get("security_severity_level") or rule.get("severity") or "medium")


def check_freshness(owner: str, repo: str, token: str, pr: int | None, default_branch: str) -> str | None:
    """Return a warning when the newest CodeQL analysis is not for the current head commit."""
    if pr:
        scan_ref = f"refs/pull/{pr}/merge"
        pull, err = github_request(f"repos/{owner}/{repo}/pulls/{pr}", token)
        if err or not isinstance(pull, dict):
            return None
        current = {pull.get("head", {}).get("sha"), pull.get("merge_commit_sha")}
        what = f"PR #{pr}"
    else:
        scan_ref = f"refs/heads/{default_branch}"
        commit, err = github_request(f"repos/{owner}/{repo}/commits/{urllib.parse.quote(default_branch, safe='')}", token)
        if err or not isinstance(commit, dict):
            return None
        current = {commit.get("sha")}
        what = f"`{default_branch}`"
    current.discard(None)

    analyses, err = github_request(
        f"repos/{owner}/{repo}/code-scanning/analyses?ref={urllib.parse.quote(scan_ref, safe='/')}&per_page=1", token)
    if err or not isinstance(analyses, list):
        return None
    if not analyses:
        return f"No CodeQL analysis found for {what}; there may be nothing to triage yet."
    scanned = analyses[0].get("commit_sha", "")
    if current and scanned not in current:
        return (f"The latest CodeQL scan of {what} is for commit `{scanned[:12]}`, which is not the current head. "
                "Results may be stale; re-run the CodeQL workflow for up-to-date alerts.")
    return None


def write_alerts_json(path: str, owner: str, repo: str, pr: int | None, notes: list[str],
                      alerts: list[dict], pre_existing: int) -> None:
    """Write the validated alert list that codeql_alert_actions.py reads."""
    slim = []
    for alert in alerts:
        inst = alert.get("most_recent_instance", {})
        loc = inst.get("location", {})
        rule = alert.get("rule", {})
        slim.append({
            "number": alert.get("number"),
            "html_url": alert.get("html_url", ""),
            "rule_id": rule.get("id", "unknown-rule"),
            "title": rule.get("description") or rule.get("name") or rule.get("id", "unknown-rule"),
            "severity": alert_severity(alert),
            "path": normalize_alert_path(loc.get("path", ""), repo),
            "start_line": loc.get("start_line", 1),
            "end_line": loc.get("end_line", loc.get("start_line", 1)),
            "origin": alert.get("_origin"),
            "flagged_text": alert.get("_flagged_text"),
        })
    json_path = Path(path)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps({
        "owner": owner,
        "repo": repo,
        "pr": pr,
        "notes": notes,
        "pre_existing": pre_existing,
        "alerts": slim,
    }, indent=2), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Gather CodeQL alerts and code context for AI triage.")
    parser.add_argument("--repo", help="Repository to analyze (e.g., 'curlport' or 'zopencommunity/curlport')")
    parser.add_argument("--alert-number", type=int, help="Specific alert number to triage (default: all open alerts)")
    parser.add_argument("--pr", type=int, help="Pull request number in the target repo: triage alerts on "
                        "refs/pull/N/merge and label them new vs pre-existing")
    parser.add_argument("--max-alerts", type=int, default=15, help="Maximum number of alerts to process in one run (default: 15)")
    parser.add_argument("--issue", help="Target GitHub issue or PR number")
    parser.add_argument("--aw-context", help="Agentic workflow context (JSON string)")
    parser.add_argument("--output", default="/tmp/gh-aw/codeql/triage_facts.md", help="Output Markdown path")
    parser.add_argument("--json-output", help="Also write the validated alert list as JSON (input for codeql_alert_actions.py)")
    parser.add_argument("--github-token", help="GitHub API Token")
    args = parser.parse_args()

    token = get_token(args.github_token)
    target_repo = args.repo
    alert_no = args.alert_number
    issue_number = args.issue
    pr = args.pr if args.pr and args.pr > 0 else None

    # Parse slash command context if available
    if args.aw_context:
        try:
            ctx = json.loads(args.aw_context)
            if "comment_body" in ctx:
                parsed_repo, parsed_alert, parsed_pr = parse_slash_command_args(ctx["comment_body"])
                if parsed_repo and not target_repo:
                    target_repo = parsed_repo
                if parsed_alert and not alert_no:
                    alert_no = parsed_alert
                if parsed_pr and not pr:
                    pr = parsed_pr
            if "item_number" in ctx and not issue_number:
                issue_number = str(ctx["item_number"])
        except Exception as e:
            sys.stderr.write(f"Warning: Could not parse aw_context: {e}\n")

    if not target_repo:
        sys.stderr.write("Error: No target repository specified.\n")
        return 1

    owner, repo_name = parse_repo_name(target_repo)
    # If user passed "curl" or "zopencommunity/curl", normalize to "curlport"
    repo_name = normalize_repo_name(repo_name)

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    print(f"Fetching CodeQL alerts for {owner}/{repo_name}...")

    alerts_data: list[dict] = []
    fetch_error = None
    repo_info = None
    notes: list[str] = []
    pre_existing = 0  # PR mode: alerts already open on the default branch (not triaged or shown)

    # Strictly validate repository owner and name format
    if not REPO_NAME_RE.match(owner) or not REPO_NAME_RE.match(repo_name):
        fetch_error = f"Invalid repository name '{target_repo}'. Owner and repository name must contain only alphanumeric characters, '-', '_', and '.'."
        sys.stderr.write(f"Error: {fetch_error}\n")
    elif owner.lower() != ORG.lower():
        fetch_error = f"Target repository '{owner}/{repo_name}' is outside the '{ORG}' organization"
        sys.stderr.write(f"Error: {fetch_error}\n")
    else:
        # Strictly verify repository metadata: must be a dict, full_name must match, private must be explicitly False, and visibility must be 'public'
        repo_info, repo_err = github_request(f"repos/{owner}/{repo_name}", token)
        if repo_err:
            fetch_error = f"Cannot verify repository '{owner}/{repo_name}': {repo_err}"
        elif not isinstance(repo_info, dict):
            fetch_error = f"Invalid repository metadata response for '{owner}/{repo_name}'"
        elif repo_info.get("full_name", "").lower() != f"{owner}/{repo_name}".lower():
            fetch_error = f"Repository full_name mismatch: expected '{owner}/{repo_name}', got '{repo_info.get('full_name')}'"
        elif repo_info.get("private") is not False:
            fetch_error = f"Repository '{owner}/{repo_name}' is private. Security triage is restricted to public repositories."
        elif repo_info.get("visibility") != "public":
            fetch_error = f"Repository '{owner}/{repo_name}' visibility is not public ({repo_info.get('visibility')}). Security triage is restricted to public repositories."

    default_branch = (repo_info.get("default_branch") or "main") if isinstance(repo_info, dict) else "main"
    pr_mode = bool(pr) and not alert_no  # a single alert number always wins over --pr
    if pr and alert_no:
        notes.append(f"--alert-number given: --pr {pr} ignored, so no new vs pre-existing labels.")

    if not fetch_error and alert_no:
        endpoint = f"repos/{owner}/{repo_name}/code-scanning/alerts/{alert_no}"
        single_alert, err = github_request(endpoint, token)
        if single_alert and isinstance(single_alert, dict) and "number" in single_alert:
            alerts_data = [single_alert]
        else:
            fetch_error = err or f"Alert #{alert_no} not found"
            sys.stderr.write(f"Alert #{alert_no} not found or inaccessible in {owner}/{repo_name}: {fetch_error}\n")
    elif not fetch_error:
        scan_ref = f"refs/pull/{pr}/merge" if pr_mode else None
        alerts_data, err = fetch_alerts(owner, repo_name, token, ref=scan_ref)
        if err and not alerts_data:
            fetch_error = err
        elif err:
            notes.append(f"Fetching alerts stopped early ({err}); the list may be incomplete.")

        if not fetch_error:
            if pr_mode:
                base_alerts, base_err = fetch_alerts(owner, repo_name, token)
                if base_err:
                    notes.append(f"Could not fetch all default-branch alerts ({base_err}), so new vs pre-existing "
                                 "could not be determined; all alerts on this PR are shown.")
                else:
                    # Alert numbers are repository-scoped: an alert that already exists on the default
                    # branch keeps its number on the PR ref, so a new occurrence of the same rule in the
                    # same file still gets its own number and is reported as new.
                    known = {a.get("number") for a in base_alerts}
                    for a in alerts_data:
                        a["_origin"] = "pre-existing" if a.get("number") in known else "new"
                    # A PR only reports what it introduces. Pre-existing alerts are counted, not triaged,
                    # so they do not use up the --max-alerts budget or the model's attention.
                    pre_existing = sum(1 for a in alerts_data if a["_origin"] == "pre-existing")
                    alerts_data = [a for a in alerts_data if a["_origin"] == "new"]
            freshness = check_freshness(owner, repo_name, token, pr if pr_mode else None, default_branch)
            if freshness:
                notes.append(freshness)

            # New alerts first, then by severity, so truncation never drops the most important ones.
            alerts_data.sort(key=lambda a: (a.get("_origin") != "new",
                                            SEVERITY_RANK.get(alert_severity(a).lower(), 2)))
            if len(alerts_data) > args.max_alerts:
                notes.append(f"{len(alerts_data)} open alerts found; only the first {args.max_alerts} "
                             "(new first, then by severity) were triaged. Re-run with --max-alerts or --alert-number for the rest.")
                alerts_data = alerts_data[:args.max_alerts]

    # Build facts document
    lines = []
    lines.append(f"# CodeQL Alert Triage Facts for `{owner}/{repo_name}`")
    lines.append("")
    lines.append(f"- **Target Repository:** `{owner}/{repo_name}`")
    if pr_mode:
        lines.append(f"- **Mode:** Pull request #{pr} (alerts on `refs/pull/{pr}/merge`)")
    else:
        lines.append(f"- **Mode:** Full repository (`{default_branch}` branch)")
    lines.append(f"- **Issue/Context Number:** `#{issue_number}`" if issue_number else "- **Issue/Context:** Standalone / Manual Run")
    lines.append(f"- **Alerts Processed:** {len(alerts_data)}")
    lines.append("")
    for note in notes:
        lines.append(f"> ⚠️ {note}")
    if notes:
        lines.append("")

    if fetch_error:
        lines.append(f"> ❌ **Error accessing CodeQL alerts:** `{fetch_error}`.")
        if pr_mode and "HTTP 404" in fetch_error:
            lines.append(f"> A 404 usually means CodeQL has not finished analysing PR #{pr} yet. Wait for the CodeQL check to complete, then re-run.")
        elif "HTTP 404" in fetch_error:
            lines.append("> A 404 usually means CodeQL has never run on this repository (no `.github/workflows/codeql.yml`), so there are no scan results yet.")
        else:
            lines.append("> Please verify that the `zopen-codeql` GitHub App is installed on the target repository with `security-events: read` access.")
        lines.append("")
        out_path.write_text("\n".join(lines), encoding="utf-8")
        print(f"Wrote {len(lines)} lines to {out_path}")
        return 0

    if not alerts_data:
        if pr_mode:
            lines.append(f"> ℹ️ **No new CodeQL alerts in this pull request.** "
                         f"{pre_existing} pre-existing alert(s) on the default branch are not shown.")
        else:
            lines.append("> ℹ️ **No open CodeQL alerts found** for this repository.")
        lines.append("")
        out_path.write_text("\n".join(lines), encoding="utf-8")
        print(f"Wrote {len(lines)} lines to {out_path}")
        if args.json_output:
            write_alerts_json(args.json_output, owner, repo_name, pr if pr_mode else None, notes, [], pre_existing)
        return 0

    lines.append("## Open Alerts to Triage")
    lines.append("")

    for alert in alerts_data:
        num = alert.get("number")
        html_url = alert.get("html_url", "")
        rule = alert.get("rule", {})
        rule_id = rule.get("id", "unknown-rule")
        rule_desc = rule.get("description", "")
        rule_tags = rule.get("tags", [])
        cwe_list = [t for t in rule_tags if t.lower().startswith("external/cwe/")]
        severity = alert_severity(alert)

        most_recent = alert.get("most_recent_instance", {})
        location = most_recent.get("location", {})
        file_path = location.get("path", "")
        start_line = location.get("start_line", 1)
        end_line = location.get("end_line", start_line)
        ref = most_recent.get("ref", "refs/heads/main").replace("refs/heads/", "")
        commit_sha = most_recent.get("commit_sha", "")
        msg = most_recent.get("message", {}).get("text", "")
        origin = alert.get("_origin")
        display_path = normalize_alert_path(file_path, repo_name) if file_path else ""

        lines.append(f"### Alert #{num}: `{rule_id}` ({severity.upper()})")
        lines.append(f"- **Alert Link:** [{owner}/{repo_name} #{num}]({html_url})")
        lines.append(f"- **Rule Description:** {rule_desc}")
        lines.append(f"- **Message:** {msg}")
        if cwe_list:
            lines.append(f"- **CWE:** {', '.join(cwe_list)}")
        if origin:
            lines.append(f"- **Origin:** {origin} (relative to the default branch)")
        lines.append(f"- **Location:** `{display_path or file_path}` (Lines {start_line}-{end_line})")
        if commit_sha:
            lines.append(f"- **Scanned commit:** `{commit_sha[:12]}` (source below is read at this commit)")
        lines.append("")

        # Fetch code context at the scanned commit, so line numbers match what CodeQL flagged.
        code_snippet = None
        declarations: list[tuple[str, int, str]] = []
        if file_path:
            norm_path = normalize_alert_path(file_path, repo_name)
            file_content = fetch_raw_file(owner, repo_name, norm_path, [commit_sha, ref], token)
            if file_content is None and norm_path != file_path:
                file_content = fetch_raw_file(owner, repo_name, file_path, [commit_sha, ref], token)
            if file_content:
                if end_line - start_line < MAX_FLAGGED_LINES:
                    # The exact flagged lines, so a proposed replacement can be checked against them.
                    flagged = file_content.splitlines()[start_line - 1:end_line]
                    alert["_flagged_text"] = "\n".join(flagged) if flagged else None
                code_snippet = extract_code_snippet(file_content, start_line, end_line)
                declarations = find_declarations(file_content, start_line, end_line)

        if code_snippet:
            lines.append("**Source Code Context:**")
            # Determine code fence language
            ext = Path(file_path).suffix.lstrip(".")
            lang = "c" if ext in ("c", "h", "cpp", "hpp", "cc", "cxx") else ext or "text"
            lines.append(f"```{lang}")
            lines.append(code_snippet)
            lines.append("```")
            if declarations:
                lines.append("")
                lines.append("**Declarations of identifiers on the flagged line, found outside the snippet** "
                             "(use these to check buffer sizes and limits instead of guessing):")
                lines.append(f"```{lang}")
                for ident, lno, text in declarations:
                    lines.append(f"{lno:5d} | {text}   /* {ident} */")
                lines.append("```")
        else:
            lines.append("> ⚠️ *Could not fetch source code snippet from repository.*")

        lines.append("")
        lines.append("---")
        lines.append("")

    out_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"✅ Successfully wrote facts for {len(alerts_data)} alerts to {out_path}")

    if args.json_output:
        write_alerts_json(args.json_output, owner, repo_name, pr if pr_mode else None, notes, alerts_data, pre_existing)
    return 0


if __name__ == "__main__":
    sys.exit(main())
