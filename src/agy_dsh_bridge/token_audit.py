"""Daily token-health audit from the local raw Antigravity and DSH ledgers.

This module is a read-only, standard-library-only reporting tool. It reads
token-usage metadata (never prompt, message, thinking, or tool content) and
produces either a concise human report or machine-readable JSON.

Inputs
------
Antigravity:
    ``<antigravity-root>/<session>/.system_generated/logs/transcript_full.jsonl``

    ``PLANNER_RESPONSE`` token rows are model calls. ``CHECKPOINT`` token rows
    are system records: they are included in token totals, checkpoint totals,
    session totals, and the checkpoint model-mix bucket, but not in calls,
    prompt statistics, cache-hit rate, or reread factor. Non-token checkpoint
    rows and all other record types are ignored. Error planner rows are kept
    because their tokens were consumed. Model names are metadata labels only.

DSH:
    ``<dsh-home>/sessions/**/session.v<N>.jsonl[.zstd]``

    Only the highest generation in each session directory is read; a plain
    ``.jsonl`` wins a same-generation tie because it needs no external tool.
    ``assistant/message`` contributes its ``data.usage`` once (never the
    duplicated stream chunks). Every nonzero usage chunk in an
    ``assistant/attempt`` contributes once; zero-valued attempt chunks are
    ignored. Other event types are ignored, even if they carry usage-like
    fields. A session's model mix label comes from request/selection metadata
    when available, otherwise ``(unknown)``.

    ``.zstd`` files are decompressed in memory by ``ZSTD_BIN`` (or an explicit
    ``--zstd-bin``), falling back to ``zstd`` on PATH. Missing or failing zstd
    never crashes the report: the affected inputs are skipped and reported.

Accounting
----------
* ``prompt_tokens = input_tokens + cache_read_tokens`` (uncached input plus
  cache reads).
* Antigravity ``total_tokens = input_tokens + cache_read_tokens +
  output_tokens``. Output is gross and includes reasoning.
* DSH uses the reported ``totalTokens`` when present; if ``cacheReadTokens`` is
  absent, the residual ``totalTokens - inputTokens - outputTokens -
  cacheWriteTokens`` is used so the buckets reconcile. If ``totalTokens`` is
  absent it is derived from the buckets. Output is gross.
* Per-agent ``calls`` counts model/usage calls. Antigravity checkpoint rows do
  not add calls. Token totals include every included row (including
  Antigravity checkpoints).
* ``prompt_tokens``, average/median/p90/max prompt, ``cache_hit_pct``, and
  ``reread_factor`` are on a model-call basis. Prompt distribution uses
  nearest-rank p90. ``cache_hit_pct`` is cache reads divided by prompt tokens.
* ``reread_factor = prompt_tokens / sum(session peak_prompt)``; a session's peak
  prompt is its largest model-call prompt. It is ``null`` when there is no
  positive peak.
* Session ``share_pct`` is the session's share of the agent's ``total_tokens``.
  Sessions and models are sorted by total tokens (then name).
* Numbers shown in the report are rounded to two decimals. Warning checks use
  the unrounded values.

Review triggers (soft warnings; exit status stays 0)
----------------------------------------------------
* Antigravity average prompt per call > 100,000 tokens.
* Any Antigravity session > 10,000,000 total tokens.
* An agent's reread factor > 15x.
* More than 10% of Antigravity model calls have a per-call cache hit < 80%
  (calls with a zero prompt cannot have a hit rate and are not counted as
  low-hit calls).
* No token data was found for the selected day.
* Inputs were skipped or rows were unreadable/malformed; ``complete`` is then
  false and ``skipped.details`` records the reason and session (never content).

CLI examples (run from the repository root; placeholders only)
---------------------------------------------------------------
::

    PYTHONPATH=src python -m agy_dsh_bridge.token_audit --date 2026-01-15
    PYTHONPATH=src python -m agy_dsh_bridge.token_audit --date 2026-01-15 --json
    PYTHONPATH=src python -m agy_dsh_bridge.token_audit \\
        --antigravity-root "/path/to/antigravity/brain" \\
        --dsh-home "/path/to/dsh-home" --zstd-bin "/path/to/zstd"

Defaults are ``~/.gemini/antigravity/brain`` for ``--antigravity-root``,
``~/.dsh`` for ``--dsh-home``, today's local calendar date for ``--date``, and
the local UTC offset for day boundaries. Python 3.10+ standard library only.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, timezone, tzinfo
from pathlib import Path
from statistics import median
from typing import Any, Iterable, Mapping, Sequence


SCHEMA_VERSION = "agy-dsh-token-health/v1"

AGENT_ANTIGRAVITY = "antigravity"
AGENT_DSH = "dsh"
AGENT_ORDER = (AGENT_ANTIGRAVITY, AGENT_DSH)
AGENT_LABELS = {AGENT_ANTIGRAVITY: "Antigravity", AGENT_DSH: "DSH"}

ANTIGRAVITY_AVG_PROMPT_WARN = 100_000
ANTIGRAVITY_SESSION_TOTAL_WARN = 10_000_000
REREAD_FACTOR_WARN = 15.0
LOW_CACHE_HIT_PCT = 80
LOW_CACHE_HIT_CALL_SHARE_WARN_PCT = 10.0

CHECKPOINT_MODEL_KEY = "(checkpoint/no-model)"
UNKNOWN_MODEL_KEY = "(unknown)"
TOP_SESSIONS_IN_HUMAN_REPORT = 10
ZSTD_TIMEOUT_SECONDS = 120

_ANTIGRAVITY_TOKEN_KEYS = ("input_tokens", "cache_read_tokens", "output_tokens")
_DSH_USAGE_KEYS = (
    "inputTokens",
    "outputTokens",
    "cacheReadTokens",
    "cacheWriteTokens",
    "totalTokens",
)
_DSH_SESSION_FILE_RE = re.compile(r"^session\.v(\d+)\.jsonl(\.zstd)?$")


@dataclass(frozen=True)
class UsageRecord:
    """One normalized token-usage record. Contains metadata only."""

    source: str
    session: str
    model: str | None
    input_tokens: int
    cache_read_tokens: int
    output_tokens: int
    total_tokens: int
    kind: str = "call"  # "call" or "checkpoint"

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens


@dataclass(frozen=True)
class _DshCandidate:
    path: Path
    generation: int
    compressed: bool


class _InputError(Exception):
    """A single input could not be read; the message is safe to show."""


# ---------------------------------------------------------------------------
# Small parsing helpers


def _nonnegative_int(value: object) -> int | None:
    """Return a non-negative integer, accepting integral JSON floats."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and math.isfinite(value) and value >= 0 and value.is_integer():
        return int(value)
    return None


