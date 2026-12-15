#!/usr/bin/env python3
"""Sync root project.yaml files from the lab org into nyuolab-internal.

internal.nyuolab.org/projects renders every project from three files in its
`projects/<slug>/` folder (github.yaml auto-collected < summary.yaml
model-written < project.yaml human-edited; any field set in a higher layer
wins). Its docs say the project.yaml copies are made by hand today and that
"the lab-dashboard puller can fill the folder at build time later". This is
that puller: it scans the org for repos with a root project.yaml (this
board's contract) and opens/updates ONE pull request against nyuolab-internal
landing them at projects/<slug>/project.yaml — the human-override layer.

Semantics:
  - files are copied VERBATIM from each repo's default branch. The internal
    schema is a superset of this board's (actions, links, lead {name, netid})
    so nothing may be round-tripped through our normalizer.
  - the sync only ever PROPOSES: every landing goes through a PR, because
    pushes to nyuolab-internal main fire the test -> build -> deploy pipeline,
    and the lab's convention is "change it with a pull request". Review the
    diff — if the internal copy had hand edits, they show up in the PR and it
    can be rejected.
  - repos that drop their project.yaml are NOT deleted from the internal
    repo; the internal copy may be intentionally standalone.
  - slugs match scripts/collect_repos.py on the internal repo (lower-case,
    [a-z0-9-]), so files land beside the auto-collected github.yaml. If a repo
    was carded under a different slug (renamed repo), that folder is found via
    its github.yaml instead of creating a duplicate card.

Modes:
  python scripts/sync_internal.py --dry-run   # report what would be PR'd
  python scripts/sync_internal.py             # open/update the sync PR

Needs $GITHUB_TOKEN (or $INTERNAL_SYNC_TOKEN) with read access to the org's
repos and push access to the internal repo — locally `gh auth token` works.

Dependencies: Python standard library + pyyaml.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

import yaml

from pull import list_owner_repos  # same folder; reuses its org scanning

API = "https://api.github.com"
STATUSES = {"active", "writing", "submitted", "published", "paused"}


def log(msg: str) -> None:
    print(f"[sync] {msg}", file=sys.stderr)


# ---------------------------------------------------------------------------
# GitHub API helpers (pull.py's gh_get_json is GET-only; the sync also writes)
# ---------------------------------------------------------------------------
def gh_api(url: str, token: str, method: str = "GET", payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "lab-dashboard-sync",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read().decode("utf-8")
    return json.loads(body) if body else {}


def fetch_project_yaml_raw(full_name: str, token: str) -> bytes | None:
    """Return the raw bytes of a repo's root project.yaml, or None if absent."""
    try:
        data = gh_api(f"{API}/repos/{full_name}/contents/project.yaml", token)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    if data.get("encoding") == "base64":
        return base64.b64decode(data.get("content", ""))
    return (data.get("content") or "").encode("utf-8")


def blob_sha(data: bytes) -> str:
    """Git blob SHA of `data` — lets us compare against a tree listing without
    fetching every file individually."""
    return hashlib.sha1(b"blob %d\x00" % len(data) + data).hexdigest()


# ---------------------------------------------------------------------------
# Slug / folder mapping (must match scripts/collect_repos.py on the internal repo)
# ---------------------------------------------------------------------------
def slug_for(repo_name: str) -> str:
    s = re.sub(r"[^a-z0-9-]+", "-", repo_name.lower()).strip("-")
    return (s or "repo")[:63]


def resolve_slug(internal: str, ref: str, tree: dict[str, str],
                  repo_full: str, repo_name: str, token: str) -> str:
    """The projects/ folder name for a repo. Normally slug_for(repo_name); if
    that folder doesn't exist, the repo may have been carded under a different
    slug (e.g. it was renamed) — find the folder whose github.yaml names it."""
    slug = slug_for(repo_name)
    prefix = f"projects/{slug}/"
    if any(p.startswith(prefix) for p in tree):
        return slug
    for path in sorted(tree):
        m = re.match(r"^projects/([a-z0-9-]+)/github\.yaml$", path)
        if not m:
            continue
        try:
            facts = yaml.safe_load(fetch_text(internal, ref, path, token)) or {}
        except (urllib.error.HTTPError, yaml.YAMLError):
            continue
        if str(facts.get("repo") or "").lower() == repo_full.lower():
            log(f"note: {repo_full} is carded as projects/{m.group(1)}/; using that folder.")
            return m.group(1)
    return slug


