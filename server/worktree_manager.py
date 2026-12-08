"""Manage isolated Git worktrees for concurrent Codex write workers."""

from __future__ import annotations

import json
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


def _run_git(cwd: str, args: List[str], timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", cwd, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", value.strip()).strip("-._").lower()
    return slug[:40] or "task"


def _registry_path(data_dir: str) -> Path:
    return Path(data_dir).expanduser().resolve() / "worktrees.json"


def _load_registry(reg_path: Path) -> Dict[str, Dict[str, Any]]:
    if not reg_path.exists():
        return {}
    try:
        data = json.loads(reg_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_registry(reg_path: Path, data: Dict[str, Dict[str, Any]]) -> None:
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = reg_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(reg_path)


def create_worktree(
    repo_dir: str,
    data_dir: str,
    label: Optional[str] = None,
    base_ref: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a dedicated Git worktree and branch for an isolated worker."""
    resolved_dir = str(Path(repo_dir).expanduser().resolve())
    probe = _run_git(resolved_dir, ["rev-parse", "--show-toplevel"])
    if probe.returncode != 0:
        raise RuntimeError(
            f"Directory '{resolved_dir}' is not inside a Git repository: {probe.stderr.strip()}"
        )
    repo_root = probe.stdout.strip()

    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    millis = int((time.time() % 1) * 1000)
    slug = _slugify(label or "worker")
    unique_id = f"{ts}-{millis:03d}-{slug}"
    branch = f"codex-worker/{unique_id}"

    base_dir = Path(data_dir).expanduser().resolve() / "worktrees"
    base_dir.mkdir(parents=True, exist_ok=True)
    wt_path = str(base_dir / unique_id)

    cmd = ["worktree", "add", "-b", branch, wt_path]
    if base_ref:
        cmd.append(base_ref)
    res = _run_git(repo_root, cmd)
    if res.returncode != 0:
        raise RuntimeError(
            f"Failed to create git worktree at '{wt_path}': {res.stderr.strip() or res.stdout.strip()}"
        )

    entry = {
        "worktree_path": wt_path,
        "repo_root": repo_root,
        "branch": branch,
        "base_ref": base_ref or "HEAD",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    reg_path = _registry_path(data_dir)
    registry = _load_registry(reg_path)
    registry[wt_path] = entry
    _save_registry(reg_path, registry)
    return entry


def get_worktree_summary(worktree_path: str) -> Dict[str, Any]:
    """Return branch, short status, and diff stat for a worktree directory."""
    wt = Path(worktree_path).expanduser().resolve()
    if not wt.exists():
        return {"exists": False, "worktree_path": str(wt)}

    branch_res = _run_git(str(wt), ["branch", "--show-current"])
    status_res = _run_git(str(wt), ["status", "--short"])
    diff_res = _run_git(str(wt), ["diff", "--stat"])
    return {
        "exists": True,
        "worktree_path": str(wt),
        "branch": branch_res.stdout.strip() if branch_res.returncode == 0 else None,
        "status_short": status_res.stdout.strip() if status_res.returncode == 0 else "",
        "diff_stat": diff_res.stdout.strip() if diff_res.returncode == 0 else "",
    }


def cleanup_worktree(
    worktree_path: str,
    data_dir: str,
    delete_branch: bool = False,
    force: bool = False,
) -> Dict[str, Any]:
    """Remove a managed Git worktree and optionally delete its branch."""
    wt_resolved = str(Path(worktree_path).expanduser().resolve())
    reg_path = _registry_path(data_dir)
    registry = _load_registry(reg_path)
    entry = registry.get(wt_resolved)

    repo_root: Optional[str] = entry.get("repo_root") if entry else None
    branch: Optional[str] = entry.get("branch") if entry else None

    if not repo_root and Path(wt_resolved).exists():
        top = _run_git(wt_resolved, ["rev-parse", "--show-toplevel"])
        if top.returncode == 0:
            # git-common-dir gives the main repo .git directory
            common = _run_git(wt_resolved, ["rev-parse", "--git-common-dir"])
            if common.returncode == 0:
                common_path = Path(common.stdout.strip())
                if not common_path.is_absolute():
                    common_path = (Path(wt_resolved) / common_path).resolve()
                repo_root = str(common_path.parent)
        if not branch:
            br = _run_git(wt_resolved, ["branch", "--show-current"])
            if br.returncode == 0:
                branch = br.stdout.strip() or None

    if not repo_root:
        raise RuntimeError(
            f"Cannot determine parent repository for worktree '{wt_resolved}'."
        )

    remove_args = ["worktree", "remove"]
    if force:
        remove_args.append("--force")
    remove_args.append(wt_resolved)
    rem_res = _run_git(repo_root, remove_args)
    if rem_res.returncode != 0:
        raise RuntimeError(
            f"git worktree remove failed: {rem_res.stderr.strip() or rem_res.stdout.strip()}"
        )

    branch_deleted = False
    branch_delete_error: Optional[str] = None
    if delete_branch and branch:
        flag = "-D" if force else "-d"
        br_res = _run_git(repo_root, ["branch", flag, branch])
        if br_res.returncode == 0:
            branch_deleted = True
        else:
            branch_delete_error = br_res.stderr.strip() or br_res.stdout.strip()

    if wt_resolved in registry:
        del registry[wt_resolved]
        _save_registry(reg_path, registry)

    return {
        "removed": True,
        "worktree_path": wt_resolved,
        "repo_root": repo_root,
        "branch": branch,
        "branch_deleted": branch_deleted,
        "branch_delete_error": branch_delete_error,
    }
