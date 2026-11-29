#!/usr/bin/env python3
"""Crea respaldos locales inmutables de los cuatro repositorios Livre."""
from __future__ import annotations

import datetime as dt
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPOS = [ROOT / name for name in ("livre-cloud", "livre-chatbot", "livre-pasajeros", "livre-conductor")]
DATE = dt.datetime.now().strftime("%Y%m%d")
BRANCH = f"backup-before-push-{DATE}"
GIT = r"C:/Program Files/Git/cmd/git.exe"
TAG = f"stable-{DATE}"

def git(repo: Path, *args: str) -> str:
    return subprocess.check_output([GIT, "-C", str(repo), *args], text=True, stderr=subprocess.STDOUT).strip()


def main() -> None:
    report = []
    for repo in REPOS:
        branch_exists = subprocess.run([GIT, "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{BRANCH}"]).returncode == 0
        tag_exists = subprocess.run([GIT, "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/tags/{TAG}"]).returncode == 0
        if not branch_exists:
            git(repo, "branch", BRANCH)
        if not tag_exists:
            git(repo, "tag", "-a", TAG, "-m", f"Livre stable backup {DATE}")
        report.append({"repo": repo.name, "commit": git(repo, "rev-parse", "HEAD"), "branch": BRANCH, "tag": TAG})
    print(report)


if __name__ == "__main__":
    main()