def _count_or_zero(value: object) -> int:
    if value is None:
        return 0
    parsed = _nonnegative_int(value)
    if parsed is None:
        raise ValueError("invalid token count")
    return parsed


def _clean_model(value: object) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text
    return None


def _iso_date_in_timezone(value: str, tz: tzinfo) -> date:
    """Parse an ISO timestamp; a naive timestamp is treated as UTC."""
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("invalid timestamp") from exc
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    try:
        return stamp.astimezone(tz).date()
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError("timestamp out of range") from exc


def _epoch_ms_date_in_timezone(value: object, tz: tzinfo) -> date:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("invalid epoch milliseconds")
    if not math.isfinite(value):
        raise ValueError("invalid epoch milliseconds")
    try:
        return datetime.fromtimestamp(value / 1000.0, tz=tz).date()
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError("epoch milliseconds out of range") from exc


def _resolve_zstd_bin(explicit: str | os.PathLike[str] | None = None) -> str | None:
    """Precedence: explicit --zstd-bin, then ZSTD_BIN, then PATH."""
    if explicit is not None:
        text = os.fspath(explicit).strip()
        if text:
            return text
    env_value = os.environ.get("ZSTD_BIN", "").strip()
    if env_value:
        return env_value
    return shutil.which("zstd")


def _local_timezone() -> tzinfo:
    local = datetime.now().astimezone().tzinfo
    return local if local is not None else timezone.utc


def _timezone_label(tz: tzinfo) -> str:
    label = str(tz).strip()
    return label or "local"


def _percent(part: int, whole: int) -> float:
    if whole <= 0:
        return 0.0
    return round(100.0 * part / whole, 2)


def _ratio(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 2)


# ---------------------------------------------------------------------------
# Antigravity parsing


def _parse_antigravity_lines(
    lines: Iterable[str],
    *,
    session: str,
    day: date,
    tz: tzinfo,
) -> tuple[list[UsageRecord], int]:
    """Parse transcript lines into records for one local day.

    Returns ``(records, malformed_row_count)``. Only token-bearing planner
    responses and checkpoints are candidates; content fields are never read.
    """
    records: list[UsageRecord] = []
    skipped_rows = 0

    for raw_line in lines:
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line)
        except (json.JSONDecodeError, ValueError):
            skipped_rows += 1
            continue
        if not isinstance(row, dict):
            skipped_rows += 1
            continue

        row_type = row.get("type")
        if row_type not in ("PLANNER_RESPONSE", "CHECKPOINT"):
            continue

        raw_values = [row.get(key) for key in _ANTIGRAVITY_TOKEN_KEYS]
        if all(value is None for value in raw_values):
            # A metadata-only CHECKPOINT (or an unfinished response) has no
            # usage to account for; it is not a malformed token row.
            continue

        try:
            input_tokens = _count_or_zero(raw_values[0])
            cache_read_tokens = _count_or_zero(raw_values[1])
            output_tokens = _count_or_zero(raw_values[2])
            created_at = row.get("created_at")
            if not isinstance(created_at, str) or not created_at.strip():
                raise ValueError("missing created_at")
            row_day = _iso_date_in_timezone(created_at, tz)
        except (ValueError, OverflowError, OSError):
            skipped_rows += 1
            continue

        if row_day != day:
            continue

        kind = "call" if row_type == "PLANNER_RESPONSE" else "checkpoint"
        model = _clean_model(row.get("model")) if kind == "call" else None
        records.append(
            UsageRecord(
                source=AGENT_ANTIGRAVITY,
                session=session,
                model=model,
                input_tokens=input_tokens,
                cache_read_tokens=cache_read_tokens,
                output_tokens=output_tokens,
                total_tokens=input_tokens + cache_read_tokens + output_tokens,
                kind=kind,
            )
        )

    return records, skipped_rows


