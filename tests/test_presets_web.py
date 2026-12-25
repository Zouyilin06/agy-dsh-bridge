"""Unit tests for presets, web dashboard endpoints, and watch CLI output."""

from __future__ import annotations

import http.client
import io
import json
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agy_dsh_bridge import sync, watch, web_watch
from agy_dsh_bridge.presets import resolve_preset_filters


class PresetTests(unittest.TestCase):
    def test_resolve_preset_filters(self) -> None:
        include, exclude = resolve_preset_filters("full")
        self.assertIsNone(include)
        self.assertIsNone(exclude)

        include, exclude = resolve_preset_filters("minimal")
        self.assertIsNone(include)
        self.assertIsNotNone(exclude)
        assert exclude is not None
        self.assertIn("animation-skills", exclude)
        self.assertIn("mumo", exclude)
        self.assertIn("chemistry", exclude)

        include, exclude = resolve_preset_filters("coding")
        self.assertIsNone(include)
        self.assertIsNotNone(exclude)
        assert exclude is not None
        self.assertIn("chemistry", exclude)
        self.assertNotIn("mumo", exclude)

        include, exclude = resolve_preset_filters("science")
        self.assertEqual(
            include,
            {
                "chemistry",
                "genomics",
                "scientific-literature",
                "structural-biology",
                "science-overview",
                "gemini-api",
            },
        )
        self.assertIsNone(exclude)

        with self.assertRaises(ValueError):
            resolve_preset_filters("not-a-real-preset")

    def test_sync_list_presets_cli(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = sync.main(["--list-presets"])
        self.assertEqual(rc, 0)
        output = buf.getvalue()
        for name in ("full", "minimal", "coding", "science"):
            self.assertIn(name, output)


class WebWatchTests(unittest.TestCase):
    def _request(self, port: int, path: str) -> tuple[int, str, str]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, resp.getheader("Content-Type") or "", body
        finally:
            conn.close()

    def test_dashboard_endpoints_and_traversal_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp) / "logs"
            workers_dir = logs_dir / "workers"
            workers_dir.mkdir(parents=True)
            (workers_dir / "w1.log").write_text(
                "first log line\nTAIL_LOG_LINE\n", encoding="utf-8"
            )
            (workers_dir / "w1.json").write_text(
                json.dumps(
                    {
                        "worker_id": "w1",
                        "label": "alpha",
                        "state": "completed",
                        "usage": {"total_tokens": 100},
                    }
                ),
                encoding="utf-8",
            )

            server = web_watch.create_server(logs_dir=logs_dir, port=0)
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
            )
            thread.start()
            try:
                port = server.server_address[1]

                status, content_type, body = self._request(port, "/")
                self.assertEqual(status, 200)
                self.assertIn("text/html", content_type)
                self.assertIn("DSH Swarm Monitor", body)

                status, content_type, body = self._request(port, "/api/status")
                self.assertEqual(status, 200)
                self.assertIn("application/json", content_type)
                payload = json.loads(body)
                self.assertEqual(payload["logs_dir"], str(logs_dir))
                self.assertEqual(len(payload["workers"]), 1)

                status, content_type, body = self._request(
                    port, "/api/worker/w1/log"
                )
                self.assertEqual(status, 200)
                self.assertIn("text/plain", content_type)
                self.assertIn("TAIL_LOG_LINE", body)

                status, _, _ = self._request(
                    port, "/api/worker/..%2Fsecret/log"
                )
                self.assertEqual(status, 400)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


class WatchCliTests(unittest.TestCase):
    def test_once_renders_cancelled_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            (logs_dir / "latest-status.json").write_text(
                json.dumps(
                    {
                        "state": "cancelled",
                        "mode": "agentic",
                        "session_id": "session-cancelled",
                        "cwd": tmp,
                        "prompt_preview": "cancelled task",
                        "elapsed_s": 1.2,
                        "idle_s": 0.1,
                        "turn": 1,
                        "step": 1,
                        "steps_completed": 1,
                        "tool_call_count": 0,
                        "tool_error_count": 0,
                    }
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = watch.main(["--once", "--logs-dir", tmp])
            self.assertEqual(rc, 0)
            output = buf.getvalue()
            self.assertIn("Status: CANCELLED", output)
            self.assertNotIn("STALLED!", output)

    def test_worker_flag_prints_log_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            workers_dir = logs_dir / "workers"
            workers_dir.mkdir(parents=True)
            (workers_dir / "w-alpha.log").write_text(
                "worker header\nWORKER_LOG_TAIL_LINE\n", encoding="utf-8"
            )
            (workers_dir / "w-alpha.json").write_text(
                json.dumps({"worker_id": "w-alpha", "label": "alpha"}),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = watch.main(["--worker", "alpha", "--logs-dir", tmp])
            self.assertEqual(rc, 0)
            self.assertIn("WORKER_LOG_TAIL_LINE", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
