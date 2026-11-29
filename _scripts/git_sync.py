"""Safe git pull-rebase-push & workflow re-trigger helper for parallel clgprt workers."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

log = logging.getLogger("clgprt.git")

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run(cmd: list[str]) -> tuple[int, str]:
    res = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True)
    return res.returncode, (res.stdout + "\n" + res.stderr).strip()


def commit_and_push(message: str, paths_to_add: list[Path] | None = None, max_retries: int = 5) -> bool:
    token = os.environ.get("GH_PAT", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "NexusPrime1112/clgprt").strip()

    _run(["git", "config", "user.name", "NexusPrime1112"])
    _run(["git", "config", "user.email", "NexusPrime1112@users.noreply.github.com"])

    if paths_to_add:
        for p in paths_to_add:
            _run(["git", "add", str(p)])
    else:
        _run(["git", "add", "-A"])

    rc, out = _run(["git", "commit", "-m", message])
    if rc != 0 and "nothing to commit" in out.lower():
        return True

    remote = f"https://x-access-token:{token}@github.com/{repo}.git" if token else "origin"

    for attempt in range(1, max_retries + 1):
        _run(["git", "pull", "--rebase", remote, "main"])
        rc_p, out_p = _run(["git", "push", remote, "main"])
        if rc_p == 0:
            log.info("Pushed: %s", message)
            return True
        log.warning("Push attempt %s/%s failed: %s", attempt, max_retries, out_p[:200])
        time.sleep(2 * attempt)
    return False


def trigger_next_cycle(workflow_file: str) -> bool:
    token = os.environ.get("GH_PAT", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "NexusPrime1112/clgprt").strip()
    if not token:
        log.warning("No GH_PAT; cannot trigger next cycle for %s", workflow_file)
        return False

    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow_file}/dispatches"
    req = urllib.request.Request(
        url,
        data=json.dumps({"ref": "main"}).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "NexusClgPrt/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            log.info("Triggered next cycle for %s (HTTP %s)", workflow_file, resp.status)
            return resp.status in (200, 204)
    except urllib.error.HTTPError as exc:
        log.warning("Failed to trigger %s: HTTP %s", workflow_file, exc.code)
        return False