def _read_antigravity(
    root: Path,
    *,
    day: date,
    tz: tzinfo,
) -> tuple[list[UsageRecord], list[dict[str, str]], int]:
    records: list[UsageRecord] = []
    details: list[dict[str, str]] = []
    skipped_rows = 0

    if not root.exists():
        details.append({"source": AGENT_ANTIGRAVITY, "kind": "root", "reason": "not found"})
        return records, details, skipped_rows
    if not root.is_dir():
        details.append({"source": AGENT_ANTIGRAVITY, "kind": "root", "reason": "not a directory"})
        return records, details, skipped_rows

    try:
        paths = sorted(root.glob("*/.system_generated/logs/transcript_full.jsonl"))
    except OSError as exc:
        details.append(
            {"source": AGENT_ANTIGRAVITY, "kind": "root", "reason": f"unreadable ({type(exc).__name__})"}
        )
        return records, details, skipped_rows

    for path in paths:
        try:
            session = path.parents[2].name
        except IndexError:
            session = "unknown"
        try:
            with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
                parsed, bad_rows = _parse_antigravity_lines(handle, session=session, day=day, tz=tz)
        except OSError as exc:
            details.append(
                {
                    "source": AGENT_ANTIGRAVITY,
                    "kind": "file",
                    "session": session,
                    "reason": f"unreadable ({type(exc).__name__})",
                }
            )
            continue
        records.extend(parsed)
        skipped_rows += bad_rows

    return records, details, skipped_rows


# ---------------------------------------------------------------------------
# DSH parsing


def _optional_usage_int(usage: Mapping[str, Any], key: str) -> int | None:
    if key not in usage or usage.get(key) is None:
        return None
    parsed = _nonnegative_int(usage.get(key))
    if parsed is None:
        raise ValueError(f"invalid {key}")
    return parsed


def _parse_dsh_usage(usage: object) -> tuple[int, int, int, int] | None:
    """Normalize a DSH usage object to (input, output, cache_read, total).

    Returns None for an empty usage object (nothing to include). Raises
    ValueError for a malformed or internally inconsistent usage object.
    """
    if not isinstance(usage, dict):
        raise ValueError("usage is not an object")
    if not any(usage.get(key) is not None for key in _DSH_USAGE_KEYS):
        return None

    input_tokens = _optional_usage_int(usage, "inputTokens")
    output_tokens = _optional_usage_int(usage, "outputTokens")
    cache_read_tokens = _optional_usage_int(usage, "cacheReadTokens")
    cache_write_tokens = _optional_usage_int(usage, "cacheWriteTokens")
    total_tokens = _optional_usage_int(usage, "totalTokens")

    if input_tokens is None:
        input_tokens = 0
    if output_tokens is None:
        output_tokens = 0
    if cache_write_tokens is None:
        cache_write_tokens = 0

    if total_tokens is None:
        if cache_read_tokens is None:
            cache_read_tokens = 0
        return (
            input_tokens,
            output_tokens,
            cache_read_tokens,
            input_tokens + cache_read_tokens + cache_write_tokens + output_tokens,
        )

    base = input_tokens + output_tokens + cache_write_tokens
    if total_tokens < base:
        raise ValueError(
            "totalTokens is smaller than inputTokens + outputTokens + cacheWriteTokens"
        )
    if cache_read_tokens is None:
        # Retried/early usage can omit cacheReadTokens while totalTokens is
        # authoritative; the residual is the cache-read component.
        cache_read_tokens = total_tokens - base
    elif total_tokens < base + cache_read_tokens:
        raise ValueError("totalTokens is smaller than its component buckets")

    return input_tokens, output_tokens, cache_read_tokens, total_tokens


def _collect_stream_usages(value: object) -> list[dict[str, Any]]:
    """Recursively collect usage objects embedded in an attempt stream."""
    found: list[dict[str, Any]] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for key, child in node.items():
                if key == "usage" and isinstance(child, dict):
                    found.append(child)
                else:
                    walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(value)
    return found


