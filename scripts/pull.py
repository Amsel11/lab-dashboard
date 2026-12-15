#!/usr/bin/env python3
"""Pull model: scan an owner's repos for project.yaml and rebuild projects.json.

Run by the dashboard's OWN GitHub Action (and locally for testing). A project
repo needs nothing but a root `project.yaml` — no workflow, no secret. The
dashboard does all the work with a single token.

Discovery (config/sources.yaml):
  - explicit `repos:` list wins if set;
  - otherwise every repo under `owner:` is scanned, and any that has a root
    project.yaml is included (optionally filtered by `repo_prefix`).

Every pulled record gets `last_activity` — the repo's `pushed_at` from the
GitHub API (local mode: the newest mtime in the project folder). The dashboard
sorts cards by it and flags projects with no push for 6+ months as stale.

Modes:
  python scripts/pull.py                  # API mode (needs $GITHUB_TOKEN)
  python scripts/pull.py --local ../..    # scan sibling folders on disk (no token)

`--out` redirects the board somewhere other than the tracked data/projects.json
— used by scripts/demo.py so a local demo can never dirty the published board.

Dependencies: Python standard library + pyyaml.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import yaml

import aggregate  # reuse normalize() / save_projects() / DEFAULT_DATA

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
CONFIG_PATH = REPO_ROOT / "config" / "sources.yaml"
API = "https://api.github.com"


def log(msg: str) -> None:
    print(f"[pull] {msg}", file=sys.stderr)


def load_config() -> dict:
    if not CONFIG_PATH.is_file():
        return {}
    return yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}


# ---------------------------------------------------------------------------
# GitHub API helpers
# ---------------------------------------------------------------------------
def gh_get_json(url: str, token: str):
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "lab-dashboard-pull",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def authenticated_login(token: str) -> str | None:
    try:
        return gh_get_json(f"{API}/user", token).get("login")
    except urllib.error.HTTPError as exc:
        log(f"could not resolve token user ({exc.code}); assuming org/user listing.")
        return None


def list_owner_repos(owner: str, token: str, include_private: bool) -> list[dict]:
    """Return [{'full_name': 'owner/name', 'pushed_at': iso}, ...] under `owner`."""
    login = authenticated_login(token)
    if login and owner.lower() == login.lower():
        base = f"{API}/user/repos?per_page=100&affiliation=owner"
    else:
        base = f"{API}/orgs/{owner}/repos?per_page=100"

    repos: list[dict] = []
    page = 1
    while True:
        url = f"{base}&page={page}"
        try:
            data = gh_get_json(url, token)
        except urllib.error.HTTPError as exc:
            # Not an org? Fall back to the public user-repos endpoint.
            if base.startswith(f"{API}/orgs/") and exc.code == 404:
                base = f"{API}/users/{owner}/repos?per_page=100"
                page = 1
                continue
            raise
        if not data:
            break
        for r in data:
            if r.get("private") and not include_private:
                continue
            repos.append({"full_name": r["full_name"], "pushed_at": r.get("pushed_at") or ""})
        if len(data) < 100:
            break
        page += 1
    return repos


def repo_pushed_at(full_name: str, token: str) -> str:
    """Last-push timestamp for one repo (used when `repos:` is an explicit list)."""
    try:
        return gh_get_json(f"{API}/repos/{full_name}", token).get("pushed_at") or ""
    except (urllib.error.HTTPError, urllib.error.URLError) as exc:
        log(f"could not fetch last-push for {full_name} ({exc}); leaving empty.")
        return ""


def fetch_project_yaml(full_name: str, token: str) -> str | None:
    """Return the text of project.yaml from a repo's default branch, or None."""
    url = f"{API}/repos/{full_name}/contents/project.yaml"
    try:
        data = gh_get_json(url, token)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    if data.get("encoding") == "base64":
        return base64.b64decode(data.get("content", "")).decode("utf-8")
    return data.get("content", "")


