"""Git worktree management for DSH swarms.

Creates, inspects, and cleans up per-worker git worktrees so that parallel
swarm workers can operate on isolated branches without touching each other's
working tree. Uses only the Python standard library.
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_dsh_bridge.discovery import resolve_logs_dir
from agy_dsh_bridge.telemetry import slugify

__all__ = [
    "WorktreeInfo",
    "git_repo_root",
    "create_swarm_worktrees",
    "inspect_worktree_diff",
    "cleanup_swarm_worktrees",
]


@dataclass
class WorktreeInfo:
    """Describes a single git worktree created for a swarm worker."""

    label: str
    branch: str
    path: Path
    base_ref: str


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    """Run ``git`` with the given arguments in ``cwd``."""
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )


def _resolve_worktrees_root(worktrees_root: Path | None) -> Path:
    """Resolve the worktrees root, defaulting to <logs>/worktrees."""
    if worktrees_root is not None:
        root = Path(worktrees_root)
    else:
        root = resolve_logs_dir() / "worktrees"
    return root.expanduser().resolve()


def git_repo_root(cwd: Path) -> Path | None:
    """Return the resolved repository root for ``cwd`` or None if not a repo."""
    try:
        proc = _run_git(["rev-parse", "--show-toplevel"], Path(cwd))
    except (OSError, ValueError):
        return None
    if proc.returncode != 0:
        return None
    out = proc.stdout.strip()
    if not out:
        return None
    return Path(out).resolve()


def _rollback_worktrees(repo_root: Path, created: list[WorktreeInfo]) -> None:
    """Best-effort removal of already-created worktrees and their branches."""
    for info in reversed(created):
        try:
            _run_git(["worktree", "remove", "--force", str(info.path)], repo_root)
        except (OSError, ValueError):
            pass
        try:
            _run_git(["branch", "-D", info.branch], repo_root)
        except (OSError, ValueError):
            pass
    try:
        _run_git(["worktree", "prune"], repo_root)
    except (OSError, ValueError):
        pass


def create_swarm_worktrees(
    repo_root: Path,
    swarm_id: str,
    labels: list[str],
    worktrees_root: Path | None = None,
    base_ref: str = "HEAD",
) -> dict[str, WorktreeInfo]:
    """Create one git worktree per label and return a label -> info mapping.

    On any failure the worktrees created so far are rolled back (best effort)
    and a ``RuntimeError`` is raised.
    """
    repo_root = Path(repo_root).resolve()
    root = _resolve_worktrees_root(worktrees_root)
    swarm_dir = root / swarm_id
    swarm_dir.mkdir(parents=True, exist_ok=True)

    created: list[WorktreeInfo] = []
    result: dict[str, WorktreeInfo] = {}

    try:
        for idx, label in enumerate(labels, start=1):
            slug = slugify(label)
            path = swarm_dir / f"{idx}-{slug}"
            branch = f"dsh/{swarm_id}/{idx}-{slug}"
            proc = _run_git(
                ["worktree", "add", "-b", branch, str(path), base_ref],
                repo_root,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()
                raise RuntimeError(
                    f"git worktree add failed for label {label!r} "
                    f"(branch {branch!r}): {detail}"
                )
            info = WorktreeInfo(
                label=label,
                branch=branch,
                path=path,
                base_ref=base_ref,
            )
            created.append(info)

            key = label
            if key in result:
                key = f"{label}#{idx}"
            result[key] = info
    except BaseException:
        _rollback_worktrees(repo_root, created)
        raise

    return result


def inspect_worktree_diff(
    worktree_path: Path,
    base_ref: str = "HEAD",
) -> dict:
    """Inspect a worktree's branch, working-tree status, and diff stat."""
    wt = Path(worktree_path)

    branch_proc = _run_git(["branch", "--show-current"], wt)
    status_proc = _run_git(["status", "--short"], wt)
    diff_proc = _run_git(["diff", "--stat", base_ref], wt)

    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""
    if status_proc.returncode == 0:
        changed_files = [
            line.rstrip() for line in status_proc.stdout.splitlines() if line.strip()
        ]
    else:
        changed_files = []
    diff_stat = diff_proc.stdout.strip() if diff_proc.returncode == 0 else ""

    return {
        "branch": branch,
        "has_changes": bool(changed_files),
        "changed_files": changed_files,
        "diff_stat": diff_stat,
    }


def cleanup_swarm_worktrees(
    repo_root: Path,
    swarm_id: str,
    worktrees_root: Path | None = None,
    delete_branches: bool = False,
) -> dict:
    """Remove every worktree under ``<worktrees_root>/<swarm_id>``.

    Optionally deletes the associated ``dsh/<swarm_id>/*`` branches. Returns a
    summary dict with ``swarm_id``, ``removed``, ``branches_deleted``, and
    ``errors``.
    """
    repo_root = Path(repo_root).resolve()
    root = _resolve_worktrees_root(worktrees_root)
    swarm_dir = root / swarm_id

    removed: list[str] = []
    branches_deleted: list[str] = []
    errors: list[str] = []

    if swarm_dir.exists():
        for entry in sorted(swarm_dir.iterdir()):
            if not entry.is_dir():
                continue
            try:
                proc = _run_git(
                    ["worktree", "remove", "--force", str(entry)], repo_root
                )
            except (OSError, ValueError) as exc:
                errors.append(f"remove {entry}: {exc}")
                continue
            if proc.returncode == 0:
                removed.append(str(entry))
            else:
                detail = (proc.stderr or proc.stdout or "").strip()
                errors.append(f"remove {entry}: {detail}")

    try:
        prune_proc = _run_git(["worktree", "prune"], repo_root)
        if prune_proc.returncode != 0:
            detail = (prune_proc.stderr or prune_proc.stdout or "").strip()
            errors.append(f"prune: {detail}")
    except (OSError, ValueError) as exc:
        errors.append(f"prune: {exc}")

    if delete_branches:
        try:
            list_proc = _run_git(
                ["branch", "--list", f"dsh/{swarm_id}/*"], repo_root
            )
        except (OSError, ValueError) as exc:
            errors.append(f"branch --list: {exc}")
            list_proc = None
        if list_proc is not None:
            if list_proc.returncode == 0:
                for raw in list_proc.stdout.splitlines():
                    name = raw.strip().lstrip("*").strip()
                    if not name:
                        continue
                    del_proc = _run_git(["branch", "-D", name], repo_root)
                    if del_proc.returncode == 0:
                        branches_deleted.append(name)
                    else:
                        detail = (del_proc.stderr or del_proc.stdout or "").strip()
                        errors.append(f"branch -D {name}: {detail}")
            else:
                detail = (list_proc.stderr or list_proc.stdout or "").strip()
                errors.append(f"branch --list: {detail}")

    try:
        if swarm_dir.exists() and not any(swarm_dir.iterdir()):
            swarm_dir.rmdir()
    except OSError as exc:
        errors.append(f"rmdir {swarm_dir}: {exc}")

    return {
        "swarm_id": swarm_id,
        "removed": removed,
        "branches_deleted": branches_deleted,
        "errors": errors,
    }