def _parse_dsh_lines(
    lines: Iterable[str],
    *,
    session: str,
    day: date,
    tz: tzinfo,
) -> tuple[list[UsageRecord], int]:
    """Parse DSH session-log lines into usage records for one local day."""
    records: list[UsageRecord] = []
    skipped_rows = 0
    context_model: str | None = None
    selection_model: str | None = None

    for raw_line in lines:
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line)
        except (json.JSONDecodeError, ValueError):
            skipped_rows += 1
            continue
        if not isinstance(row, dict):
            skipped_rows += 1
            continue

        event_type = row.get("type")
        data = row.get("data")
        if not isinstance(data, dict):
            data = {}

        if event_type == "request/context":
            context_model = _clean_model(data.get("model")) or context_model
            continue
        if event_type == "model/selection":
            selection_model = _clean_model(data.get("model")) or selection_model
            continue
        if event_type not in ("assistant/message", "assistant/attempt"):
            continue

        message = data.get("message")
        message_model = _clean_model(message.get("model")) if isinstance(message, dict) else None
        model_hint = (
            _clean_model(row.get("model"))
            or _clean_model(data.get("model"))
            or message_model
        )
        fallback_model = model_hint or context_model or selection_model

        if event_type == "assistant/message":
            usage = data.get("usage")
            if usage is None:
                continue
            if not isinstance(usage, dict):
                skipped_rows += 1
                continue
            try:
                event_day = _epoch_ms_date_in_timezone(row.get("time"), tz)
            except ValueError:
                skipped_rows += 1
                continue
            if event_day != day:
                continue
            try:
                parsed_usage = _parse_dsh_usage(usage)
            except ValueError:
                skipped_rows += 1
                continue
            if parsed_usage is None:
                continue
            input_tokens, output_tokens, cache_read_tokens, total_tokens = parsed_usage
            model = fallback_model or _clean_model(usage.get("model"))
            records.append(
                UsageRecord(
                    source=AGENT_DSH,
                    session=session,
                    model=model,
                    input_tokens=input_tokens,
                    cache_read_tokens=cache_read_tokens,
                    output_tokens=output_tokens,
                    total_tokens=total_tokens,
                    kind="call",
                )
            )
            continue

        # assistant/attempt: include every nonzero usage chunk exactly once.
        direct_usage = data.get("usage")
        if isinstance(direct_usage, dict) and direct_usage:
            usages: list[dict[str, Any]] = [direct_usage]
        elif direct_usage is None or (isinstance(direct_usage, dict) and not direct_usage):
            usages = _collect_stream_usages(data.get("stream"))
        else:
            try:
                event_day = _epoch_ms_date_in_timezone(row.get("time"), tz)
            except ValueError:
                skipped_rows += 1
                continue
            if event_day != day:
                continue
            skipped_rows += 1
            continue
        if not usages:
            continue

        try:
            event_day = _epoch_ms_date_in_timezone(row.get("time"), tz)
        except ValueError:
            skipped_rows += 1
            continue
        if event_day != day:
            continue

        nonzero_usages: list[tuple[int, int, int, int]] = []
        for usage in usages:
            try:
                parsed_usage = _parse_dsh_usage(usage)
            except ValueError:
                skipped_rows += 1
                continue
            if parsed_usage is None:
                continue
            if parsed_usage[3] == 0:
                # Zero-valued attempt chunks are placeholders, not calls.
                continue
            nonzero_usages.append(parsed_usage)
        if not nonzero_usages:
            continue

        for input_tokens, output_tokens, cache_read_tokens, total_tokens in nonzero_usages:
            records.append(
                UsageRecord(
                    source=AGENT_DSH,
                    session=session,
                    model=fallback_model,
                    input_tokens=input_tokens,
                    cache_read_tokens=cache_read_tokens,
                    output_tokens=output_tokens,
                    total_tokens=total_tokens,
                    kind="call",
                )
            )

    return records, skipped_rows


def _select_dsh_files(sessions_root: Path) -> list[tuple[str, _DshCandidate]]:
    """Return (session-id, highest-generation candidate) per session dir."""
    grouped: dict[Path, list[_DshCandidate]] = {}
    for path in sessions_root.rglob("session.v*"):
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        match = _DSH_SESSION_FILE_RE.match(path.name)
        if not match:
            continue
        candidate = _DshCandidate(
            path=path,
            generation=int(match.group(1)),
            compressed=match.group(2) is not None,
        )
        grouped.setdefault(path.parent, []).append(candidate)

    selected: list[tuple[str, _DshCandidate]] = []
    for parent, candidates in grouped.items():
        # Highest generation wins; on an exact tie prefer plain JSONL (1 > 0).
        best = max(candidates, key=lambda item: (item.generation, 0 if item.compressed else 1))
        selected.append((parent.name, best))
    selected.sort(key=lambda item: (item[0], str(item[1].path)))
    return selected


