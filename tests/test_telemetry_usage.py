"""Hermetic unit tests for LiveTracker step_end usage accounting."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agy_dsh_bridge.telemetry import LiveTracker


def _make_tracker(tmp: str) -> LiveTracker:
    """Create a tracker whose files live only inside the temp directory."""
    return LiveTracker(
        cwd=tmp,
        prompt="usage accounting test",
        worker_id="w-usage-test",
        label="usage",
        logs_dir=Path(tmp) / "logs",
        update_latest=False,
    )


def _record_step(tracker: LiveTracker, usage: dict) -> dict:
    """Feed one step_start/step_end pair and return the accumulated usage."""
    tracker.handle_line(
        json.dumps({"type": "status", "phase": "step_start", "turn": 1, "step": 1})
    )
    tracker.handle_line(
        json.dumps(
            {
                "type": "status",
                "phase": "step_end",
                "turn": 1,
                "step": 1,
                "usage": usage,
            }
        )
    )
    snap = tracker.snapshot()
    assert snap["usage"] is not None
    return snap["usage"]


class TelemetryUsageTests(unittest.TestCase):
    def test_missing_cache_read_infers_residual_and_hit_pct(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tracker = _make_tracker(tmp)
            usage = _record_step(
                tracker,
                {
                    "inputTokens": 1367,
                    "outputTokens": 805,
                    "reasoningTokens": 200,
                    "cacheWriteTokens": 0,
                    "totalTokens": 30972,
                },
            )
            # 30,972 - 1,367 - 805 = 28,800; reasoning is already in outputTokens.
            self.assertEqual(usage["cache_read_tokens"], 28800)
            self.assertEqual(usage["total_tokens"], 30972)
            self.assertEqual(usage["input_tokens"], 1367)
            self.assertEqual(usage["output_tokens"], 805)
            self.assertEqual(usage["reasoning_tokens"], 200)
            self.assertEqual(usage["cache_hit_pct"], 95.5)
            log_text = tracker.worker_log_path.read_text(encoding="utf-8")
            self.assertIn("cache_read=28,800 (95.5% hit)", log_text)

    def test_missing_cache_read_residual_subtracts_cache_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            usage = _record_step(
                _make_tracker(tmp),
                {
                    "inputTokens": 1000,
                    "outputTokens": 500,
                    "cacheWriteTokens": 200,
                    "totalTokens": 5200,
                },
            )
            # 5,200 - 1,000 - 500 - 200 = 3,500 cached input tokens.
            self.assertEqual(usage["cache_read_tokens"], 3500)
            self.assertEqual(usage["cache_write_tokens"], 200)
            self.assertEqual(usage["cache_hit_pct"], 74.5)

    def test_explicit_cache_read_tokens_works_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            usage = _record_step(
                _make_tracker(tmp),
                {
                    "inputTokens": 1000,
                    "outputTokens": 100,
                    "reasoningTokens": 60,
                    "cacheReadTokens": 3000,
                    "cacheWriteTokens": 200,
                    "totalTokens": 4300,
                },
            )
            self.assertEqual(usage["cache_read_tokens"], 3000)
            self.assertEqual(usage["cache_hit_pct"], 71.4)

    def test_explicit_zero_cache_read_tokens_is_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            usage = _record_step(
                _make_tracker(tmp),
                {
                    "inputTokens": 1000,
                    "outputTokens": 100,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 0,
                    "totalTokens": 1500,
                },
            )
            self.assertEqual(usage["cache_read_tokens"], 0)
            self.assertEqual(usage["total_tokens"], 1500)
            self.assertEqual(usage["cache_hit_pct"], 0.0)

    def test_present_null_cache_read_tokens_key_is_not_inferred(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            usage = _record_step(
                _make_tracker(tmp),
                {
                    "inputTokens": 1000,
                    "outputTokens": 100,
                    "cacheReadTokens": None,
                    "totalTokens": 1500,
                },
            )
            # Key exists, so this is not a missing field; existing zero handling wins.
            self.assertEqual(usage["cache_read_tokens"], 0)
            self.assertEqual(usage["total_tokens"], 1500)
            self.assertEqual(usage["cache_hit_pct"], 0.0)

    def test_inconsistent_total_does_not_create_phantom_or_negative_cache(self) -> None:
        cases = (
            # Negative residual: total < input + output + cache_write.
            (
                {
                    "inputTokens": 1000,
                    "outputTokens": 500,
                    "cacheWriteTokens": 200,
                    "totalTokens": 1200,
                },
                1200,
            ),
            # Zero residual: total == input + output + cache_write.
            (
                {
                    "inputTokens": 1000,
                    "outputTokens": 500,
                    "cacheWriteTokens": 200,
                    "totalTokens": 1700,
                },
                1700,
            ),
        )
        for payload, expected_total in cases:
            with self.subTest(total=payload["totalTokens"]):
                with tempfile.TemporaryDirectory() as tmp:
                    tracker = _make_tracker(tmp)
                    usage = _record_step(tracker, payload)
                    self.assertEqual(usage["cache_read_tokens"], 0)
                    self.assertEqual(usage["total_tokens"], expected_total)
                    self.assertEqual(usage["cache_hit_pct"], 0.0)
                    log_text = tracker.worker_log_path.read_text(encoding="utf-8")
                    self.assertNotIn("cache_read=", log_text)

    def test_non_numeric_total_does_not_infer_cache_read(self) -> None:
        payloads = (
            {"inputTokens": 1000, "outputTokens": 500, "totalTokens": "5200"},
            {"inputTokens": 1000, "outputTokens": 500, "totalTokens": None},
            {"inputTokens": 1000, "outputTokens": 500},
        )
        for payload in payloads:
            with self.subTest(total=payload.get("totalTokens")):
                with tempfile.TemporaryDirectory() as tmp:
                    usage = _record_step(_make_tracker(tmp), payload)
                    self.assertEqual(usage["cache_read_tokens"], 0)
                    self.assertEqual(usage["cache_hit_pct"], 0.0)
                    # Without a numeric total the snapshot keeps the input + output fallback.
                    self.assertEqual(usage["total_tokens"], 1500)

    def test_boolean_total_is_not_numeric_for_inference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            usage = _record_step(
                _make_tracker(tmp),
                {"inputTokens": 0, "outputTokens": 0, "totalTokens": True},
            )
            # A truthy non-numeric total must not invent a cache read.
            self.assertEqual(usage["cache_read_tokens"], 0)
            self.assertIsNone(usage["cache_hit_pct"])

    def test_multiple_steps_accumulate_inferred_and_explicit_cache_reads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tracker = _make_tracker(tmp)
            _record_step(
                tracker,
                {"inputTokens": 1367, "outputTokens": 805, "totalTokens": 30972},
            )
            usage = _record_step(
                tracker,
                {
                    "inputTokens": 400,
                    "outputTokens": 100,
                    "cacheReadTokens": 800,
                    "cacheWriteTokens": 50,
                    "totalTokens": 1350,
                },
            )
            self.assertEqual(usage["input_tokens"], 1767)
            self.assertEqual(usage["output_tokens"], 905)
            self.assertEqual(usage["cache_read_tokens"], 29600)
            self.assertEqual(usage["cache_write_tokens"], 50)
            self.assertEqual(usage["total_tokens"], 32322)
            self.assertEqual(usage["cache_hit_pct"], 94.2)


if __name__ == "__main__":
    unittest.main()
