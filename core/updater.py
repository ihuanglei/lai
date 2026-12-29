"""Self-update helper (`./lai.sh update` and `/update`) backed by Git fast-forward pulls."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from core import get_version
from core.workspace import PROJECT_ROOT


def _run_git(args: list[str], repo_dir: Path = PROJECT_ROOT, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return subprocess.CompletedProcess(
            args=["git", *args],
            returncode=124,
            stdout="",
            stderr=str(exc) or exc.__class__.__name__,
        )


def get_repo_info(repo_dir: Path = PROJECT_ROOT) -> dict[str, Any]:
    """Inspect local version and Git repository state (safe even when not a Git repo)."""
    version = get_version(repo_dir)
    if not shutil.which("git") or not (repo_dir / ".git").exists():
        return {
            "version": version,
            "is_git": False,
            "branch": "",
            "commit": "",
            "remote_url": "",
            "dirty": False,
        }

    branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo_dir).stdout.strip()
    commit = _run_git(["rev-parse", "--short", "HEAD"], repo_dir).stdout.strip()
    remote_url = _run_git(["remote", "get-url", "origin"], repo_dir).stdout.strip()
    status_out = _run_git(["status", "--porcelain"], repo_dir).stdout.strip()
    return {
        "version": version,
        "is_git": True,
        "branch": branch,
        "commit": commit,
        "remote_url": remote_url,
        "dirty": bool(status_out),
    }


def _resolve_upstream(repo_dir: Path, branch: str) -> str:
    up = _run_git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], repo_dir)
    if up.returncode == 0 and up.stdout.strip():
        return up.stdout.strip()
    if branch and branch != "HEAD":
        candidate = f"origin/{branch}"
        chk = _run_git(["rev-parse", "--verify", candidate], repo_dir)
        if chk.returncode == 0:
            return candidate
    return ""


def check_for_updates(repo_dir: Path = PROJECT_ROOT) -> dict[str, Any]:
    """Fetch remote refs and report whether newer commits/versions are available."""
    info = get_repo_info(repo_dir)
    if not info["is_git"]:
        return {**info, "status": "no_git"}
    if not info["remote_url"]:
        return {**info, "status": "no_remote"}

    fetch = _run_git(["fetch", "--tags", "origin"], repo_dir, timeout=45)
    if fetch.returncode != 0:
        err = (fetch.stderr or fetch.stdout or "git fetch failed").strip()
        return {**info, "status": "error", "error": err}

    upstream = _resolve_upstream(repo_dir, info["branch"])
    if not upstream:
        return {**info, "status": "no_upstream"}

    log_proc = _run_git(["log", "--oneline", f"HEAD..{upstream}"], repo_dir)
    commits = [ln.strip() for ln in log_proc.stdout.splitlines() if ln.strip()]
    if not commits:
        return {
            **info,
            "status": "up_to_date",
            "upstream": upstream,
            "remote_version": info["version"],
            "commits": [],
            "deps_changed": False,
            "remote_changed": False,
        }

    remote_version = get_version(repo_dir, ref=upstream) or info["version"]

    diff_proc = _run_git(["diff", "--name-only", f"HEAD..{upstream}"], repo_dir)
    changed_files = [ln.strip() for ln in diff_proc.stdout.splitlines() if ln.strip()]
    deps_changed = "requirements.txt" in changed_files
    remote_changed = any(f == "config.py" or f.startswith("remote/") for f in changed_files)

    return {
        **info,
        "status": "update_available",
        "upstream": upstream,
        "remote_version": remote_version,
        "commits": commits,
        "deps_changed": deps_changed,
        "remote_changed": remote_changed,
    }


def apply_update(repo_dir: Path = PROJECT_ROOT) -> dict[str, Any]:
    """Apply available Git fast-forward updates and refresh `.venv` dependencies if needed."""
    check = check_for_updates(repo_dir)
    if check["status"] != "update_available":
        return check

    if check["dirty"]:
        return {**check, "status": "dirty"}

    old_version = check["version"]
    upstream = check["upstream"]
    pull = _run_git(["merge", "--ff-only", upstream], repo_dir, timeout=60)
    if pull.returncode != 0:
        err = (pull.stderr or pull.stdout or f"git merge --ff-only {upstream} failed").strip()
        return {**check, "status": "error", "error": err}

    new_version = get_version(repo_dir)
    new_commit = _run_git(["rev-parse", "--short", "HEAD"], repo_dir).stdout.strip()

    deps_updated = False
    deps_error = ""
    if check.get("deps_changed"):
        pip_bin = repo_dir / ".venv" / "bin" / "pip"
        if not pip_bin.is_file():
            pip_bin = repo_dir / ".venv" / "Scripts" / "pip.exe"
        req_file = repo_dir / "requirements.txt"
        if pip_bin.is_file() and req_file.is_file():
            try:
                proc = subprocess.run(
                    [str(pip_bin), "install", "-q", "-r", str(req_file)],
                    cwd=str(repo_dir),
                    capture_output=True,
                    text=True,
                    timeout=180,
                    check=False,
                )
                if proc.returncode == 0:
                    deps_updated = True
                else:
                    deps_error = (proc.stderr or proc.stdout).strip()
            except (subprocess.TimeoutExpired, OSError) as exc:
                deps_error = str(exc) or exc.__class__.__name__

    return {
        **check,
        "status": "updated",
        "old_version": old_version,
        "new_version": new_version,
        "commit": new_commit,
        "deps_updated": deps_updated,
        "deps_error": deps_error,
    }


def _cli_main() -> int:
    parser = argparse.ArgumentParser(prog="lai update", description="Check or apply LAI updates via Git")
    parser.add_argument("--check", action="store_true", help="Check for updates without modifying local files")
    parser.add_argument("--version", action="store_true", help="Print current LAI version and exit")
    args = parser.parse_args()

    if args.version:
        info = get_repo_info()
        suffix = f" ({info['commit']})" if info["commit"] else ""
        print(f"LAI v{info['version']}{suffix}")
        return 0

    print(f"[lai] Current version: v{get_version()}")
    res = check_for_updates() if args.check else apply_update()
    status = res["status"]

    if status == "no_git":
        print("[lai] Not a Git repository yet. Initialize and connect a remote first:")
        print("      git init && git remote add origin <repo-url>")
        return 1
    if status == "no_remote":
        print("[lai] No Git `origin` remote configured. Add one first:")
        print("      git remote add origin <repo-url>")
        return 1
    if status == "no_upstream":
        print("[lai] Current branch has no upstream tracking branch. Run: git branch --set-upstream-to=origin/main")
        return 1
    if status == "dirty":
        print("[lai] Local uncommitted changes detected. Commit or stash them before updating.")
        return 1
    if status == "error":
        print(f"[lai] Update failed: {res.get('error', 'unknown error')}", file=sys.stderr)
        return 1
    if status == "up_to_date":
        print(f"[lai] Already up to date (v{res['version']}).")
        return 0
    if status == "update_available":
        print(f"[lai] New version available: v{res['version']} -> v{res['remote_version']} ({len(res['commits'])} commits)")
        for line in res["commits"][:10]:
            print(f"      • {line}")
        print("[lai] Run `./lai.sh update` to apply.")
        return 0
    if status == "updated":
        print(f"[lai] Updated successfully: v{res['old_version']} -> v{res['new_version']} ({res['commit']})")
        for line in res["commits"][:10]:
            print(f"      • {line}")
        if res.get("deps_updated"):
            print("[lai] Updated Python dependencies in .venv.")
        elif res.get("deps_error"):
            print(f"[lai] Warning: failed to update .venv dependencies: {res['deps_error']}", file=sys.stderr)
        if res.get("remote_changed"):
            print("[lai] Remote Colab scripts changed; run `./lai.sh sync` to sync Colab.")
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
