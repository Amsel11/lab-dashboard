#!/usr/bin/env python3
"""Local-only demo: build the dashboard from test/ and serve it on localhost.

Everything this touches is gitignored, so a demo run can never dirty the
published board or leak private project data:

    test/           <- input project.yaml files (gitignored, never pushed)
    _site/          <- generated demo site (gitignored)

The tracked data/projects.json and the live GitHub Pages site are never
written to. The server binds to 127.0.0.1, so it is reachable from this
machine only — not from the local network.

Layout expected in test/ (one folder per project, mirroring real repos):

    test/
      proj-sepsis/project.yaml
      proj-healthllm/project.yaml

Usage:
    python scripts/demo.py                # build + serve on http://127.0.0.1:8000
    python scripts/demo.py --port 9000
    python scripts/demo.py --build-only   # just rebuild _site/, don't serve

Dependencies: Python standard library + pyyaml.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
TEST_DIR = REPO_ROOT / "test"
SITE_DIR = REPO_ROOT / "_site"
DASHBOARD_DIR = REPO_ROOT / "dashboard"

# Loopback only. Deliberately NOT 0.0.0.0 — that would expose the demo to
# anyone on the same network.
HOST = "127.0.0.1"


def log(msg: str) -> None:
    print(f"[demo] {msg}", file=sys.stderr)


def build() -> int:
    """Rebuild _site/ from test/. Returns the number of projects found."""
    if not TEST_DIR.is_dir():
        raise SystemExit(
            f"No test/ folder at {TEST_DIR}.\n"
            "Create it and add one folder per project, each with a project.yaml:\n"
            "    test/proj-example/project.yaml"
        )

    projects = sorted(p for p in TEST_DIR.iterdir() if (p / "project.yaml").is_file())
    if not projects:
        raise SystemExit(f"No project.yaml files found under {TEST_DIR}/*/project.yaml")

    data_out = SITE_DIR / "data" / "projects.json"
    data_out.parent.mkdir(parents=True, exist_ok=True)

    # Reuse the real puller in local mode, but redirect its output into _site/
    # so the tracked data/projects.json is never modified.
    subprocess.run(
        [sys.executable, str(SCRIPT_DIR / "pull.py"),
         "--local", str(TEST_DIR), "--out", str(data_out)],
        check=True,
    )

    # Copy the real dashboard files — the demo runs the exact same frontend.
    shutil.copytree(DASHBOARD_DIR, SITE_DIR, dirs_exist_ok=True)
    log(f"built {SITE_DIR} from {len(projects)} project folder(s) in test/")
    return len(projects)


def serve(port: int) -> None:
    handler = partial(SimpleHTTPRequestHandler, directory=str(SITE_DIR))
    with ThreadingHTTPServer((HOST, port), handler) as httpd:
        log(f"serving demo at http://{HOST}:{port}  (localhost only — Ctrl-C to stop)")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            log("stopped.")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Build and serve the dashboard demo locally")
    parser.add_argument("--port", type=int, default=8000, help="Port to serve on (default 8000)")
    parser.add_argument("--build-only", action="store_true", help="Rebuild _site/ without serving")
    args = parser.parse_args(argv)

    build()
    if args.build_only:
        return 0
    serve(args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