def _load_dsh_text(path: Path, *, compressed: bool, zstd_bin: str | None) -> str:
    if compressed:
        if not zstd_bin:
            raise _InputError("zstd executable not found (install zstd or set ZSTD_BIN)")
        try:
            completed = subprocess.run(
                [zstd_bin, "-dc", str(path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=ZSTD_TIMEOUT_SECONDS,
                check=False,
            )
        except FileNotFoundError as exc:
            raise _InputError("zstd executable not found") from exc
        except subprocess.TimeoutExpired as exc:
            raise _InputError("zstd timed out") from exc
        except OSError as exc:
            raise _InputError(f"zstd could not be run ({type(exc).__name__})") from exc
        if completed.returncode != 0:
            raise _InputError(f"zstd failed with exit code {completed.returncode}")
        raw_bytes = completed.stdout
    else:
        try:
            raw_bytes = path.read_bytes()
        except OSError as exc:
            raise _InputError(f"unreadable ({type(exc).__name__})") from exc
    return raw_bytes.decode("utf-8-sig", errors="replace")


def _read_dsh(
    dsh_home: Path,
    *,
    day: date,
    tz: tzinfo,
    zstd_bin: str | os.PathLike[str] | None,
) -> tuple[list[UsageRecord], list[dict[str, str]], int]:
    records: list[UsageRecord] = []
    details: list[dict[str, str]] = []
    skipped_rows = 0
    sessions_root = dsh_home / "sessions"

    if not sessions_root.exists():
        details.append({"source": AGENT_DSH, "kind": "root", "reason": "not found"})
        return records, details, skipped_rows
    if not sessions_root.is_dir():
        details.append({"source": AGENT_DSH, "kind": "root", "reason": "not a directory"})
        return records, details, skipped_rows

    try:
        selected = _select_dsh_files(sessions_root)
    except OSError as exc:
        details.append(
            {"source": AGENT_DSH, "kind": "root", "reason": f"unreadable ({type(exc).__name__})"}
        )
        return records, details, skipped_rows

    resolved_zstd = _resolve_zstd_bin(zstd_bin)
    for session, candidate in selected:
        try:
            text = _load_dsh_text(
                candidate.path,
                compressed=candidate.compressed,
                zstd_bin=resolved_zstd,
            )
        except _InputError as exc:
            details.append(
                {
                    "source": AGENT_DSH,
                    "kind": "file",
                    "session": session,
                    "reason": str(exc),
                }
            )
            continue
        parsed, bad_rows = _parse_dsh_lines(text.splitlines(), session=session, day=day, tz=tz)
        records.extend(parsed)
        skipped_rows += bad_rows

    return records, details, skipped_rows


# ---------------------------------------------------------------------------
# Aggregation


def _prompt_stats(prompts: Sequence[int]) -> tuple[float | None, float | None, float | None, int | None]:
    """Return (avg, median, nearest-rank p90, max); all None when empty."""
    if not prompts:
        return None, None, None, None
    ordered = sorted(prompts)
    count = len(ordered)
    p90_index = max(0, math.ceil(0.9 * count) - 1)
    return (
        round(sum(ordered) / count, 2),
        round(float(median(ordered)), 2),
        float(ordered[p90_index]),
        ordered[-1],
    )


def _aggregate_agent(records: Iterable[UsageRecord]) -> dict[str, Any]:
    """Aggregate normalized records for one agent. Pure function."""
    all_records = list(records)
    call_records = [record for record in all_records if record.kind == "call"]
    checkpoint_records = [record for record in all_records if record.kind == "checkpoint"]

    total_input = sum(record.input_tokens for record in all_records)
    total_output = sum(record.output_tokens for record in all_records)
    total_cache = sum(record.cache_read_tokens for record in all_records)
    total_tokens = sum(record.total_tokens for record in all_records)

    prompts = [record.prompt_tokens for record in call_records]
    prompt_tokens = sum(prompts)
    call_cache = sum(record.cache_read_tokens for record in call_records)
    avg_prompt, median_prompt, p90_prompt, max_prompt = _prompt_stats(prompts)

    low_hit_calls = sum(
        1
        for record in call_records
        if record.prompt_tokens > 0
        and record.cache_read_tokens * 100 < record.prompt_tokens * LOW_CACHE_HIT_PCT
    )
    call_count = len(call_records)

    session_aggs: dict[str, dict[str, int]] = {}
    for record in all_records:
        bucket = session_aggs.setdefault(
            record.session,
            {
                "calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "total_tokens": 0,
                "prompt_tokens": 0,
                "peak_prompt": 0,
            },
        )
        bucket["input_tokens"] += record.input_tokens
        bucket["output_tokens"] += record.output_tokens
        bucket["cache_read_tokens"] += record.cache_read_tokens
        bucket["total_tokens"] += record.total_tokens
        if record.kind == "call":
            prompt = record.prompt_tokens
            bucket["calls"] += 1
            bucket["prompt_tokens"] += prompt
            if prompt > bucket["peak_prompt"]:
                bucket["peak_prompt"] = prompt

    session_rows: list[dict[str, Any]] = []
    for session_id, bucket in sorted(
        session_aggs.items(), key=lambda item: (-item[1]["total_tokens"], item[0])
    ):
        session_rows.append(
            {
                "id": session_id,
                "calls": bucket["calls"],
                "input_tokens": bucket["input_tokens"],
                "output_tokens": bucket["output_tokens"],
                "cache_read_tokens": bucket["cache_read_tokens"],
                "total_tokens": bucket["total_tokens"],
                "prompt_tokens": bucket["prompt_tokens"],
                "peak_prompt": bucket["peak_prompt"],
                "avg_prompt": round(bucket["prompt_tokens"] / bucket["calls"], 2)
                if bucket["calls"]
                else None,
                "cache_hit_pct": _percent(bucket["cache_read_tokens"], bucket["prompt_tokens"]),
                "reread_factor": _ratio(bucket["prompt_tokens"], bucket["peak_prompt"]),
                "share_pct": _percent(bucket["total_tokens"], total_tokens),
            }
        )

    peak_sum = sum(row["peak_prompt"] for row in session_rows)
    reread_factor = _ratio(prompt_tokens, peak_sum)

    model_aggs: dict[str, dict[str, int]] = {}
    for record in all_records:
        if record.kind == "checkpoint":
            model_key = CHECKPOINT_MODEL_KEY
        else:
            model_key = record.model or UNKNOWN_MODEL_KEY
        bucket = model_aggs.setdefault(
            model_key,
            {
                "calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "total_tokens": 0,
            },
        )
        if record.kind == "call":
            bucket["calls"] += 1
        bucket["input_tokens"] += record.input_tokens
        bucket["output_tokens"] += record.output_tokens
        bucket["cache_read_tokens"] += record.cache_read_tokens
        bucket["total_tokens"] += record.total_tokens

    model_mix: dict[str, dict[str, Any]] = {}
    for model_key, bucket in sorted(
        model_aggs.items(), key=lambda item: (-item[1]["total_tokens"], item[0])
    ):
        model_mix[model_key] = {
            "calls": bucket["calls"],
            "input_tokens": bucket["input_tokens"],
            "output_tokens": bucket["output_tokens"],
            "cache_read_tokens": bucket["cache_read_tokens"],
            "total_tokens": bucket["total_tokens"],
            "share_pct": _percent(bucket["total_tokens"], total_tokens),
        }

    checkpoint_tokens = {
        "input_tokens": sum(record.input_tokens for record in checkpoint_records),
        "output_tokens": sum(record.output_tokens for record in checkpoint_records),
        "cache_read_tokens": sum(record.cache_read_tokens for record in checkpoint_records),
        "total_tokens": sum(record.total_tokens for record in checkpoint_records),
    }

    return {
        "calls": call_count,
        "input_tokens": total_input,
        "output_tokens": total_output,
        "cache_read_tokens": total_cache,
        "total_tokens": total_tokens,
        "prompt_tokens": prompt_tokens,
        "avg_prompt": avg_prompt,
        "median_prompt": median_prompt,
        "p90_prompt": p90_prompt,
        "max_prompt": max_prompt,
        "cache_hit_pct": _percent(call_cache, prompt_tokens),
        "low_cache_hit_calls": low_hit_calls,
        "low_cache_hit_call_pct": _percent(low_hit_calls, call_count),
        "reread_factor": reread_factor,
        "session_peak_prompt_sum": peak_sum,
        "session_count": len(session_rows),
        "sessions": session_rows,
        "model_mix": model_mix,
        "checkpoint_count": len(checkpoint_records),
        "checkpoint_tokens": checkpoint_tokens,
    }


# ---------------------------------------------------------------------------
# Warnings and report assembly


def _build_warnings(report: Mapping[str, Any]) -> list[str]:
    warnings: list[str] = []
    agents = report["agents"]
    antigravity = agents[AGENT_ANTIGRAVITY]

    if antigravity["calls"]:
        avg_prompt = antigravity["prompt_tokens"] / antigravity["calls"]
        if avg_prompt > ANTIGRAVITY_AVG_PROMPT_WARN:
            warnings.append(
                f"Antigravity average prompt {avg_prompt:,.0f} exceeds "
                f"{ANTIGRAVITY_AVG_PROMPT_WARN:,} tokens/call."
            )

    oversized_sessions = [
        session
        for session in antigravity["sessions"]
        if session["total_tokens"] > ANTIGRAVITY_SESSION_TOTAL_WARN
    ]
    if oversized_sessions:
        largest = oversized_sessions[0]
        if len(oversized_sessions) == 1:
            warnings.append(
                f"Antigravity session {largest['id']} total_tokens "
                f"{largest['total_tokens']:,} exceeds {ANTIGRAVITY_SESSION_TOTAL_WARN:,}."
            )
        else:
            warnings.append(
                f"Antigravity: {len(oversized_sessions)} sessions exceed "
                f"{ANTIGRAVITY_SESSION_TOTAL_WARN:,} total_tokens (largest "
                f"{largest['id']}: {largest['total_tokens']:,})."
            )

    for agent_key in AGENT_ORDER:
        agent = agents[agent_key]
        peak_sum = agent["session_peak_prompt_sum"]
        if peak_sum > 0:
            reread = agent["prompt_tokens"] / peak_sum
            if reread > REREAD_FACTOR_WARN:
                warnings.append(
                    f"{AGENT_LABELS[agent_key]} reread_factor {reread:,.2f}x exceeds "
                    f"{REREAD_FACTOR_WARN:g}x (prompt tokens divided by sum of session peak prompts)."
                )

    if antigravity["calls"] > 0:
        low_calls = antigravity["low_cache_hit_calls"]
        low_share_pct = 100.0 * low_calls / antigravity["calls"]
        if low_share_pct > LOW_CACHE_HIT_CALL_SHARE_WARN_PCT:
            warnings.append(
                f"Antigravity: {low_calls:,} of {antigravity['calls']:,} model calls "
                f"({low_share_pct:.1f}%) have per-call cache hit <{LOW_CACHE_HIT_PCT}%, "
                f"exceeding the {LOW_CACHE_HIT_CALL_SHARE_WARN_PCT:g}% review trigger."
            )

    skipped = report["skipped"]
    missing_sources: set[str] = set()
    zstd_missing = 0
    other_skipped = 0
    for detail in skipped["details"]:
        if detail["kind"] == "root" and detail["reason"] == "not found":
            missing_sources.add(detail["source"])
        elif detail["kind"] == "file" and "zstd executable not found" in detail["reason"]:
            zstd_missing += 1
        else:
            other_skipped += 1

    for agent_key in AGENT_ORDER:
        if agent_key in missing_sources:
            warnings.append(
                f"{AGENT_LABELS[agent_key]} input root not found (skipped); "
                f"no {AGENT_LABELS[agent_key]} data could be read."
            )
    if zstd_missing:
        warnings.append(
            f"Skipped {zstd_missing} compressed DSH input(s): zstd executable not found "
            "(install zstd or set ZSTD_BIN)."
        )
    if other_skipped:
        warnings.append(
            f"Skipped {other_skipped} unreadable input(s); the report is incomplete "
            "(see skipped.details)."
        )
    if skipped["rows"]:
        warnings.append(
            f"Skipped {skipped['rows']} malformed row(s); the report may be incomplete."
        )

    totals = report["totals"]
    if totals["calls"] == 0 and totals["total_tokens"] == 0:
        warnings.append(
            f"No token usage data found for {report['date']} ({report['timezone']})."
        )

    return warnings


def _assemble_report(
    *,
    day: date,
    tz: tzinfo,
    records_by_agent: Mapping[str, Iterable[UsageRecord]],
    skipped_details: list[dict[str, str]],
    skipped_rows: int,
) -> dict[str, Any]:
    agent_reports = {
        agent_key: _aggregate_agent(records_by_agent.get(agent_key, ()))
        for agent_key in AGENT_ORDER
    }
    total_keys = ("calls", "input_tokens", "output_tokens", "cache_read_tokens", "total_tokens")
    totals = {
        key: sum(agent_reports[agent_key][key] for agent_key in AGENT_ORDER)
        for key in total_keys
    }
    report: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "date": day.isoformat(),
        "timezone": _timezone_label(tz),
        "complete": not skipped_details and skipped_rows == 0,
        "warnings": [],
        "totals": totals,
        "agents": agent_reports,
        "skipped": {
            "inputs": len(skipped_details),
            "rows": skipped_rows,
            "details": skipped_details,
        },
    }
    report["warnings"] = _build_warnings(report)
    return report


def build_report(
    day: date,
    *,
    antigravity_root: str | os.PathLike[str] | None = None,
    dsh_home: str | os.PathLike[str] | None = None,
    tz: tzinfo | None = None,
    zstd_bin: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Read both raw ledgers for one local calendar day and return JSON data.

    ``tz`` defaults to the machine's current local UTC offset. Tests should
    pass ``datetime.timezone.utc`` (or another explicit tzinfo) for
    deterministic day boundaries. No file content is copied into the result.
    """
    if tz is None:
        tz = _local_timezone()
    agy_root = (
        Path(antigravity_root)
        if antigravity_root is not None
        else Path.home() / ".gemini" / "antigravity" / "brain"
    )
    dsh_root = Path(dsh_home) if dsh_home is not None else Path.home() / ".dsh"

    agy_records, agy_details, agy_bad_rows = _read_antigravity(agy_root, day=day, tz=tz)
    dsh_records, dsh_details, dsh_bad_rows = _read_dsh(
        dsh_root, day=day, tz=tz, zstd_bin=zstd_bin
    )
    return _assemble_report(
        day=day,
        tz=tz,
        records_by_agent={AGENT_ANTIGRAVITY: agy_records, AGENT_DSH: dsh_records},
        skipped_details=agy_details + dsh_details,
        skipped_rows=agy_bad_rows + dsh_bad_rows,
    )


# ---------------------------------------------------------------------------
# Human-readable report


def _fmt_optional(value: float | None, pattern: str = ",.2f") -> str:
    return "n/a" if value is None else format(value, pattern)


def _fmt_reread(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.2f}x"


def format_report(report: Mapping[str, Any]) -> str:
    """Render a built report as a concise, metadata-only human summary."""
    lines: list[str] = []
    lines.append(f"Daily token-health report - {report['date']} ({report['timezone']})")
    status = "complete" if report["complete"] else "INCOMPLETE - some inputs or rows were skipped"
    lines.append(f"Status: {status}")
    warnings = report["warnings"]
    lines.append(f"Warnings ({len(warnings)}):")
    if warnings:
        for warning in warnings:
            lines.append(f"  - {warning}")
    else:
        lines.append("  - none")
    lines.append("")

    for agent_key in AGENT_ORDER:
        agent = report["agents"][agent_key]
        lines.append(f"{AGENT_LABELS[agent_key]}:")
        if agent["calls"] == 0 and agent["total_tokens"] == 0:
            lines.append("  no token usage on this day")
            lines.append("")
            continue

        call_note = f"  Calls: {agent['calls']:,}"
        if agent["checkpoint_count"]:
            call_note += (
                f" (+ {agent['checkpoint_count']:,} checkpoint record(s), "
                "included in tokens only)"
            )
        lines.append(call_note)
        lines.append(
            f"  Tokens: input {agent['input_tokens']:,} | output (gross, incl. reasoning) "
            f"{agent['output_tokens']:,} | cache read {agent['cache_read_tokens']:,} | "
            f"total {agent['total_tokens']:,}"
        )
        if agent["checkpoint_count"]:
            checkpoints = agent["checkpoint_tokens"]
            lines.append(
                f"  Checkpoints: {agent['checkpoint_count']:,} record(s) | input "
                f"{checkpoints['input_tokens']:,} | output {checkpoints['output_tokens']:,} | "
                f"cache read {checkpoints['cache_read_tokens']:,} | total "
                f"{checkpoints['total_tokens']:,}"
            )
        if agent["calls"]:
            lines.append(
                f"  Prompt/call: avg {_fmt_optional(agent['avg_prompt'])} | median "
                f"{_fmt_optional(agent['median_prompt'])} | p90 "
                f"{_fmt_optional(agent['p90_prompt'])} | max {agent['max_prompt']:,}"
            )
            lines.append(f"  Prompt tokens (model calls): {agent['prompt_tokens']:,}")
            lines.append(
                f"  Cache hit: {agent['cache_hit_pct']:.2f}% | calls with hit "
                f"<{LOW_CACHE_HIT_PCT}%: {agent['low_cache_hit_calls']:,} "
                f"({agent['low_cache_hit_call_pct']:.2f}%)"
            )
            lines.append(
                f"  Reread factor: {_fmt_reread(agent['reread_factor'])} "
                f"(sum of session peak prompts: {agent['session_peak_prompt_sum']:,})"
            )
        else:
            lines.append("  Prompt/call: n/a (no model calls)")

        lines.append("  Models:")
        if agent["model_mix"]:
            for model_name, model in agent["model_mix"].items():
                lines.append(
                    f"    {model_name}: calls {model['calls']:,} | input "
                    f"{model['input_tokens']:,} | output {model['output_tokens']:,} | cache read "
                    f"{model['cache_read_tokens']:,} | total {model['total_tokens']:,} "
                    f"({model['share_pct']:.2f}%)"
                )
        else:
            lines.append("    none")

        lines.append(f"  Sessions ({agent['session_count']}):")
        for session in agent["sessions"][:TOP_SESSIONS_IN_HUMAN_REPORT]:
            lines.append(
                f"    {session['id']}: calls {session['calls']:,} | total "
                f"{session['total_tokens']:,} ({session['share_pct']:.2f}%) | prompt "
                f"{session['prompt_tokens']:,} | peak {session['peak_prompt']:,} | reread "
                f"{_fmt_reread(session['reread_factor'])}"
            )
        remaining = len(agent["sessions"]) - TOP_SESSIONS_IN_HUMAN_REPORT
        if remaining > 0:
            lines.append(f"    ... and {remaining:,} more session(s) in the JSON report")
        lines.append("")

    totals = report["totals"]
    lines.append("All agents:")
    lines.append(f"  Calls: {totals['calls']:,}")
    lines.append(
        f"  Tokens: input {totals['input_tokens']:,} | output (gross, incl. reasoning) "
        f"{totals['output_tokens']:,} | cache read {totals['cache_read_tokens']:,} | "
        f"total {totals['total_tokens']:,}"
    )
    skipped = report["skipped"]
    if skipped["inputs"] or skipped["rows"]:
        lines.append(
            f"  Skipped: {skipped['inputs']:,} input(s) and {skipped['rows']:,} row(s); "
            "see warnings/JSON details"
        )
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# CLI


def _parse_cli_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a date in YYYY-MM-DD form") from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-dsh-audit",
        description=(
            "Daily token-health audit from local Antigravity and DSH raw ledgers. "
            "Emits aggregate usage metadata only; never prompt/message content."
        ),
    )
    parser.add_argument(
        "--date",
        type=_parse_cli_date,
        default=None,
        metavar="YYYY-MM-DD",
        help="local calendar day to audit (default: today in local time)",
    )
    parser.add_argument(
        "--antigravity-root",
        type=Path,
        default=None,
        metavar="DIR",
        help="Antigravity brain directory (default: ~/.gemini/antigravity/brain)",
    )
    parser.add_argument(
        "--dsh-home",
        type=Path,
        default=None,
        metavar="DIR",
        help="DSH home containing sessions/ (default: ~/.dsh)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON instead of the human report",
    )
    parser.add_argument(
        "--zstd-bin",
        default=None,
        metavar="PATH",
        help="zstd executable for .zstd DSH logs (default: ZSTD_BIN env, then zstd on PATH)",
    )
    return parser


def main(argv: Sequence[str] | None = None, *, tz: tzinfo | None = None) -> int:
    """CLI entry point. Soft warnings do not change the exit status (0)."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    active_tz = tz if tz is not None else _local_timezone()
    day = args.date if args.date is not None else datetime.now(active_tz).date()
    report = build_report(
        day,
        antigravity_root=args.antigravity_root,
        dsh_home=args.dsh_home,
        tz=active_tz,
        zstd_bin=args.zstd_bin,
    )
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=True, sort_keys=False))
    else:
        print(format_report(report), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
