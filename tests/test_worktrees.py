"""Unit tests for per-worker git worktree isolation."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agy_dsh_bridge.worktrees import (
    cleanup_swarm_worktrees,
    create_swarm_worktrees,
    git_repo_root,
    inspect_worktree_diff,
)


class WorktreeTests(unittest.TestCase):
    def _git(self, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
        )

    def _init_repo(self, repo: Path) -> None:
        repo.mkdir(parents=True, exist_ok=True)
        proc = self._git(repo, "init")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._git(repo, "config", "user.name", "Test User").returncode, 0)
        self.assertEqual(
            self._git(repo, "config", "user.email", "test@example.com").returncode, 0
        )
        (repo / "README.md").write_text("initial content\n", encoding="utf-8")
        proc = self._git(repo, "add", "README.md")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self._git(repo, "commit", "-m", "initial commit")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_worktree_lifecycle_diff_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            self._init_repo(repo)
            self.assertEqual(git_repo_root(repo), repo.resolve())

            worktrees_root = tmp_path / "worktrees"
            swarm_id = "swarm-unit-test"
            created = create_swarm_worktrees(
                repo,
                swarm_id,
                ["alpha", "beta"],
                worktrees_root=worktrees_root,
            )
            self.assertEqual(set(created), {"alpha", "beta"})
            for info in created.values():
                self.assertTrue(info.path.is_dir())
                self.assertIn(swarm_id, info.branch)

            # Modify a tracked file inside the first worker's worktree.
            wt_alpha = created["alpha"]
            (wt_alpha.path / "README.md").write_text(
                "changed in worktree alpha\n", encoding="utf-8"
            )

            # Main repository working tree stays clean.
            main_status = self._git(repo, "status", "--porcelain")
            self.assertEqual(main_status.returncode, 0, main_status.stderr)
            self.assertEqual(main_status.stdout.strip(), "")
            self.assertEqual(
                (repo / "README.md").read_text(encoding="utf-8"),
                "initial content\n",
            )

            diff = inspect_worktree_diff(wt_alpha.path)
            self.assertTrue(diff["has_changes"])
            self.assertEqual(diff["branch"], wt_alpha.branch)
            self.assertTrue(
                any("README.md" in line for line in diff["changed_files"]),
                diff["changed_files"],
            )
            self.assertIn("README.md", diff["diff_stat"])

            # The untouched worktree reports no changes.
            self.assertFalse(inspect_worktree_diff(created["beta"].path)["has_changes"])

            summary = cleanup_swarm_worktrees(
                repo,
                swarm_id,
                worktrees_root=worktrees_root,
                delete_branches=True,
            )
            self.assertEqual(summary["errors"], [])
            self.assertEqual(
                set(summary["removed"]),
                {str(info.path) for info in created.values()},
            )
            self.assertEqual(
                set(summary["branches_deleted"]),
                {info.branch for info in created.values()},
            )
            for info in created.values():
                self.assertFalse(info.path.exists())

            remaining_branches = self._git(
                repo, "branch", "--list", f"dsh/{swarm_id}/*"
            )
            self.assertEqual(remaining_branches.returncode, 0, remaining_branches.stderr)
            self.assertEqual(remaining_branches.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
