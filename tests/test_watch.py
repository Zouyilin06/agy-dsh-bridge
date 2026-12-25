"""Unit tests for the multi-worker live terminal dashboard."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agy_dsh_bridge import watch


class WatchTests(unittest.TestCase):
    def test_cache_bar(self) -> None:
        self.assertEqual(watch.cache_bar(None), "[no data]")
        self.assertEqual(watch.cache_bar(50.0, width=10), "[#####-----] 50.0%")
        self.assertEqual(watch.cache_bar(100.0, width=4), "[####] 100.0%")

    def test_render_empty_and_once_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp) / "empty"
            out = watch.render(logs_dir)
            self.assertIn("Waiting for first /dsh", out)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = watch.main(["--once", "--logs-dir", str(logs_dir)])
            self.assertEqual(rc, 0)
            self.assertIn("Waiting for first /dsh", buf.getvalue())

    def test_render_single_stalled_and_interrupted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            stalled = {
                "state": "running",
                "mode": "agentic",
                "bridge_pid": os.getpid(),
                "session_id": "session-s1",
                "cwd": tmp,
                "prompt_preview": "Long task",
                "elapsed_s": 120.0,
                "idle_s": 60.0,
                "turn": 1,
                "step": 2,
                "steps_completed": 1,
                "tool_call_count": 3,
                "tool_error_count": 0,
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 200,
                    "reasoning_tokens": 0,
                    "cache_read_tokens": 800,
                    "cache_write_tokens": 0,
                    "total_tokens": 1200,
                    "cache_hit_pct": 80.0,
                    "last_step_tok_s": 40.0,
                    "avg_tok_s": 40.0,
                },
            }
            (logs_dir / "latest-status.json").write_text(json.dumps(stalled), encoding="utf-8")
            rendered = watch.render(logs_dir)
            self.assertIn("STALLED!", rendered)
            self.assertIn("80.0%", rendered)

            interrupted = dict(stalled, bridge_pid=99999999)
            (logs_dir / "latest-status.json").write_text(json.dumps(interrupted), encoding="utf-8")
            rendered_dead = watch.render(logs_dir)
            self.assertIn("INTERRUPTED", rendered_dead)

    def test_render_multi_worker_swarm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            swarms_dir = logs_dir / "swarms"
            swarms_dir.mkdir(parents=True)
            swarm = {
                "swarm_id": "swarm-unit-1",
                "state": "running",
                "mode": "agentic",
                "bridge_pid": os.getpid(),
                "elapsed_s": 12.5,
                "max_parallel": 2,
                "total_workers": 2,
                "counts": {"running": 1, "completed": 1, "starting": 0, "failed": 0, "timeout": 0},
                "usage": {
                    "input_tokens": 4000,
                    "output_tokens": 250,
                    "cache_hit_pct": 75.0,
                    "effective_swarm_tok_s": 20.0,
                },
                "workers": {
                    "w1": {
                        "label": "backend",
                        "state": "completed",
                        "elapsed_s": 10.0,
                        "idle_s": 1.0,
                        "steps_completed": 2,
                        "tool_call_count": 3,
                        "usage": {"total_tokens": 2100, "cache_hit_pct": 80.0, "avg_tok_s": 30.0},
                    },
                    "w2": {
                        "label": "frontend",
                        "state": "running",
                        "elapsed_s": 12.5,
                        "idle_s": 50.0,
                        "steps_completed": 1,
                        "tool_call_count": 2,
                        "active_tool": "write_file",
                        "usage": {"total_tokens": 2150, "cache_hit_pct": 70.0, "avg_tok_s": 25.0},
                    },
                },
            }
            (swarms_dir / "swarm-unit-1.json").write_text(json.dumps(swarm), encoding="utf-8")
            rendered = watch.render(logs_dir)
            self.assertIn("swarm-unit-1", rendered)
            self.assertIn("backend", rendered)
            self.assertIn("frontend", rendered)
            self.assertIn("STALLED!", rendered)
            self.assertIn("Swarm Speed: 20.0 out tok/s", rendered)


if __name__ == "__main__":
    unittest.main()
