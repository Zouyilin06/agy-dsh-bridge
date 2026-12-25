"""Unit tests for model patch overlays and the background job registry."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agy_dsh_bridge.jobs import JobRegistry
from agy_dsh_bridge.overlays import (
    cleanup_overlay,
    create_model_patch_overlay,
    read_default_provider,
)


class OverlayTests(unittest.TestCase):
    def test_read_provider_overlay_preserves_provider_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            base_patch = tmp_path / "cordis.patch.yml"
            base_patch.write_text(
                "- id: agent-default-model\n"
                "  name: '@deepseek-ai/dsh-agent-default-model'\n"
                "  config:\n"
                "    provider: 'deepseek-main'\n"
                "    model: 'old-model'\n"
                "- id: unrelated\n"
                "  config:\n"
                "    provider: 'ignored-provider'\n",
                encoding="utf-8",
            )

            self.assertEqual(read_default_provider(base_patch), "deepseek-main")

            target_dir = tmp_path / "overlays"
            overlay = create_model_patch_overlay(
                model="new-model",
                provider=None,
                base_patch_path=base_patch,
                target_dir=target_dir,
            )
            self.assertIsNotNone(overlay)
            assert overlay is not None
            self.assertTrue(overlay.is_file())
            self.assertEqual(overlay.parent, target_dir)

            text = overlay.read_text(encoding="utf-8")
            self.assertIn("provider: 'deepseek-main'", text)
            self.assertIn("model: 'new-model'", text)
            self.assertNotIn("old-model", text)
            self.assertEqual(read_default_provider(overlay), "deepseek-main")

            cleanup_overlay(overlay)
            self.assertFalse(overlay.exists())
            # Cleanup is safe for missing or None paths.
            cleanup_overlay(overlay)
            cleanup_overlay(None)

            self.assertIsNone(
                create_model_patch_overlay(
                    model=None,
                    provider=None,
                    base_patch_path=base_patch,
                    target_dir=target_dir,
                )
            )


class JobRegistryTests(unittest.TestCase):
    def test_submit_async_wait_job_reports_pending_then_done(self) -> None:
        registry = JobRegistry()
        gate = threading.Event()

        def work() -> str:
            gate.wait(10)
            return "finished-value"

        registry.submit_async("job-1", work, kind="test-job")

        pending = registry.wait_job("job-1", max_wait_seconds=0.1)
        self.assertTrue(pending["found"])
        self.assertFalse(pending["done"])
        self.assertEqual(pending["kind"], "test-job")
        self.assertIsNone(pending["result"])

        gate.set()
        finished = registry.wait_job("job-1", max_wait_seconds=5)
        self.assertTrue(finished["found"])
        self.assertTrue(finished["done"])
        self.assertEqual(finished["result"], "finished-value")
        self.assertIsNone(finished["error"])

    def test_cancel_terminates_sleeping_subprocess(self) -> None:
        registry = JobRegistry()
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"]
        )
        try:
            registry.register_proc("worker-sleep", proc)
            self.assertIn("worker-sleep", registry.list_active()["active_workers"])

            time.sleep(0.1)
            result = registry.cancel("worker-sleep")

            self.assertTrue(result["was_active"])
            self.assertIn("worker-sleep", result["cancelled_workers"])
            self.assertTrue(registry.is_cancelled("worker-sleep"))

            proc.wait(timeout=5)
            self.assertIsNotNone(proc.poll())
            self.assertNotIn("worker-sleep", registry.list_active()["active_workers"])
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            registry.unregister_proc("worker-sleep")


if __name__ == "__main__":
    unittest.main()