# ---------------------------------------------------------------------------
# Build projects from YAML text
# ---------------------------------------------------------------------------
def record_from_yaml(text: str, repo_full: str, now: datetime) -> dict | None:
    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        log(f"skip {repo_full}: invalid yaml ({exc})")
        return None
    if not isinstance(raw, dict):
        log(f"skip {repo_full}: project.yaml is not a mapping")
        return None
    return aggregate.normalize(raw, repo_full, now)


def collect_via_api(cfg: dict, now: datetime) -> list[dict]:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("DASHBOARD_TOKEN")
    if not token:
        raise SystemExit("Set GITHUB_TOKEN (a PAT with read access to the project repos).")

    explicit = cfg.get("repos") or []
    pushed: dict[str, str] = {}
    if explicit:
        targets = [str(r).strip() for r in explicit if str(r).strip()]
    else:
        owner = cfg.get("owner") or os.environ.get("GITHUB_REPOSITORY_OWNER")
        if not owner:
            raise SystemExit("config 'owner' not set and GITHUB_REPOSITORY_OWNER missing.")
        include_private = bool(cfg.get("include_private", True))
        prefix = (cfg.get("repo_prefix") or "").strip()
        repos = list_owner_repos(owner, token, include_private)
        pushed = {r["full_name"]: r["pushed_at"] for r in repos}
        targets = [
            full for full in pushed
            if not prefix or full.split("/", 1)[1].startswith(prefix)
        ]

    projects: list[dict] = []
    for full in targets:
        text = fetch_project_yaml(full, token)
        if text is None:
            continue
        rec = record_from_yaml(text, full, now)
        if rec:
            rec["last_activity"] = pushed.get(full) or repo_pushed_at(full, token)
            projects.append(rec)
            log(f"pulled {full} (last push {rec['last_activity'] or 'unknown'})")
    return projects


def local_activity(folder: Path) -> str:
    """Approximate 'last push' for a local checkout: the newest mtime among the
    folder and its direct children (a .git directory's mtime moves on commit)."""
    newest = folder.stat().st_mtime
    for child in folder.iterdir():
        try:
            newest = max(newest, child.stat().st_mtime)
        except OSError:
            pass
    return datetime.fromtimestamp(newest, tz=timezone.utc).isoformat(timespec="seconds")


def collect_local(root: Path, cfg: dict, now: datetime) -> list[dict]:
    owner = cfg.get("owner") or "local"
    projects: list[dict] = []
    for child in sorted(p for p in root.iterdir() if p.is_dir()):
        f = child / "project.yaml"
        if not f.is_file():
            continue
        rec = record_from_yaml(f.read_text(encoding="utf-8"), f"{owner}/{child.name}", now)
        if rec:
            rec["last_activity"] = local_activity(child)
            projects.append(rec)
            log(f"pulled (local) {child.name}")
    return projects


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Rebuild projects.json by pulling project.yaml files")
    parser.add_argument("--local", metavar="ROOT",
                        help="Scan sibling folders under ROOT instead of calling the API")
    parser.add_argument("--out", metavar="PATH",
                        help="Write the board here instead of the tracked data/projects.json")
    args = parser.parse_args(argv)

    cfg = load_config()
    now = datetime.now(timezone.utc)
    out_path = Path(args.out) if args.out else aggregate.DEFAULT_DATA

    if args.local:
        projects = collect_local(Path(args.local), cfg, now)
    else:
        projects = collect_via_api(cfg, now)

    projects.sort(key=lambda p: (p.get("name") or "").lower())

    # Safety: don't wipe an existing board if a transient error found nothing.
    if not projects and out_path.is_file():
        existing = aggregate.load_projects(out_path)
        if existing:
            log(f"found 0 projects but {len(existing)} already on the board; keeping existing (not overwriting).")
            return 0

    aggregate.save_projects(out_path, projects)
    log(f"rebuilt {out_path} with {len(projects)} project(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
