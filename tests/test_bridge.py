"""Unit tests for discovery, telemetry, MCP protocol, timeout guards, and swarm mode."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import textwrap
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agy_dsh_bridge import __version__, mcp_server
from agy_dsh_bridge.discovery import is_pid_alive
from agy_dsh_bridge.telemetry import (
    LiveTracker,
    aggregate_swarm_usage,
    compute_cache_hit_pct,
    reconcile_liveness,
)


class TelemetryTests(unittest.TestCase):
    def test_compute_cache_hit_pct_conventions(self) -> None:
        # Uncached-input convention: total >= input + output + cache_read
        self.assertEqual(compute_cache_hit_pct(1000, 50, 3000, 0, 4050), 75.0)
        # Inclusive-input convention: input already includes cache_read
        self.assertEqual(compute_cache_hit_pct(4000, 120, 3200, 0, 4120), 80.0)
        # Zero-token edge case
        self.assertIsNone(compute_cache_hit_pct(0, 0, 0, 0, 0))

    def test_live_tracker_events_and_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            tracker = LiveTracker(
                cwd=tmp,
                prompt="Run sample task",
                worker_id="w-test-1",
                label="sample",
                mode="agentic",
                logs_dir=logs_dir,
            )
            tracker.set_pid(os.getpid())
            tracker.handle_line(json.dumps({"type": "session", "sessionId": "session-abc"}))
            tracker.handle_line(json.dumps({"type": "status", "phase": "turn_start", "turn": 1}))
            tracker.handle_line(
                json.dumps({"type": "status", "phase": "step_start", "turn": 1, "step": 1})
            )
            time.sleep(0.08)
            tracker.handle_line(
                json.dumps(
                    {
                        "type": "tool_call",
                        "callId": "c1",
                        "tool": "read_file",
                        "input": {"path": "a.py"},
                    }
                )
            )
            tracker.handle_line(
                json.dumps(
                    {
                        "type": "tool_result",
                        "callId": "c1",
                        "status": "completed",
                        "result": "ok",
                    }
                )
            )
            tracker.handle_line(
                json.dumps(
                    {
                        "type": "status",
                        "phase": "step_end",
                        "turn": 1,
                        "step": 1,
                        "usage": {
                            "inputTokens": 2000,
                            "outputTokens": 100,
                            "reasoningTokens": 20,
                            "cacheReadTokens": 1500,
                            "totalTokens": 2100,
                        },
                    }
                )
            )
            tracker.handle_line(json.dumps({"type": "text", "text": "Working..."}))
            tracker.handle_line(
                json.dumps(
                    {
                        "type": "final",
                        "sessionId": "session-abc",
                        "reason": {"kind": "completed"},
                        "text": "DONE",
                    }
                )
            )
            result = tracker.finish(0)

            self.assertEqual(result["state"], "completed")
            self.assertFalse(result["is_error"])
            self.assertEqual(result["session_id"], "session-abc")
            self.assertEqual(result["answer"], "DONE")
            snap = result["snapshot"]
            self.assertEqual(snap["bridge_pid"], os.getpid())
            self.assertEqual(snap["usage"]["cache_hit_pct"], 75.0)
            self.assertGreater(snap["usage"]["avg_tok_s"], 0.0)
            self.assertTrue((logs_dir / "latest-status.json").is_file())
            self.assertTrue((logs_dir / "latest.log").is_file())
            self.assertTrue((logs_dir / "workers" / "w-test-1.json").is_file())

    def test_reconcile_liveness(self) -> None:
        self.assertTrue(is_pid_alive(os.getpid()))
        self.assertFalse(is_pid_alive(99999999))

        dead = reconcile_liveness({"state": "running", "stalled": True, "bridge_pid": 99999999})
        self.assertEqual(dead["state"], "interrupted")
        self.assertFalse(dead["stalled"])

        alive = reconcile_liveness({"state": "running", "stalled": False, "bridge_pid": os.getpid()})
        self.assertEqual(alive["state"], "running")

    def test_aggregate_swarm_usage(self) -> None:
        snaps = {
            "w1": {
                "active_step_seconds": 2.0,
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 100,
                    "reasoning_tokens": 0,
                    "cache_read_tokens": 800,
                    "cache_write_tokens": 0,
                    "total_tokens": 1100,
                },
            },
            "w2": {
                "active_step_seconds": 3.0,
                "usage": {
                    "input_tokens": 2000,
                    "output_tokens": 150,
                    "reasoning_tokens": 10,
                    "cache_read_tokens": 1600,
                    "cache_write_tokens": 0,
                    "total_tokens": 2150,
                },
            },
        }
        agg = aggregate_swarm_usage(snaps)
        self.assertIsNotNone(agg)
        self.assertEqual(agg["output_tokens"], 250)
        self.assertEqual(agg["total_tokens"], 3250)
        self.assertEqual(agg["cache_hit_pct"], 80.0)
        self.assertEqual(agg["avg_tok_s"], 50.0)


class McpServerTests(unittest.TestCase):
    def _send(self, msg: dict) -> dict:
        buf = io.StringIO()
        with redirect_stdout(buf):
            mcp_server.handle_request(msg)
        line = buf.getvalue().strip().splitlines()[-1]
        return json.loads(line)

    def test_protocol_methods(self) -> None:
        init = self._send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            }
        )
        self.assertEqual(init["result"]["serverInfo"]["name"], "agy-dsh-bridge")
        self.assertEqual(init["result"]["serverInfo"]["version"], __version__)

        ping = self._send({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(ping["result"], {})

        tools_resp = self._send({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertEqual(
            tool_names, {"dsh_run", "dsh_swarm", "dsh_resume", "dsh_status", "dsh_health"}
        )

        health = self._send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "dsh_health", "arguments": {}},
            }
        )
        self.assertIn("content", health["result"])
        info = json.loads(health["result"]["content"][0]["text"])
        self.assertIn("capabilities", info)

        bad_method = self._send({"jsonrpc": "2.0", "id": 5, "method": "no/such"})
        self.assertEqual(bad_method["error"]["code"], -32601)

        bad_args = self._send(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "dsh_health", "arguments": "not-an-object"},
            }
        )
        self.assertEqual(bad_args["error"]["code"], -32602)

        unknown_tool = self._send(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "missing_tool", "arguments": {}},
            }
        )
        self.assertTrue(unknown_tool["result"]["isError"])


class ProcessTimeoutAndSwarmTests(unittest.TestCase):
    def test_total_timeout_kills_grandchild_holding_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake = tmp_path / "hang_grandchild.py"
            fake.write_text(
                textwrap.dedent(
                    """\
                    import json, subprocess, sys, time
                    print(json.dumps({"type": "session", "sessionId": "session-hang"}), flush=True)
                    # Spawn a grandchild that inherits stdout and sleeps 30s.
                    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
                    time.sleep(30)
                    """
                ),
                encoding="utf-8",
            )
            logs_dir = tmp_path / "logs"
            start = time.monotonic()
            with mock.patch.dict(os.environ, {"DSH_CMD": str(fake)}):
                res = mcp_server.run_dsh_worker(
                    prompt="hang test",
                    cwd=tmp,
                    timeout_seconds=1.5,
                    logs_dir=logs_dir,
                )
            elapsed = time.monotonic() - start
            self.assertEqual(res["state"], "timeout")
            self.assertTrue(res["timed_out"])
            self.assertLess(elapsed, 10.0)

    def test_idle_timeout_aborts_stalled_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake = tmp_path / "idle_hang.py"
            fake.write_text(
                textwrap.dedent(
                    """\
                    import json, time
                    print(json.dumps({"type": "session", "sessionId": "session-idle"}), flush=True)
                    time.sleep(30)
                    """
                ),
                encoding="utf-8",
            )
            logs_dir = tmp_path / "logs"
            start = time.monotonic()
            with mock.patch.dict(os.environ, {"DSH_CMD": str(fake)}):
                res = mcp_server.run_dsh_worker(
                    prompt="idle test",
                    cwd=tmp,
                    timeout_seconds=15,
                    idle_timeout_seconds=1.5,
                    logs_dir=logs_dir,
                )
            elapsed = time.monotonic() - start
            self.assertEqual(res["state"], "timeout")
            self.assertTrue(res["idle_timed_out"])
            self.assertLess(elapsed, 10.0)

    def test_swarm_parallel_aggregation_and_shared_cwd_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake = tmp_path / "mock_dsh.py"
            fake.write_text(
                textwrap.dedent(
                    """\
                    import json, sys, time
                    prompt = sys.stdin.read().strip()
                    sid = "session-" + str(abs(hash(prompt)) % 100000)
                    print(json.dumps({"type": "session", "sessionId": sid}), flush=True)
                    print(json.dumps({"type": "status", "phase": "step_start", "turn": 1, "step": 1}), flush=True)
                    time.sleep(0.1)
                    print(json.dumps({
                        "type": "status", "phase": "step_end", "turn": 1, "step": 1,
                        "usage": {"inputTokens": 500, "outputTokens": 50, "cacheReadTokens": 400, "totalTokens": 550}
                    }), flush=True)
                    print(json.dumps({"type": "final", "sessionId": sid, "reason": {"kind": "completed"}, "text": "OK:" + prompt[:10]}), flush=True)
                    """
                ),
                encoding="utf-8",
            )
            logs_dir = tmp_path / "logs"
            with mock.patch.dict(os.environ, {"DSH_CMD": str(fake)}):
                report, is_err = mcp_server.run_dsh_swarm(
                    {
                        "cwd": tmp,
                        "mode": "standard",
                        "max_parallel": 2,
                        "tasks": [
                            {"label": "alpha", "prompt": "task alpha"},
                            {"label": "beta", "prompt": "task beta"},
                        ],
                    },
                    logs_dir=logs_dir,
                )
            self.assertFalse(is_err)
            self.assertIn("state: completed", report)
            self.assertIn("succeeded: 2/2", report)
            self.assertIn("WARNING: Multiple writable workers shared cwd", report)
            self.assertIn("cache_read=800", report)


if __name__ == "__main__":
    unittest.main()