def fetch_text(repo_full: str, ref: str, path: str, token: str) -> str:
    q = urllib.parse.quote(ref, safe="")
    data = gh_api(f"{API}/repos/{repo_full}/contents/{path}?ref={q}", token)
    if data.get("encoding") == "base64":
        return base64.b64decode(data.get("content", "")).decode("utf-8")
    return data.get("content") or ""


def load_tree(repo_full: str, ref: str, token: str) -> dict[str, str]:
    """Map every blob path on `ref` to its blob SHA (one API call)."""
    data = gh_api(f"{API}/repos/{repo_full}/git/trees/{urllib.parse.quote(ref, safe='')}?recursive=1", token)
    if data.get("truncated"):
        log("warning: tree listing truncated; existing-file checks fall back to the PUT retry.")
    return {e["path"]: e["sha"] for e in data.get("tree", []) if e.get("type") == "blob"}


def sane_project_yaml(raw: bytes, repo_full: str) -> bool:
    """Cheap validation so a broken file never lands in the internal repo."""
    try:
        doc = yaml.safe_load(raw.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        log(f"skip {repo_full}: project.yaml unreadable ({exc})")
        return False
    if not isinstance(doc, dict) or not str(doc.get("name") or "").strip():
        log(f"skip {repo_full}: project.yaml has no 'name' (the internal site requires it)")
        return False
    status = doc.get("status")
    if status and status not in STATUSES:
        log(f"note: {repo_full} status '{status}' is not one the internal site renders.")
    return True


# ---------------------------------------------------------------------------
# PR plumbing
# ---------------------------------------------------------------------------
def find_open_pr(internal: str, branch: str, token: str) -> dict | None:
    prs = gh_api(f"{API}/repos/{internal}/pulls?state=open&per_page=100", token)
    for pr in prs:
        head = pr.get("head") or {}
        if head.get("ref") != branch:
            continue
        head_repo = head.get("repo") or {}
        if not head_repo or head_repo.get("full_name") == internal:
            return pr
    return None


def ensure_branch(internal: str, branch: str, sha: str, token: str) -> None:
    url = f"{API}/repos/{internal}/git/refs"
    try:
        gh_api(url, token, "POST", {"ref": f"refs/heads/{branch}", "sha": sha})
        log(f"created branch {branch} at {sha[:8]}")
        return
    except urllib.error.HTTPError as exc:
        if exc.code != 422:
            raise
    # The branch exists but has no open PR (stale from a merged/closed sync):
    # recreate it from the current HEAD so the PR only shows real differences.
    log(f"branch {branch} exists without an open PR; recreating from HEAD {sha[:8]}")
    gh_api(f"{API}/repos/{internal}/git/refs/heads/{urllib.parse.quote(branch, safe='')}", token, "DELETE")
    gh_api(url, token, "POST", {"ref": f"refs/heads/{branch}", "sha": sha})


def put_file(internal: str, branch: str, change: dict, token: str) -> None:
    url = f"{API}/repos/{internal}/contents/{change['path']}"
    payload = {
        "message": (f"sync: {change['status']} {change['path']} from {change['repo']}\n\n"
                    "Co-Authored-By: Claude Code <noreply@anthropic.com>"),
        "content": base64.b64encode(change["raw"]).decode("ascii"),
        "branch": branch,
    }
    if change.get("old_sha"):
        payload["sha"] = change["old_sha"]
    try:
        gh_api(url, token, "PUT", payload)
        return
    except urllib.error.HTTPError as exc:
        if exc.code != 422 or change.get("old_sha"):
            raise
    # 422 without a sha means the file already exists on the branch (our tree
    # data was incomplete). Fetch its current sha and retry.
    current = gh_api(f"{url}?ref={urllib.parse.quote(branch, safe='')}", token)
    payload["sha"] = current["sha"]
    gh_api(url, token, "PUT", payload)


def pr_body(org: str, changes: list[dict]) -> str:
    lines = [
        "Syncs each repo's root `project.yaml` into `projects/<slug>/project.yaml` — "
        "the human-override layer of the three-file merge "
        "(github.yaml < summary.yaml < project.yaml).",
        "",
        "Files are copied **verbatim** from each repo's default branch:",
        "",
    ]
    for ch in changes:
        lines.append(f"- `{ch['path']}` — **{ch['status']}**, from `{ch['repo']}`")
    lines += [
        "",
        "Review notes:",
        "- If a file here shows changes you didn't expect, the internal copy may have "
        "hand edits — merging would overwrite them, so reject or edit first.",
        "- Repos that drop their root `project.yaml` are not deleted from this repo.",
        "- Slugs match `scripts/collect_repos.py`, so files land beside the "
        "auto-collected `github.yaml`.",
        "",
        f"Source: `{org}` org scan by `lab-dashboard` `scripts/sync_internal.py`.",
        "",
        "🤖 Generated with [Claude Code](https://claude.com/claude-code)",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Sync root project.yaml files into nyuolab-internal via a PR")
    parser.add_argument("--org", default="nyuolab",
                        help="GitHub org to scan (default: nyuolab)")
    parser.add_argument("--internal-repo", default="nyuolab/nyuolab-internal",
                        help="Repo the sync PR targets (default: nyuolab/nyuolab-internal)")
    parser.add_argument("--branch", default="sync/project-yaml",
                        help="Branch the sync lands on (default: sync/project-yaml)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Report what would be PR'd; write nothing")
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("INTERNAL_SYNC_TOKEN")
    if not token:
        raise SystemExit("Set GITHUB_TOKEN (read the org's repos, push a branch to the internal repo).")

    internal = args.internal_repo
    default = gh_api(f"{API}/repos/{internal}", token).get("default_branch") or "main"

    # While a sync PR is open, new changes should join it — so compare against
    # the branch, not main, in that case.
    open_pr = find_open_pr(internal, args.branch, token)
    tree_ref = args.branch if open_pr else default
    tree = load_tree(internal, tree_ref, token)
    log(f"internal repo: {internal} (default {default}, comparing against {tree_ref})")

    repos = list_owner_repos(args.org, token, include_private=True)
    log(f"scanning {len(repos)} repos under {args.org} for root project.yaml ...")

    changes: list[dict] = []
    checked = 0
    for full in sorted(r["full_name"] for r in repos):
        raw = fetch_project_yaml_raw(full, token)
        if raw is None:
            continue
        checked += 1
        if not sane_project_yaml(raw, full):
            continue
        slug = resolve_slug(internal, tree_ref, tree, full, full.split("/", 1)[1], token)
        path = f"projects/{slug}/project.yaml"
        if tree.get(path) == blob_sha(raw):
            log(f"in sync: {path} ({full})")
            continue
        status = "update" if path in tree else "new"
        changes.append({"path": path, "repo": full, "raw": raw,
                        "old_sha": tree.get(path), "status": status})
        log(f"{'would ' if args.dry_run else ''}{status}: {path} <- {full}")

    if not changes:
        log(f"nothing to do; {checked} project.yaml file(s) found, all in sync.")
        return 0

    if args.dry_run:
        log(f"dry run: {len(changes)} file(s) would land on {internal} branch "
            f"{args.branch} as one PR (no writes made).")
        return 0

    if not open_pr:
        head = gh_api(f"{API}/repos/{internal}/git/ref/heads/{default}", token)["object"]["sha"]
        ensure_branch(internal, args.branch, head, token)
    for change in changes:
        put_file(internal, args.branch, change, token)
        log(f"pushed {change['status']}: {change['path']}")

    if open_pr:
        log(f"updated existing PR #{open_pr['number']}: {open_pr['html_url']}")
    else:
        n = len(changes)
        pr = gh_api(f"{API}/repos/{internal}/pulls", token, "POST", {
            "title": f"Sync project.yaml from {args.org} repos ({n} file{'s' if n > 1 else ''})",
            "body": pr_body(args.org, changes),
            "head": args.branch,
            "base": default,
        })
        log(f"opened PR #{pr['number']}: {pr['html_url']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
