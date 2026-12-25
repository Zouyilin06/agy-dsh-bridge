"""Hermetic tests for the raw-ledger token-health audit (task-9).

All fixtures live under tempfile; day boundaries use an explicit timezone.
No test reads or writes real user logs, and no test needs third-party packages.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agy_dsh_bridge import token_audit


DAY = date(2026, 1, 2)
UTC = timezone.utc
NOON_UTC = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
SECRET = "PRIVATE-PROMPT-CONTENT-DO-NOT-EMIT"


def _iso_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _ms(value: datetime) -> int:
    return int(value.astimezone(UTC).timestamp() * 1000)


def _write_agy(root: Path, session: str, rows: list[object]) -> Path:
    path = root / session / ".system_generated" / "logs" / "transcript_full.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(row if isinstance(row, str) else json.dumps(row) for row in rows) + "\n",
        encoding="utf-8",
    )
    return path


def _write_dsh(
    dsh_home: Path,
    relative_session_dir: str,
    rows: list[object],
    *,
    filename: str = "session.v4.jsonl",
) -> Path:
    path = dsh_home / "sessions" / relative_session_dir / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(row if isinstance(row, str) else json.dumps(row) for row in rows) + "\n"
    path.write_text(text, encoding="utf-8")
    return path


def _planner(
    *,
    when: str = "2026-01-02T12:00:00Z",
    model: str | None = "model-a",
    input_tokens: int = 0,
    cache_read_tokens: int = 0,
    output_tokens: int = 0,
    **extra: object,
) -> dict[str, object]:
    row: dict[str, object] = {
        "type": "PLANNER_RESPONSE",
        "created_at": when,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "output_tokens": output_tokens,
        "content": SECRET,
        "thinking": SECRET,
        "tool_calls": [{"name": "tool", "arguments": {"secret": SECRET}}],
    }
    if model is not None:
        row["model"] = model
    row.update(extra)
    return row


def _checkpoint(
    *,
    when: str = "2026-01-02T12:00:00Z",
    input_tokens: int | None = 0,
    cache_read_tokens: int | None = 0,
    output_tokens: int | None = 0,
    **extra: object,
) -> dict[str, object]:
    row: dict[str, object] = {
        "type": "CHECKPOINT",
        "source": "SYSTEM",
        "status": "DONE",
        "created_at": when,
        "content": SECRET,
    }
    if input_tokens is not None:
        row["input_tokens"] = input_tokens
    if cache_read_tokens is not None:
        row["cache_read_tokens"] = cache_read_tokens
    if output_tokens is not None:
        row["output_tokens"] = output_tokens
    row.update(extra)
    return row


def _usage(
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int | None = 0,
    total_tokens: int | None = None,
    *,
    include_cache: bool = True,
    include_total: bool = True,
) -> dict[str, int]:
    usage: dict[str, int] = {
        "inputTokens": input_tokens,
        "outputTokens": output_tokens,
    }
    if include_cache and cache_read_tokens is not None:
        usage["cacheReadTokens"] = cache_read_tokens
    if include_total:
        if total_tokens is None:
            total_tokens = input_tokens + (cache_read_tokens or 0) + output_tokens
        usage["totalTokens"] = total_tokens
    return usage


def _assistant_message(
    when_ms: int = _ms(NOON_UTC),
    *,
    usage: object | None = None,
    **extra: object,
) -> dict[str, object]:
    row: dict[str, object] = {
        "type": "assistant/message",
        "time": when_ms,
        "data": {
            "message": {
                "role": "assistant",
                "content": SECRET,
                "toolCalls": [{"arguments": {"secret": SECRET}}],
            },
            "usage": _usage(10, 5, 5, 20) if usage is None else usage,
        },
    }
    row.update(extra)
    return row


def _assistant_attempt(
    when_ms: int = _ms(NOON_UTC),
    *,
    usages: list[dict[str, int]] | None = None,
    direct_usage: object | None = None,
) -> dict[str, object]:
    data: dict[str, object] = {"turn": 1, "step": 1}
    if direct_usage is not None:
        data["usage"] = direct_usage
    if usages is not None:
        data["stream"] = [
            {
                "type": "chunk",
                "chunk": {"type": "usage", "usage": usage},
            }
            for usage in usages
        ]
    return {"type": "assistant/attempt", "time": when_ms, "data": data}


def _empty_env(tmp: Path) -> tuple[Path, Path]:
    """Create present-but-empty roots so only day/aggregation warnings arise."""
    agy = tmp / "agy"
    dsh = tmp / "dsh"
    agy.mkdir(parents=True, exist_ok=True)
    (dsh / "sessions").mkdir(parents=True, exist_ok=True)
    return agy, dsh


class AntigravityAggregationTests(unittest.TestCase):
    def _report(self, tmp: Path) -> dict[str, object]:
        agy = tmp / "agy"
        dsh = tmp / "dsh"
        (dsh / "sessions").mkdir(parents=True, exist_ok=True)
        _write_agy(
            agy,
            "session-a",
            [
                {"type": "USER_INPUT", "created_at": "2026-01-02T11:59:00Z", "content": SECRET,
                 "input_tokens": 9_999_999, "output_tokens": 9_999_999},
                {"type": "GENERIC", "created_at": "2026-01-02T11:59:01Z", "content": SECRET},
                _planner(model="model-a", input_tokens=1_000, cache_read_tokens=4_000, output_tokens=500),
                _planner(model="model-b", input_tokens=3_000, cache_read_tokens=1_000, output_tokens=200),
                _planner(model=None, input_tokens=2_000, cache_read_tokens=8_000, output_tokens=100),
                _checkpoint(input_tokens=10_000, cache_read_tokens=50_000, output_tokens=1_000),
                _checkpoint(input_tokens=None, cache_read_tokens=None, output_tokens=None),
            ],
        )
        _write_agy(
            agy,
            "session-b",
            [
                _planner(
                    when="2026-01-02T13:00:00Z",
                    model="model-a",
                    input_tokens=500,
                    cache_read_tokens=500,
                    output_tokens=100,
                )
            ],
        )
        return token_audit.build_report(
            DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC, zstd_bin="unused-no-zstd-needed"
        )

    def test_counts_model_calls_and_separates_checkpoints(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            report = self._report(Path(temp))

        agy = report["agents"]["antigravity"]
        # Four planner calls; checkpoints contribute tokens but are not calls.
        self.assertEqual(agy["calls"], 4)
        self.assertEqual(agy["checkpoint_count"], 1)
        self.assertEqual(
            agy["checkpoint_tokens"],
            {
                "input_tokens": 10_000,
                "output_tokens": 1_000,
                "cache_read_tokens": 50_000,
                "total_tokens": 61_000,
            },
        )
        # Totals include the token-bearing checkpoint; the metadata-only
        # checkpoint and non-token event types do not add anything.
        self.assertEqual(agy["input_tokens"], 16_500)
        self.assertEqual(agy["cache_read_tokens"], 63_500)
        self.assertEqual(agy["output_tokens"], 1_900)
        self.assertEqual(agy["total_tokens"], 81_900)
        self.assertEqual(agy["total_tokens"], agy["input_tokens"] + agy["cache_read_tokens"] + agy["output_tokens"])

        # Call statistics exclude checkpoints.
        self.assertEqual(agy["prompt_tokens"], 20_000)
        self.assertAlmostEqual(agy["avg_prompt"], 5_000.0)
        self.assertAlmostEqual(agy["median_prompt"], 4_500.0)
        self.assertAlmostEqual(agy["p90_prompt"], 10_000.0)
        self.assertEqual(agy["max_prompt"], 10_000)
        # 13,500 model-call cache reads / 20,000 model-call prompt tokens.
        self.assertAlmostEqual(agy["cache_hit_pct"], 67.5)
        # Hits are 80%, 25%, 80%, 50%: exactly 80% is not "below 80%".
        self.assertEqual(agy["low_cache_hit_calls"], 2)
        self.assertAlmostEqual(agy["low_cache_hit_call_pct"], 50.0)
        # 20,000 prompt tokens / (10,000 + 1,000 peak prompts).
        self.assertEqual(agy["session_peak_prompt_sum"], 11_000)
        self.assertAlmostEqual(agy["reread_factor"], 1.82)

        self.assertEqual(agy["session_count"], 2)
        self.assertEqual([session["id"] for session in agy["sessions"]], ["session-a", "session-b"])
        first, second = agy["sessions"]
        self.assertEqual(first["calls"], 3)
        self.assertEqual(first["total_tokens"], 80_800)
        self.assertEqual(first["prompt_tokens"], 19_000)
        self.assertEqual(first["peak_prompt"], 10_000)
        self.assertAlmostEqual(first["reread_factor"], 1.9)
        self.assertAlmostEqual(first["share_pct"], 98.66)
        self.assertEqual(second["calls"], 1)
        self.assertEqual(second["total_tokens"], 1_100)
        self.assertEqual(second["prompt_tokens"], 1_000)
        self.assertEqual(second["peak_prompt"], 1_000)
        self.assertAlmostEqual(second["reread_factor"], 1.0)
        self.assertAlmostEqual(second["share_pct"], 1.34)
        self.assertAlmostEqual(first["share_pct"] + second["share_pct"], 100.0, places=1)

        # Model mix includes checkpoint tokens under a clearly separate bucket
        # and totals back to the agent total.
        mix = agy["model_mix"]
        self.assertEqual(list(mix), ["(checkpoint/no-model)", "(unknown)", "model-a", "model-b"])
        self.assertEqual(mix["(checkpoint/no-model)"]["calls"], 0)
        self.assertEqual(mix["(checkpoint/no-model)"]["total_tokens"], 61_000)
        self.assertEqual(mix["(unknown)"]["calls"], 1)
        self.assertEqual(mix["(unknown)"]["total_tokens"], 10_100)
        self.assertEqual(mix["model-a"]["calls"], 2)
        self.assertEqual(mix["model-a"]["total_tokens"], 6_600)
        self.assertEqual(mix["model-b"]["calls"], 1)
        self.assertEqual(mix["model-b"]["total_tokens"], 4_200)
        self.assertEqual(sum(bucket["total_tokens"] for bucket in mix.values()), agy["total_tokens"])
        self.assertEqual(sum(bucket["calls"] for bucket in mix.values()), agy["calls"])

        self.assertEqual(report["agents"]["dsh"]["calls"], 0)
        self.assertEqual(report["totals"]["calls"], 4)
        self.assertEqual(report["totals"]["total_tokens"], 81_900)
        self.assertTrue(report["complete"])
        # Low-hit share is 50% (>10%); other thresholds are not triggered.
        self.assertEqual(len(report["warnings"]), 1)
        self.assertIn("cache hit <80%", report["warnings"][0])
        self.assertIn("50.0%", report["warnings"][0])
        self.assertNotIn("average prompt", report["warnings"][0].lower())

    def test_report_is_json_serializable_and_never_emits_content(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            report = self._report(Path(temp))

        encoded = json.dumps(report, allow_nan=False)
        self.assertEqual(json.loads(encoded), report)
        human = token_audit.format_report(report)
        for output in (encoded, human):
            self.assertNotIn(SECRET, output)
            self.assertNotIn("PRIVATE-PROMPT-CONTENT", output)
        self.assertIn("Daily token-health report - 2026-01-02 (UTC)", human)
        self.assertIn("Calls: 4 (+ 1 checkpoint record(s), included in tokens only)", human)
        self.assertIn("Checkpoints: 1 record(s)", human)
        self.assertIn("output (gross, incl. reasoning)", human)
        self.assertIn("Reread factor: 1.82x", human)
        self.assertIn("session-a", human)
        self.assertIn("(checkpoint/no-model)", human)

    def test_zero_prompt_call_is_not_a_low_hit_call(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            _write_agy(
                agy,
                "zero",
                [
                    _planner(model="m", input_tokens=0, cache_read_tokens=0, output_tokens=10),
                    _planner(model="m", input_tokens=5, cache_read_tokens=0, output_tokens=0),
                ],
            )
            report = token_audit.build_report(DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC)
        agy_report = report["agents"]["antigravity"]
        self.assertEqual(agy_report["calls"], 2)
        self.assertEqual(agy_report["prompt_tokens"], 5)
        self.assertAlmostEqual(agy_report["avg_prompt"], 2.5)
        self.assertAlmostEqual(agy_report["median_prompt"], 2.5)
        self.assertAlmostEqual(agy_report["p90_prompt"], 5.0)
        self.assertEqual(agy_report["max_prompt"], 5)
        self.assertEqual(agy_report["low_cache_hit_calls"], 1)
        self.assertAlmostEqual(agy_report["low_cache_hit_call_pct"], 50.0)
        self.assertAlmostEqual(agy_report["reread_factor"], 1.0)


class DshAggregationTests(unittest.TestCase):
    def test_dsh_usage_attempts_and_no_double_counting(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            noon = _ms(NOON_UTC)
            next_day = _ms(datetime(2026, 1, 3, 0, 30, tzinfo=UTC))

            # A duplicated stream usage on assistant/message must NOT be read:
            # only data.usage counts once per message.
            message_one = _assistant_message(noon, usage=_usage(100, 50, 850, 1_000))
            message_one["data"]["stream"] = [
                {"type": "chunk", "chunk": {"type": "usage", "usage": _usage(99_999, 99_999, 0, 199_998)}}
            ]
            message_two = _assistant_message(
                noon + 1, usage=_usage(200, 20, 800, 1_020), model="model-b"
            )

            rows: list[object] = [
                {"type": "request/context", "time": noon, "data": {"model": "DeepSeek-Test"}},
                message_one,
                message_two,
                # Actual DSH attempt shape: nested stream -> chunk -> usage.
                # Missing cacheReadTokens derives zero from totalTokens.
                _assistant_attempt(noon + 2, usages=[_usage(64, 40, None, 104, include_cache=False)]),
                _assistant_attempt(noon + 3, usages=[_usage(0, 0, None, 0, include_cache=False)]),
                # Direct attempt usage is also accepted (one nonzero chunk).
                _assistant_attempt(noon + 4, direct_usage=_usage(10, 5, 5, 20)),
                {"type": "assistant/attempt", "time": noon + 5,
                 "data": {"stream": [{"type": "chunk", "chunk": {"type": "usage", "usage": _usage(0, 0, 0, 0)}}]}},
                # Other events carry usage-like payloads and must be ignored.
                {"type": "step/end", "time": noon, "data": {"usage": _usage(7_777, 7_777, 0, 15_554)}},
                {"type": "llm/retry", "time": noon, "data": {"usage": _usage(8_888, 8_888, 0, 17_776)}},
                {"type": "tool/result", "time": noon, "data": {
                    "message": {"content": SECRET}, "usage": _usage(6_666, 6_666, 0, 13_332)}},
                {"type": "assistant/message", "time": next_day,
                 "data": {"usage": _usage(9_999, 9_999, 0, 19_998)}},
                # Unrelated ordinary DSH events must not be counted or warned.
                {"type": "user/message", "time": noon, "data": {"content": SECRET}},
                {"type": "step/start", "time": noon, "data": {"step": 1, "turn": 1}},
            ]
            _write_dsh(dsh, "workspace-scope/session-a", rows, filename="session.v4.jsonl")

            with mock.patch.dict(os.environ, {"ZSTD_BIN": str(tmp / "missing-zstd")}):
                report = token_audit.build_report(
                    DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC
                )

        dsh_report = report["agents"]["dsh"]
        # 2 finalized assistant messages + 2 nonzero attempt chunks.
        self.assertEqual(dsh_report["calls"], 4)
        self.assertEqual(dsh_report["input_tokens"], 374)
        self.assertEqual(dsh_report["output_tokens"], 115)
        self.assertEqual(dsh_report["cache_read_tokens"], 1_655)
        self.assertEqual(dsh_report["total_tokens"], 2_144)
        self.assertEqual(
            dsh_report["total_tokens"],
            dsh_report["input_tokens"] + dsh_report["output_tokens"] + dsh_report["cache_read_tokens"],
        )
        self.assertEqual(dsh_report["checkpoint_count"], 0)
        self.assertEqual(dsh_report["checkpoint_tokens"]["total_tokens"], 0)

        # Prompts: 950, 1000, 64, 15.
        self.assertEqual(dsh_report["prompt_tokens"], 2_029)
        self.assertAlmostEqual(dsh_report["avg_prompt"], 507.25)
        self.assertAlmostEqual(dsh_report["median_prompt"], 507.0)
        self.assertAlmostEqual(dsh_report["p90_prompt"], 1_000.0)
        self.assertEqual(dsh_report["max_prompt"], 1_000)
        self.assertAlmostEqual(dsh_report["cache_hit_pct"], 81.57)
        # Hits: 89.47% (not low), exactly 80% (not low), 0%, 33.33%.
        self.assertEqual(dsh_report["low_cache_hit_calls"], 2)
        self.assertAlmostEqual(dsh_report["low_cache_hit_call_pct"], 50.0)
        self.assertAlmostEqual(dsh_report["reread_factor"], 2.03)
        self.assertEqual(dsh_report["session_peak_prompt_sum"], 1_000)

        self.assertEqual(dsh_report["session_count"], 1)
        session = dsh_report["sessions"][0]
        self.assertEqual(session["id"], "session-a")
        self.assertEqual(session["calls"], 4)
        self.assertEqual(session["total_tokens"], 2_144)
        self.assertEqual(session["prompt_tokens"], 2_029)
        self.assertEqual(session["peak_prompt"], 1_000)
        self.assertAlmostEqual(session["reread_factor"], 2.03)
        self.assertAlmostEqual(session["share_pct"], 100.0)

        mix = dsh_report["model_mix"]
        self.assertEqual(list(mix), ["DeepSeek-Test", "model-b"])
        self.assertEqual(mix["DeepSeek-Test"]["calls"], 3)
        self.assertEqual(mix["DeepSeek-Test"]["total_tokens"], 1_124)
        self.assertEqual(mix["model-b"]["calls"], 1)
        self.assertEqual(mix["model-b"]["total_tokens"], 1_020)

        self.assertEqual(report["agents"]["antigravity"]["calls"], 0)
        self.assertEqual(report["totals"]["calls"], 4)
        self.assertEqual(report["totals"]["total_tokens"], 2_144)
        self.assertTrue(report["complete"])
        # Low-hit and reread warnings are Antigravity-only / above threshold;
        # this DSH-only report has no soft warning.
        self.assertEqual(report["warnings"], [])
        encoded = json.dumps(report, allow_nan=False)
        human = token_audit.format_report(report)
        for output in (encoded, human):
            self.assertNotIn(SECRET, output)
        self.assertIn("DeepSeek-Test", human)
        self.assertIn("DSH:", human)

    def test_missing_cache_uses_total_residual_and_missing_total_is_derived(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            noon = _ms(NOON_UTC)
            _write_dsh(
                dsh,
                "ws/session-norm",
                [
                    # cacheReadTokens absent -> residual 200 - 100 - 50 = 50.
                    _assistant_message(noon, usage=_usage(100, 50, None, 200, include_cache=False)),
                    # totalTokens absent, explicit zero cache -> derive total 15.
                    _assistant_message(noon, usage=_usage(10, 5, 0, include_total=False)),
                    # Only inputTokens present -> total 20.
                    _assistant_message(noon, usage={"inputTokens": 20}),
                    # Empty usage object is not a call and is not malformed.
                    _assistant_message(noon, usage={}),
                ],
            )
            report = token_audit.build_report(DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC)
        dsh_report = report["agents"]["dsh"]
        self.assertEqual(dsh_report["calls"], 3)
        self.assertEqual(dsh_report["input_tokens"], 130)
        self.assertEqual(dsh_report["output_tokens"], 55)
        self.assertEqual(dsh_report["cache_read_tokens"], 50)
        self.assertEqual(dsh_report["total_tokens"], 235)
        self.assertEqual(dsh_report["prompt_tokens"], 180)
        self.assertAlmostEqual(dsh_report["avg_prompt"], 60.0)
        self.assertEqual(dsh_report["max_prompt"], 150)
        self.assertAlmostEqual(dsh_report["cache_hit_pct"], 27.78)
        self.assertEqual(dsh_report["reread_factor"], 1.2)
        self.assertTrue(report["complete"])
        self.assertEqual(report["warnings"], [])

    def test_highest_numeric_generation_per_session_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            noon = _ms(NOON_UTC)
            session = "workspace-one/session-gen"
            _write_dsh(
                dsh, session,
                [_assistant_message(noon, usage=_usage(2_222, 0, 0, 2_222))],
                filename="session.v2.jsonl",
            )
            _write_dsh(
                dsh, session,
                [_assistant_message(noon, usage=_usage(222, 0, 0, 222))],
                filename="session.v10.jsonl",
            )
            _write_dsh(
                dsh, session,
                [_assistant_message(noon, usage=_usage(9_999, 0, 0, 9_999))],
                filename="session.v11.jsonl.bak",
            )
            # A lower-generation compressed file is also ignored, even though
            # no zstd executable is configured.
            (dsh / "sessions" / session / "session.v1.jsonl.zstd").write_bytes(b"not-read")
            report = token_audit.build_report(
                DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC,
                zstd_bin=tmp / "missing-zstd",
            )
        dsh_report = report["agents"]["dsh"]
        self.assertEqual(dsh_report["calls"], 1)
        self.assertEqual(dsh_report["total_tokens"], 222)
        self.assertEqual(dsh_report["session_count"], 1)
        self.assertEqual(dsh_report["sessions"][0]["id"], "session-gen")
        self.assertTrue(report["complete"])
        self.assertEqual(report["warnings"], [])

    def test_missing_cache_residual_subtracts_cache_write_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            noon = _ms(NOON_UTC)
            _write_dsh(
                dsh,
                "ws/session-cache-write",
                [
                    # cacheReadTokens absent: 5200 - 1000 - 500 - 200 = 3500.
                    _assistant_message(
                        noon,
                        usage={
                            "inputTokens": 1_000,
                            "outputTokens": 500,
                            "cacheWriteTokens": 200,
                            "totalTokens": 5_200,
                        },
                    ),
                    # totalTokens absent: 100 + 50 + 20 + 30 = 200.
                    _assistant_message(
                        noon,
                        usage={
                            "inputTokens": 100,
                            "outputTokens": 50,
                            "cacheWriteTokens": 20,
                            "cacheReadTokens": 30,
                        },
                    ),
                ],
            )
            report = token_audit.build_report(DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC)
        dsh_report = report["agents"]["dsh"]
        self.assertEqual(dsh_report["calls"], 2)
        self.assertEqual(dsh_report["input_tokens"], 1_100)
        self.assertEqual(dsh_report["output_tokens"], 550)
        self.assertEqual(dsh_report["cache_read_tokens"], 3_530)
        self.assertEqual(dsh_report["total_tokens"], 5_400)
        self.assertEqual(report["totals"]["cache_read_tokens"], 3_530)
        self.assertEqual(report["totals"]["total_tokens"], 5_400)
        self.assertTrue(report["complete"])
        self.assertEqual(report["warnings"], [])


class TimezoneAndDayFilterTests(unittest.TestCase):
    def test_local_day_filter_for_both_sources(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            plus_two = timezone(timedelta(hours=2))
            early = datetime(2026, 1, 1, 23, 30, tzinfo=UTC)   # Jan 2 in UTC+2 only
            midday = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)   # Jan 2 in both
            late = datetime(2026, 1, 2, 23, 30, tzinfo=UTC)    # Jan 3 in UTC+2 only

            _write_agy(
                agy,
                "tz-session",
                [
                    _planner(when=_iso_utc(early), input_tokens=1, cache_read_tokens=0, output_tokens=0),
                    _planner(when=_iso_utc(midday), input_tokens=2, cache_read_tokens=0, output_tokens=0),
                    _planner(when=_iso_utc(late), input_tokens=4, cache_read_tokens=0, output_tokens=0),
                    # A naive timestamp is treated as UTC.
                    _planner(when="2026-01-02T23:30:00", input_tokens=8, cache_read_tokens=0, output_tokens=0),
                ],
            )
            _write_dsh(
                dsh,
                "ws/session-tz",
                [
                    _assistant_message(_ms(early), usage=_usage(1, 0, 0, 1)),
                    _assistant_message(_ms(midday), usage=_usage(2, 0, 0, 2)),
                    _assistant_message(_ms(late), usage=_usage(4, 0, 0, 4)),
                ],
            )

            utc_report = token_audit.build_report(
                DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC
            )
            plus_two_report = token_audit.build_report(
                DAY, antigravity_root=agy, dsh_home=dsh, tz=plus_two
            )

        self.assertEqual(utc_report["timezone"], "UTC")
        self.assertEqual(plus_two_report["timezone"], "UTC+02:00")
        self.assertEqual(utc_report["date"], "2026-01-02")
        self.assertEqual(plus_two_report["date"], "2026-01-02")

        # UTC: early is Jan 1 (out); midday + late + naive-as-UTC late are Jan 2.
        self.assertEqual(utc_report["agents"]["antigravity"]["calls"], 3)
        self.assertEqual(utc_report["agents"]["antigravity"]["total_tokens"], 2 + 4 + 8)
        self.assertEqual(utc_report["agents"]["dsh"]["calls"], 2)
        self.assertEqual(utc_report["agents"]["dsh"]["total_tokens"], 2 + 4)
        self.assertEqual(utc_report["totals"]["total_tokens"], 14 + 6)

        # UTC+2: early rolled into Jan 2; late rolled out; naive-as-UTC late
        # also rolls into Jan 3 and is excluded.
        self.assertEqual(plus_two_report["agents"]["antigravity"]["calls"], 2)
        self.assertEqual(plus_two_report["agents"]["antigravity"]["total_tokens"], 1 + 2)
        self.assertEqual(plus_two_report["agents"]["dsh"]["calls"], 2)
        self.assertEqual(plus_two_report["agents"]["dsh"]["total_tokens"], 1 + 2)
        self.assertEqual(plus_two_report["totals"]["total_tokens"], 3 + 3)
        self.assertTrue(utc_report["complete"])
        self.assertTrue(plus_two_report["complete"])


class WarningThresholdTests(unittest.TestCase):
    def _agy_report(self, tmp: Path, rows: list[object]) -> dict[str, object]:
        agy, dsh = _empty_env(tmp)
        _write_agy(agy, "warn-session", rows)
        # Point at a nonexistent zstd binary: no compressed file exists, so no skip.
        return token_audit.build_report(
            DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC,
            zstd_bin=tmp / "unused-zstd",
        )

    def test_average_antigravity_prompt_over_100k_warns(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            report = self._agy_report(
                Path(temp),
                [
                    _planner(input_tokens=0, cache_read_tokens=100_000, output_tokens=0),
                    _planner(input_tokens=1, cache_read_tokens=100_000, output_tokens=0),
                ],
            )
        warnings = report["warnings"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("Antigravity average prompt", warnings[0])
        self.assertIn("100,000", warnings[0])
        self.assertAlmostEqual(report["agents"]["antigravity"]["avg_prompt"], 100_000.5)

    def test_average_prompt_exactly_100k_does_not_warn(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            report = self._agy_report(
                Path(temp),
                [_planner(input_tokens=0, cache_read_tokens=100_000, output_tokens=0)],
            )
        self.assertEqual(report["agents"]["antigravity"]["avg_prompt"], 100_000.0)
        self.assertEqual(report["warnings"], [])

    def test_antigravity_session_over_10m_tokens_warns(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            report = self._agy_report(
                Path(temp),
                [_planner(input_tokens=0, cache_read_tokens=100_000, output_tokens=9_900_001)],
            )
        warnings = report["warnings"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("warn-session", warnings[0])
        self.assertIn("10,000,000", warnings[0])
        self.assertEqual(report["agents"]["antigravity"]["total_tokens"], 10_000_001)

    def test_antigravity_session_exactly_10m_tokens_does_not_warn(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            report = self._agy_report(
                Path(temp),
                [_planner(input_tokens=0, cache_read_tokens=100_000, output_tokens=9_900_000)],
            )
        self.assertEqual(report["agents"]["antigravity"]["total_tokens"], 10_000_000)
        self.assertEqual(report["warnings"], [])

    def test_reread_factor_over_15_warns_for_antigravity(self) -> None:
        rows = [
            _planner(input_tokens=0, cache_read_tokens=1_000, output_tokens=0)
            for _ in range(16)
        ]
        with tempfile.TemporaryDirectory() as temp:
            report = self._agy_report(Path(temp), rows)
        warnings = report["warnings"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("Antigravity reread_factor", warnings[0])
        self.assertIn("16.00x", warnings[0])
        self.assertIn("15x", warnings[0])
        self.assertEqual(report["agents"]["antigravity"]["reread_factor"], 16.0)

    def test_reread_factor_exactly_15_does_not_warn(self) -> None:
        rows = [
            _planner(input_tokens=0, cache_read_tokens=1_000, output_tokens=0)
            for _ in range(15)
        ]
        with tempfile.TemporaryDirectory() as temp:
            report = self._agy_report(Path(temp), rows)
        self.assertEqual(report["agents"]["antigravity"]["reread_factor"], 15.0)
        self.assertEqual(report["warnings"], [])

    def test_reread_factor_over_15_warns_for_dsh_too(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            noon = _ms(NOON_UTC)
            _write_dsh(
                dsh,
                "ws/session-loop",
                [
                    _assistant_message(noon, usage=_usage(0, 0, 1_000, 1_000))
                    for _ in range(16)
                ],
            )
            report = token_audit.build_report(DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC)
        dsh_report = report["agents"]["dsh"]
        self.assertEqual(dsh_report["reread_factor"], 16.0)
        self.assertEqual(len(report["warnings"]), 1)
        self.assertIn("DSH reread_factor", report["warnings"][0])
        self.assertIn("15x", report["warnings"][0])

    def test_low_cache_hit_share_over_10_percent_warns(self) -> None:
        rows = [_planner(input_tokens=1_000, cache_read_tokens=0, output_tokens=0)]
        rows += [
            _planner(input_tokens=0, cache_read_tokens=1_000, output_tokens=0)
            for _ in range(8)
        ]
        with tempfile.TemporaryDirectory() as temp:
            report = self._agy_report(Path(temp), rows)
        warnings = report["warnings"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("1 of 9 model calls", warnings[0])
        self.assertIn("11.1%", warnings[0])
        self.assertIn("cache hit <80%", warnings[0])
        self.assertIn("10%", warnings[0])
        agy = report["agents"]["antigravity"]
        self.assertEqual(agy["low_cache_hit_calls"], 1)
        self.assertAlmostEqual(agy["low_cache_hit_call_pct"], 11.11)

    def test_low_cache_hit_share_exactly_10_percent_does_not_warn(self) -> None:
        rows = [_planner(input_tokens=1_000, cache_read_tokens=0, output_tokens=0)]
        rows += [
            _planner(input_tokens=0, cache_read_tokens=1_000, output_tokens=0)
            for _ in range(9)
        ]
        with tempfile.TemporaryDirectory() as temp:
            report = self._agy_report(Path(temp), rows)
        agy = report["agents"]["antigravity"]
        self.assertEqual(agy["low_cache_hit_calls"], 1)
        self.assertAlmostEqual(agy["low_cache_hit_call_pct"], 10.0)
        self.assertEqual(report["warnings"], [])

    def test_no_data_warning_with_empty_roots(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            report = token_audit.build_report(DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC)
        self.assertTrue(report["complete"])
        self.assertEqual(report["warnings"], ["No token usage data found for 2026-01-02 (UTC)."])
        self.assertEqual(report["totals"]["calls"], 0)
        self.assertEqual(report["skipped"], {"inputs": 0, "rows": 0, "details": []})
        human = token_audit.format_report(report)
        self.assertIn("no token usage on this day", human)
        self.assertIn("Warnings (1):", human)

    def test_missing_roots_produce_empty_report_with_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            missing_agy = tmp / "does-not-exist-agy"
            missing_dsh = tmp / "does-not-exist-dsh"
            report = token_audit.build_report(
                DAY, antigravity_root=missing_agy, dsh_home=missing_dsh, tz=UTC
            )
        self.assertFalse(report["complete"])
        self.assertEqual(report["skipped"]["inputs"], 2)
        self.assertEqual(len(report["skipped"]["details"]), 2)
        self.assertTrue(all(detail["reason"] == "not found" for detail in report["skipped"]["details"]))
        self.assertEqual(
            report["skipped"]["details"],
            [
                {"source": "antigravity", "kind": "root", "reason": "not found"},
                {"source": "dsh", "kind": "root", "reason": "not found"},
            ],
        )
        warnings = report["warnings"]
        self.assertTrue(any("Antigravity input root not found" in warning for warning in warnings))
        self.assertTrue(any("DSH input root not found" in warning for warning in warnings))
        self.assertTrue(any("No token usage data found for 2026-01-02 (UTC)." in warning for warning in warnings))
        for agent_key in ("antigravity", "dsh"):
            agent = report["agents"][agent_key]
            self.assertEqual(agent["calls"], 0)
            self.assertEqual(agent["total_tokens"], 0)
            self.assertEqual(agent["session_count"], 0)
            self.assertEqual(agent["sessions"], [])
            self.assertEqual(agent["model_mix"], {})
            self.assertIsNone(agent["avg_prompt"])
            self.assertIsNone(agent["median_prompt"])
            self.assertIsNone(agent["max_prompt"])
            self.assertIsNone(agent["reread_factor"])
            self.assertEqual(agent["cache_hit_pct"], 0.0)
        self.assertEqual(report["totals"], {
            "calls": 0, "input_tokens": 0, "output_tokens": 0,
            "cache_read_tokens": 0, "total_tokens": 0,
        })
        human = token_audit.format_report(report)
        self.assertIn("Status: INCOMPLETE", human)
        self.assertNotIn(str(tmp), human)
        self.assertNotIn(str(tmp), json.dumps(report))
        json.dumps(report, allow_nan=False)

    def test_malformed_antigravity_rows_are_skipped_without_failing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            report = self._agy_report(
                Path(temp),
                [
                    _planner(input_tokens=10, cache_read_tokens=0, output_tokens=0),
                    "{not valid json",
                    "[]",
                    _planner(input_tokens="ten", cache_read_tokens=0, output_tokens=0),
                    {"type": "PLANNER_RESPONSE", "input_tokens": 5, "cache_read_tokens": 0, "output_tokens": 0},
                    _checkpoint(input_tokens=None, cache_read_tokens=None, output_tokens=None),
                    {"type": "GENERIC", "created_at": "2026-01-02T12:00:00Z", "content": SECRET},
                ],
            )
        self.assertEqual(report["skipped"]["rows"], 4)
        self.assertEqual(report["skipped"]["inputs"], 0)
        self.assertFalse(report["complete"])
        self.assertEqual(report["agents"]["antigravity"]["calls"], 1)
        self.assertEqual(report["agents"]["antigravity"]["total_tokens"], 10)
        self.assertTrue(any("Skipped 4 malformed row(s)" in warning for warning in report["warnings"]))
        self.assertNotIn(SECRET, json.dumps(report))
        self.assertNotIn(SECRET, token_audit.format_report(report))

    def test_malformed_dsh_rows_are_skipped_without_failing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            noon = _ms(NOON_UTC)
            _write_dsh(
                dsh,
                "ws/session-bad",
                [
                    _assistant_message(noon, usage=_usage(10, 0, 0, 10)),
                    "{bad json",
                    _assistant_message(noon, usage={"inputTokens": "bad", "totalTokens": 10}),
                    _assistant_message(noon, usage={"inputTokens": -1, "totalTokens": 10}),
                    _assistant_attempt(noon, usages=[{"inputTokens": -5, "totalTokens": -5}]),
                    {"type": "assistant/message", "data": {"usage": _usage(5, 0, 0, 5)}},
                    _assistant_message(noon, usage={}),
                ],
            )
            report = token_audit.build_report(DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC)
        self.assertEqual(report["skipped"]["rows"], 5)
        self.assertFalse(report["complete"])
        self.assertEqual(report["agents"]["dsh"]["calls"], 1)
        self.assertEqual(report["agents"]["dsh"]["total_tokens"], 10)
        self.assertTrue(any("Skipped 5 malformed row(s)" in warning for warning in report["warnings"]))
        self.assertNotIn(SECRET, json.dumps(report))

    def test_wrong_day_malformed_attempt_does_not_mark_report_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            noon = _ms(NOON_UTC)
            next_day = _ms(datetime(2026, 1, 3, 0, 30, tzinfo=UTC))
            _write_dsh(
                dsh,
                "ws/session-wrong-day",
                [
                    _assistant_message(noon, usage=_usage(10, 5, 5, 20)),
                    _assistant_attempt(next_day, usages=[{"inputTokens": -5, "totalTokens": -5}]),
                    _assistant_attempt(next_day, direct_usage="bad"),
                ],
            )
            report = token_audit.build_report(DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC)
        self.assertTrue(report["complete"])
        self.assertEqual(report["skipped"]["rows"], 0)
        dsh_report = report["agents"]["dsh"]
        self.assertEqual(dsh_report["calls"], 1)
        self.assertEqual(dsh_report["input_tokens"], 10)
        self.assertEqual(dsh_report["output_tokens"], 5)
        self.assertEqual(dsh_report["cache_read_tokens"], 5)
        self.assertEqual(dsh_report["total_tokens"], 20)


class DshFileSelectionRegressionTests(unittest.TestCase):
    """Regression for the compressed-name capture bug (IndexError on group 2)."""

    def test_selector_handles_real_jsonl_and_zstd_filenames(self) -> None:
        match = token_audit._DSH_SESSION_FILE_RE.match("session.v12.jsonl.zstd")
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "12")
        self.assertEqual(match.group(2), ".zstd")
        plain_match = token_audit._DSH_SESSION_FILE_RE.match("session.v4.jsonl")
        self.assertIsNotNone(plain_match)
        self.assertEqual(plain_match.group(1), "4")
        self.assertIsNone(plain_match.group(2))

        with tempfile.TemporaryDirectory() as temp:
            sessions = Path(temp) / "sessions"
            session_dir = sessions / "workspace" / "session-real"
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "session.v4.jsonl").write_text("{}\n", encoding="utf-8")
            (session_dir / "session.v3.jsonl.zstd").write_bytes(b"lower generation")
            (session_dir / "session.v12.jsonl.zstd").write_bytes(b"placeholder not decompressed here")
            selected = token_audit._select_dsh_files(sessions)

        self.assertEqual(len(selected), 1)
        session, candidate = selected[0]
        self.assertEqual(session, "session-real")
        self.assertEqual(candidate.generation, 12)
        self.assertTrue(candidate.compressed)
        self.assertEqual(candidate.path.name, "session.v12.jsonl.zstd")


class DshZstdTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.zstd = shutil.which("zstd")
        if not cls.zstd:
            raise unittest.SkipTest("zstd executable is not on PATH")

    @staticmethod
    def _compress(data: bytes) -> bytes:
        completed = subprocess.run(
            [shutil.which("zstd") or "zstd", "-q", "-c"],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return completed.stdout

    @staticmethod
    def _jsonl(rows: list[object]) -> bytes:
        return ("\n".join(json.dumps(row) for row in rows) + "\n").encode("utf-8")

    def test_reads_highest_generation_zstd_over_lower_plain_generation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            noon = _ms(NOON_UTC)
            session_dir = dsh / "sessions" / "ws" / "session-zstd"
            session_dir.mkdir(parents=True, exist_ok=True)
            # Lower generation plain text that must not be used.
            _write_dsh(
                dsh, "ws/session-zstd",
                [_assistant_message(noon, usage=_usage(333, 0, 0, 333))],
                filename="session.v3.jsonl",
            )
            payload = self._jsonl([
                {"type": "request/context", "time": noon, "data": {"model": "DeepSeek-Zstd"}},
                _assistant_message(noon, usage=_usage(400, 50, 550, 1_000)),
            ])
            (session_dir / "session.v4.jsonl.zstd").write_bytes(self._compress(payload))
            report = token_audit.build_report(
                DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC, zstd_bin=self.zstd
            )
        dsh_report = report["agents"]["dsh"]
        self.assertEqual(dsh_report["calls"], 1)
        self.assertEqual(dsh_report["input_tokens"], 400)
        self.assertEqual(dsh_report["output_tokens"], 50)
        self.assertEqual(dsh_report["cache_read_tokens"], 550)
        self.assertEqual(dsh_report["total_tokens"], 1_000)
        self.assertEqual(dsh_report["prompt_tokens"], 950)
        self.assertAlmostEqual(dsh_report["cache_hit_pct"], 57.89)
        self.assertEqual(dsh_report["model_mix"]["DeepSeek-Zstd"]["calls"], 1)
        self.assertTrue(report["complete"])
        self.assertEqual(report["warnings"], [])

    def test_zstd_env_var_is_used_when_no_explicit_binary(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            noon = _ms(NOON_UTC)
            session_dir = dsh / "sessions" / "ws" / "session-env"
            session_dir.mkdir(parents=True, exist_ok=True)
            payload = self._jsonl([_assistant_message(noon, usage=_usage(70, 10, 20, 100))])
            (session_dir / "session.v4.jsonl.zstd").write_bytes(self._compress(payload))
            with mock.patch.dict(os.environ, {"ZSTD_BIN": self.zstd, "PATH": ""}):
                report = token_audit.build_report(
                    DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC
                )
        self.assertEqual(report["agents"]["dsh"]["total_tokens"], 100)
        self.assertEqual(report["agents"]["dsh"]["calls"], 1)
        self.assertTrue(report["complete"])
        self.assertEqual(report["warnings"], [])

    def test_same_generation_tie_prefers_plain_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            noon = _ms(NOON_UTC)
            session_dir = dsh / "sessions" / "ws" / "session-tie"
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_dsh(
                dsh, "ws/session-tie",
                [_assistant_message(noon, usage=_usage(111, 0, 0, 111))],
                filename="session.v2.jsonl",
            )
            payload = self._jsonl([_assistant_message(noon, usage=_usage(999, 0, 0, 999))])
            (session_dir / "session.v2.jsonl.zstd").write_bytes(self._compress(payload))
            report = token_audit.build_report(
                DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC, zstd_bin=self.zstd
            )
        self.assertEqual(report["agents"]["dsh"]["calls"], 1)
        self.assertEqual(report["agents"]["dsh"]["total_tokens"], 111)
        self.assertTrue(report["complete"])

    def test_corrupt_zstd_input_is_skipped_and_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            session_dir = dsh / "sessions" / "ws" / "session-corrupt"
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "session.v4.jsonl.zstd").write_bytes(b"this is not a zstd frame")
            report = token_audit.build_report(
                DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC, zstd_bin=self.zstd
            )
        self.assertFalse(report["complete"])
        self.assertEqual(report["agents"]["dsh"]["calls"], 0)
        self.assertEqual(report["skipped"]["inputs"], 1)
        detail = report["skipped"]["details"][0]
        self.assertEqual(detail["session"], "session-corrupt")
        self.assertIn("zstd failed", detail["reason"])
        self.assertTrue(any("Skipped 1 unreadable input(s)" in warning for warning in report["warnings"]))
        self.assertTrue(any("No token usage data found" in warning for warning in report["warnings"]))

    def test_cli_subprocess_smoke_against_real_zstd_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            noon = _ms(NOON_UTC)
            expected_day = NOON_UTC.astimezone().date().isoformat()
            session_dir = dsh / "sessions" / "ws" / "session-cli-zstd"
            session_dir.mkdir(parents=True, exist_ok=True)
            payload = self._jsonl([
                _assistant_message(noon, usage=_usage(40, 5, 55, 100)),
            ])
            (session_dir / "session.v4.jsonl.zstd").write_bytes(self._compress(payload))
            env = os.environ.copy()
            env["PYTHONPATH"] = str(SRC_DIR) + os.pathsep + env.get("PYTHONPATH", "")
            completed = subprocess.run(
                [
                    sys.executable, "-m", "agy_dsh_bridge.token_audit",
                    "--date", expected_day,
                    "--antigravity-root", str(agy),
                    "--dsh-home", str(dsh),
                    "--json",
                    "--zstd-bin", self.zstd,
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
                check=False,
            )
        self.assertEqual(completed.returncode, 0, msg=completed.stderr)
        report = json.loads(completed.stdout)
        self.assertEqual(report["agents"]["dsh"]["calls"], 1)
        self.assertEqual(report["agents"]["dsh"]["total_tokens"], 100)
        self.assertEqual(report["agents"]["dsh"]["input_tokens"], 40)
        self.assertEqual(report["agents"]["dsh"]["output_tokens"], 5)
        self.assertEqual(report["agents"]["dsh"]["cache_read_tokens"], 55)
        self.assertTrue(report["complete"])
        self.assertEqual(report["warnings"], [])


class DshMissingZstdTests(unittest.TestCase):
    def test_missing_zstd_skips_only_compressed_inputs_and_warns(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            noon = _ms(NOON_UTC)
            # One plain session remains readable.
            _write_dsh(
                dsh, "ws/session-plain",
                [_assistant_message(noon, usage=_usage(100, 0, 0, 100))],
                filename="session.v1.jsonl",
            )
            # One compressed session cannot be read without zstd.
            compressed = dsh / "sessions" / "ws" / "session-needs-zstd" / "session.v2.jsonl.zstd"
            compressed.parent.mkdir(parents=True, exist_ok=True)
            compressed.write_bytes(b"not actually read without an executable")
            # Make both explicit and env paths invalid; test env precedence via
            # zstd_bin=None and a PATH that cannot find zstd on this fixture.
            bad_zstd = tmp / "missing-zstd-executable"
            with mock.patch.dict(os.environ, {"ZSTD_BIN": str(bad_zstd), "PATH": ""}):
                report = token_audit.build_report(
                    DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC
                )
        dsh_report = report["agents"]["dsh"]
        self.assertEqual(dsh_report["calls"], 1)
        self.assertEqual(dsh_report["total_tokens"], 100)
        self.assertFalse(report["complete"])
        self.assertEqual(report["skipped"]["inputs"], 1)
        self.assertEqual(report["skipped"]["rows"], 0)
        detail = report["skipped"]["details"][0]
        self.assertEqual(detail["source"], "dsh")
        self.assertEqual(detail["kind"], "file")
        self.assertEqual(detail["session"], "session-needs-zstd")
        self.assertIn("zstd executable not found", detail["reason"])
        warnings = report["warnings"]
        self.assertTrue(any("Skipped 1 compressed DSH input" in warning for warning in warnings))
        self.assertTrue(any("zstd executable not found" in warning for warning in warnings))
        self.assertTrue(any("ZSTD_BIN" in warning for warning in warnings))
        self.assertFalse(any("No token usage data found" in warning for warning in warnings))
        human = token_audit.format_report(report)
        self.assertIn("Status: INCOMPLETE", human)
        self.assertIn("Skipped: 1 input(s) and 0 row(s)", human)

    def test_missing_zstd_does_not_fall_back_to_lower_generation_plain_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            noon = _ms(NOON_UTC)
            session_dir = dsh / "sessions" / "ws" / "session-highest"
            session_dir.mkdir(parents=True, exist_ok=True)
            # Highest generation is compressed and unreadable; lower plain
            # generation must NOT be silently used in its place.
            _write_dsh(
                dsh, "ws/session-highest",
                [_assistant_message(noon, usage=_usage(777, 0, 0, 777))],
                filename="session.v1.jsonl",
            )
            (session_dir / "session.v2.jsonl.zstd").write_bytes(b"garbage-not-decompressed")
            report = token_audit.build_report(
                DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC,
                zstd_bin=tmp / "definitely-missing-zstd",
            )
        self.assertFalse(report["complete"])
        self.assertEqual(report["agents"]["dsh"]["calls"], 0)
        self.assertEqual(report["agents"]["dsh"]["total_tokens"], 0)
        self.assertEqual(report["skipped"]["inputs"], 1)
        self.assertEqual(report["skipped"]["details"][0]["session"], "session-highest")
        self.assertIn("zstd executable not found", report["skipped"]["details"][0]["reason"])
        self.assertTrue(any("No token usage data found" in warning for warning in report["warnings"]))

    def test_explicit_bad_zstd_path_is_reported_not_raised(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            agy, dsh = _empty_env(tmp)
            session_dir = dsh / "sessions" / "ws" / "session-explicit"
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "session.v1.jsonl.zstd").write_bytes(b"compressed? no")
            report = token_audit.build_report(
                DAY, antigravity_root=agy, dsh_home=dsh, tz=UTC,
                zstd_bin=tmp / "also-missing-zstd",
            )
        self.assertEqual(report["skipped"]["inputs"], 1)
        self.assertIn("zstd executable not found", report["skipped"]["details"][0]["reason"])
        self.assertFalse(report["complete"])


class CliTests(unittest.TestCase):
    def _fixture(self, tmp: Path) -> tuple[Path, Path]:
        agy, dsh = _empty_env(tmp)
        _write_agy(
            agy,
            "cli-session",
            [
                _planner(
                    when="2026-01-02T12:00:00Z", model="model-cli",
                    input_tokens=100, cache_read_tokens=900, output_tokens=50,
                ),
                _planner(
                    when="2026-01-03T12:00:00Z", model="model-cli",
                    input_tokens=7_000, cache_read_tokens=0, output_tokens=0,
                ),
            ],
        )
        _write_dsh(
            dsh, "ws/session-cli",
            [_assistant_message(_ms(NOON_UTC), usage=_usage(20, 10, 30, 60))],
        )
        return agy, dsh

    @staticmethod
    def _run(argv: list[str]) -> tuple[int, str]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = token_audit.main(argv, tz=UTC)
        return exit_code, output.getvalue()

    def test_cli_json_date_filter_and_privacy(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            agy, dsh = self._fixture(Path(temp))
            code, output = self._run([
                "--date", "2026-01-02",
                "--antigravity-root", str(agy),
                "--dsh-home", str(dsh),
                "--json",
            ])
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertEqual(payload["date"], "2026-01-02")
        self.assertEqual(payload["timezone"], "UTC")
        self.assertTrue(payload["complete"])
        agy_report = payload["agents"]["antigravity"]
        self.assertEqual(agy_report["calls"], 1)
        self.assertEqual(agy_report["total_tokens"], 1_050)
        self.assertEqual(agy_report["prompt_tokens"], 1_000)
        self.assertAlmostEqual(agy_report["cache_hit_pct"], 90.0)
        self.assertEqual(payload["agents"]["dsh"]["calls"], 1)
        self.assertEqual(payload["agents"]["dsh"]["total_tokens"], 60)
        self.assertEqual(payload["totals"]["total_tokens"], 1_110)
        self.assertEqual(payload["warnings"], [])
        self.assertNotIn(SECRET, output)
        self.assertNotIn("Daily token-health report", output)

    def test_cli_human_report_and_date_filter(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            agy, dsh = self._fixture(Path(temp))
            code, output = self._run([
                "--date", "2026-01-02",
                "--antigravity-root", str(agy),
                "--dsh-home", str(dsh),
            ])
        self.assertEqual(code, 0)
        self.assertTrue(output.startswith("Daily token-health report - 2026-01-02 (UTC)"))
        self.assertIn("Antigravity:", output)
        self.assertIn("model-cli", output)
        self.assertIn("1,050", output)
        self.assertIn("total 60", output)
        self.assertIn("All agents:", output)
        # The 2026-01-03 call (7,000 tokens) must be filtered out.
        self.assertNotIn("7,000", output)
        self.assertNotIn(SECRET, output)
        # Human output is not JSON.
        with self.assertRaises(json.JSONDecodeError):
            json.loads(output)

    def test_cli_warns_but_exits_zero_on_missing_roots(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            code, output = self._run([
                "--date", "2026-01-02",
                "--antigravity-root", str(tmp / "missing-agy"),
                "--dsh-home", str(tmp / "missing-dsh"),
                "--json",
            ])
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertFalse(payload["complete"])
        self.assertEqual(payload["skipped"]["inputs"], 2)
        self.assertTrue(payload["warnings"])
        self.assertEqual(payload["totals"]["total_tokens"], 0)

    def test_cli_rejects_invalid_date(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                token_audit.main(["--date", "not-a-date"])
        self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
