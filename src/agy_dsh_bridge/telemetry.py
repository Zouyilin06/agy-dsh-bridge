"""Live telemetry, logging, and status reconciliation for DSH workers.

Uses only the Python standard library.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_dsh_bridge.discovery import is_pid_alive, resolve_logs_dir

STALL_WARN_SECONDS = 45
MAX_LOG_CHARS = 24000
MAX_SWARM_RESULT_CHARS = 8000
MAX_TOOL_SUMMARY = 40
MAX_RETAINED_WORKERS = 30

_file_lock = threading.Lock()


def slugify(text: str, fallback: str = "worker") -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(text or "").strip().lower()).strip("-")
    return s[:28] or fallback


def truncate(text: str, limit: int = MAX_LOG_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated {len(text) - limit} chars]"


def now_hhmmss() -> str:
    return datetime.now().strftime("%H:%M:%S")


def compact_preview(obj: Any, limit: int = 120) -> str:
    if obj is None:
        return ""
    if isinstance(obj, str):
        s = " ".join(obj.split())
    else:
        try:
            s = json.dumps(obj, ensure_ascii=False)
        except Exception:
            s = str(obj)
    return s if len(s) <= limit else s[:limit] + "..."


def compute_cache_hit_pct(
    input_tokens: int,
    output_tokens: int,
    cache_read: int,
    cache_write: int,
    total_tokens: int | None = None,
) -> float | None:
    """Compute cache hit percent for inclusive or uncached input conventions."""
    input_tokens = int(input_tokens or 0)
    output_tokens = int(output_tokens or 0)
    cache_read = int(cache_read or 0)
    cache_write = int(cache_write or 0)
    if cache_read <= 0 and input_tokens <= 0:
        return None
    if total_tokens is not None and total_tokens >= input_tokens + output_tokens + cache_read:
        denom = input_tokens + cache_read + cache_write
    else:
        denom = max(input_tokens, cache_read)
    if denom <= 0:
        return None
    return round((cache_read / denom) * 100.0, 1)


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass


def prune_old_workers(workers_dir: Path, max_retained: int = MAX_RETAINED_WORKERS) -> None:
    workers_path = Path(workers_dir)
    with _file_lock:
        try:
            if not workers_path.is_dir():
                return
            files = sorted(
                workers_path.glob("*.json"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old in files[max(0, int(max_retained)) :]:
                old.unlink(missing_ok=True)
                old.with_suffix(".log").unlink(missing_ok=True)
        except Exception:
            pass


def format_usage_line(u: dict[str, Any] | None) -> str:
    if not u:
        return "tokens: n/a"
    in_t = int(u.get("input_tokens") or 0)
    out_t = int(u.get("output_tokens") or 0)
    r_t = int(u.get("reasoning_tokens") or 0)
    cr_t = int(u.get("cache_read_tokens") or 0)
    tot_t = int(u.get("total_tokens") or 0)
    hit_s = f" ({u['cache_hit_pct']}% hit)" if u.get("cache_hit_pct") is not None else ""
    spd_s = f" | speed: {u['avg_tok_s']} out tok/s" if u.get("avg_tok_s") is not None else ""
    return (
        f"tokens: in={in_t:,} | out={out_t:,} | reasoning={r_t:,} | "
        f"cache_read={cr_t:,}{hit_s} | total={tot_t:,}{spd_s}"
    )


def aggregate_swarm_usage(worker_snaps: Any) -> dict[str, Any] | None:
    if isinstance(worker_snaps, dict):
        snaps = list(worker_snaps.values())
    else:
        snaps = list(worker_snaps or [])
    in_t = out_t = r_t = cr_t = cw_t = tot_t = 0
    active_s = 0.0
    any_usage = False
    for snap in snaps:
        if not isinstance(snap, dict):
            continue
        u = snap.get("usage")
        if not isinstance(u, dict) or not u:
            continue
        any_usage = True
        in_t += int(u.get("input_tokens") or 0)
        out_t += int(u.get("output_tokens") or 0)
        r_t += int(u.get("reasoning_tokens") or 0)
        cr_t += int(u.get("cache_read_tokens") or 0)
        cw_t += int(u.get("cache_write_tokens") or 0)
        tot_t += int(u.get("total_tokens") or 0)
        active_s += float(snap.get("active_step_seconds") or 0.0)
    if not any_usage:
        return None
    cache_pct = compute_cache_hit_pct(in_t, out_t, cr_t, cw_t, tot_t if tot_t > 0 else None)
    avg_tok_s = round(out_t / active_s, 1) if active_s > 0 and out_t > 0 else None
    return {
        "input_tokens": in_t,
        "output_tokens": out_t,
        "reasoning_tokens": r_t,
        "cache_read_tokens": cr_t,
        "cache_write_tokens": cw_t,
        "total_tokens": tot_t,
        "cache_hit_pct": cache_pct,
        "avg_tok_s": avg_tok_s,
    }


def reconcile_liveness(snap: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of snap, flagging dead bridge processes as interrupted."""
    out = dict(snap) if isinstance(snap, dict) else {}
    bridge_pid = out.get("bridge_pid")
    if out.get("state") in ("starting", "running", "queued") and bridge_pid:
        if not is_pid_alive(bridge_pid):
            out["state"] = "interrupted"
            out["stalled"] = False
            out["last_message"] = "Interrupted (bridge process exited)"
    return out


class LiveTracker:
    """Tracks one DSH worker's live progress, tokens, cache hits, speed, and logs."""

    def __init__(
        self,
        cwd: str,
        prompt: str,
        worker_id: str | None = None,
        label: str | None = None,
        mode: str = "standard",
        swarm_id: str | None = None,
        update_latest: bool = True,
        progress_token: Any = None,
        on_update: Callable[[dict[str, Any]], None] | None = None,
        logs_dir: Path | None = None,
        emitter: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.logs_dir = Path(logs_dir) if logs_dir is not None else resolve_logs_dir()
        self.workers_dir = self.logs_dir / "workers"
        self.latest_log_path = self.logs_dir / "latest.log"
        self.latest_status_path = self.logs_dir / "latest-status.json"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.workers_dir.mkdir(parents=True, exist_ok=True)

        self.worker_id = worker_id or f"run-{datetime.now().strftime('%H%M%S')}-{uuid.uuid4().hex[:6]}"
        self.label = label or self.worker_id
        self.mode = mode
        self.swarm_id = swarm_id
        self.update_latest = update_latest
        self.cwd = cwd
        self.prompt_preview = compact_preview(prompt, 160)
        self.progress_token = progress_token
        self.on_update = on_update
        self.emitter = emitter

        self.bridge_pid = os.getpid()
        self.pid: int | None = None

        self.worker_log_path = self.workers_dir / f"{self.worker_id}.log"
        self.worker_status_path = self.workers_dir / f"{self.worker_id}.json"

        self.start_wall = time.monotonic()
        self.start_iso = datetime.now().isoformat(timespec="seconds")
        self.last_event_wall = self.start_wall
        self.step_start_wall: float | None = None
        self.tool_starts: dict[str, tuple[str, float]] = {}

        self.state = "starting"
        self.session_id: str | None = None
        self.turn = 0
        self.step = 0
        self.steps_completed = 0
        self.active_tool: str | None = None
        self.tool_calls: list[str] = []
        self.tool_call_count = 0
        self.tool_error_count = 0
        self.final_text: str | None = None
        self.final_reason: Any = None
        self.text_chunks: list[str] = []
        self.errors: list[str] = []
        self.non_json: list[str] = []
        self.last_message = "Starting DeepSeek Harness..."
        self.exit_code: int | None = None

        self.input_tokens = 0
        self.output_tokens = 0
        self.reasoning_tokens = 0
        self.cache_read_tokens = 0
        self.cache_write_tokens = 0
        self.total_tokens = 0
        self.has_total_tokens = False
        self.has_usage = False
        self.active_step_seconds = 0.0
        self.last_step_tok_s: float | None = None

        self._lock = threading.Lock()

        header = (
            f"=== DSH WORKER {self.label} ({self.worker_id}) STARTED {self.start_iso} ===\n"
            f"mode: {self.mode} | swarm: {self.swarm_id or '-'} | cwd: {cwd}\n"
            f"prompt: {self.prompt_preview}\n"
            f"{'=' * 56}\n"
        )
        try:
            self.worker_log_path.write_text(header, encoding="utf-8")
            if self.update_latest:
                self.latest_log_path.write_text(header, encoding="utf-8")
        except Exception:
            pass
        self.write_status()
        prune_old_workers(self.workers_dir, MAX_RETAINED_WORKERS)

    def set_pid(self, pid: int | None) -> None:
        with self._lock:
            self.pid = int(pid) if pid is not None else None
            self.write_status()

    def idle_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.last_event_wall)

    def _log(self, msg: str) -> None:
        line = f"[{now_hhmmss()}] {msg}\n"
        try:
            with self.worker_log_path.open("a", encoding="utf-8") as f:
                f.write(line)
            if self.update_latest:
                with self.latest_log_path.open("a", encoding="utf-8") as f:
                    f.write(line)
        except Exception:
            pass

    def _emit_progress(self, message: str, progress: int | None = None) -> None:
        if self.progress_token is None or self.emitter is None:
            return
        try:
            self.emitter(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {
                        "progressToken": self.progress_token,
                        "progress": self.steps_completed if progress is None else progress,
                        "message": f"[{self.label}] {message}",
                    },
                }
            )
        except Exception:
            pass

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        elapsed = round(now - self.start_wall, 1)
        idle = round(now - self.last_event_wall, 1)
        total_opt = self.total_tokens if self.has_total_tokens else None
        cache_hit_pct = (
            compute_cache_hit_pct(
                self.input_tokens,
                self.output_tokens,
                self.cache_read_tokens,
                self.cache_write_tokens,
                total_opt,
            )
            if self.has_usage
            else None
        )
        avg_tok_s = (
            round(self.output_tokens / self.active_step_seconds, 1)
            if self.has_usage and self.active_step_seconds > 0 and self.output_tokens > 0
            else None
        )
        stalled = self.state in ("starting", "running", "queued") and idle >= STALL_WARN_SECONDS
        return {
            "worker_id": self.worker_id,
            "label": self.label,
            "mode": self.mode,
            "swarm_id": self.swarm_id,
            "state": self.state,
            "stalled": stalled,
            "started_at": self.start_iso,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "elapsed_s": elapsed,
            "idle_s": idle,
            "pid": self.pid,
            "bridge_pid": self.bridge_pid,
            "session_id": self.session_id,
            "cwd": self.cwd,
            "prompt_preview": self.prompt_preview,
            "turn": self.turn,
            "step": self.step,
            "steps_completed": self.steps_completed,
            "active_tool": self.active_tool,
            "tool_call_count": self.tool_call_count,
            "tool_error_count": self.tool_error_count,
            "last_message": self.last_message,
            "exit_code": self.exit_code,
            "active_step_seconds": round(self.active_step_seconds, 3),
            "usage": {
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "reasoning_tokens": self.reasoning_tokens,
                "cache_read_tokens": self.cache_read_tokens,
                "cache_write_tokens": self.cache_write_tokens,
                "total_tokens": (
                    self.total_tokens
                    if self.has_total_tokens
                    else (self.input_tokens + self.output_tokens)
                ),
                "cache_hit_pct": cache_hit_pct,
                "last_step_tok_s": self.last_step_tok_s,
                "avg_tok_s": avg_tok_s,
            }
            if self.has_usage
            else None,
            "log_path": str(self.worker_log_path),
        }

    def write_status(self) -> dict[str, Any]:
        snap = self.snapshot()
        atomic_write_json(self.worker_status_path, snap)
        if self.update_latest:
            atomic_write_json(self.latest_status_path, snap)
        if self.on_update is not None:
            try:
                self.on_update(snap)
            except Exception:
                pass
        return snap

    def heartbeat(self) -> None:
        with self._lock:
            self.write_status()

    def handle_line(self, raw_line: str) -> None:
        line = raw_line.strip()
        if not line:
            return
        with self._lock:
            now = time.monotonic()
            self.last_event_wall = now
            if self.state == "starting":
                self.state = "running"

            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                self.non_json.append(line)
                self._log(f"[raw] {compact_preview(line, 240)}")
                self.write_status()
                return

            if not isinstance(evt, dict):
                return

            etype = evt.get("type")
            if etype == "session":
                self.session_id = evt.get("sessionId") or self.session_id
                self.last_message = f"Session ready: {self.session_id}"
                self._log(f"SESSION {self.session_id}")
                self._emit_progress(self.last_message)

            elif etype == "status":
                phase = evt.get("phase")
                if phase == "turn_start":
                    self.turn = int(evt.get("turn") or (self.turn + 1))
                    self.last_message = f"Turn {self.turn} started"
                    self._log(f"TURN {self.turn} START")
                elif phase == "step_start":
                    self.turn = int(evt.get("turn") or self.turn)
                    self.step = int(evt.get("step") or (self.step + 1))
                    self.step_start_wall = now
                    self.last_message = f"Turn {self.turn}, Step {self.step} thinking..."
                    self._log(f"STEP {self.turn}.{self.step} START")
                    self._emit_progress(self.last_message)
                elif phase == "step_end":
                    self.steps_completed += 1
                    step_dur = (
                        max(0.05, now - self.step_start_wall)
                        if self.step_start_wall is not None
                        else None
                    )
                    self.step_start_wall = None
                    usage = evt.get("usage")
                    if isinstance(usage, dict):
                        self._record_usage(usage, step_dur)
                    else:
                        self._log(
                            f"STEP {self.turn}.{self.step} END ({step_dur:.1f}s)"
                            if step_dur
                            else f"STEP {self.turn}.{self.step} END"
                        )
                    self._emit_progress(self.last_message)
                elif phase == "turn_end":
                    reason = evt.get("reason")
                    self.last_message = f"Turn {self.turn} ended ({compact_preview(reason, 60)})"
                    self._log(f"TURN {self.turn} END: {compact_preview(reason, 120)}")

            elif etype == "tool_call":
                call_id = str(evt.get("callId") or "")
                tool_name = str(evt.get("tool") or evt.get("name") or "tool")
                self.tool_call_count += 1
                if len(self.tool_calls) < MAX_TOOL_SUMMARY:
                    self.tool_calls.append(tool_name)
                self.active_tool = tool_name
                if call_id:
                    self.tool_starts[call_id] = (tool_name, now)
                inp = compact_preview(evt.get("input"), 140)
                self.last_message = f"Running tool: {tool_name}"
                self._log(f"-> TOOL {tool_name}({inp})")
                self._emit_progress(f"Tool: {tool_name}")

            elif etype == "tool_result":
                call_id = str(evt.get("callId") or "")
                status = str(evt.get("status") or "completed")
                started = self.tool_starts.pop(call_id, None)
                tool_name = started[0] if started else (self.active_tool or "tool")
                dur_str = f" ({round((now - started[1]) * 1000)}ms)" if started else ""
                if status == "error":
                    self.tool_error_count += 1
                self.active_tool = None
                res_preview = compact_preview(evt.get("error") or evt.get("result"), 120)
                self._log(f"<- TOOL {tool_name} [{status}]{dur_str}: {res_preview}")

            elif etype == "thinking":
                t = evt.get("text")
                if isinstance(t, str) and t.strip():
                    self._log(f"[thinking] {compact_preview(t, 180)}")

            elif etype == "text":
                t = evt.get("text")
                if isinstance(t, str):
                    self.text_chunks.append(t)
                    if t.strip():
                        self._log(f"[text] {compact_preview(t, 200)}")

            elif etype == "error":
                msg = str(evt.get("message") or evt)
                self.errors.append(msg)
                self.last_message = f"Error: {compact_preview(msg, 120)}"
                self._log(f"ERROR: {msg}")

            elif etype == "final":
                self.session_id = evt.get("sessionId") or self.session_id
                self.final_text = evt.get("text")
                self.final_reason = evt.get("reason")
                self.last_message = "Completed"
                self._log(f"FINAL reason={compact_preview(self.final_reason, 80)}")

            self.write_status()

    def _record_usage(self, usage: dict[str, Any], step_dur: float | None) -> None:
        self.has_usage = True
        in_t = int(usage.get("inputTokens") or 0)
        out_t = int(usage.get("outputTokens") or 0)
        r_t = int(usage.get("reasoningTokens") or 0)
        cr_t = int(usage.get("cacheReadTokens") or 0)
        cw_t = int(usage.get("cacheWriteTokens") or 0)
        tot_t = usage.get("totalTokens")
        if (
            "cacheReadTokens" not in usage
            and isinstance(tot_t, (int, float))
            and not isinstance(tot_t, bool)
        ):
            # Providers report totalTokens inclusive of cached input, and
            # reasoning is already included in outputTokens. Retried step_end
            # events may omit cacheReadTokens while keeping totalTokens intact,
            # so recover only a positive residual; an explicit value is kept.
            residual = int(tot_t) - in_t - out_t - cw_t
            if residual > 0:
                cr_t = residual

        self.input_tokens += in_t
        self.output_tokens += out_t
        self.reasoning_tokens += r_t
        self.cache_read_tokens += cr_t
        self.cache_write_tokens += cw_t
        if isinstance(tot_t, (int, float)):
            self.has_total_tokens = True
            self.total_tokens += int(tot_t)

        step_tok_s: float | None = None
        if step_dur is not None and step_dur > 0:
            self.active_step_seconds += step_dur
            if out_t > 0:
                step_tok_s = round(out_t / step_dur, 1)
                self.last_step_tok_s = step_tok_s

        step_cache_pct = compute_cache_hit_pct(
            in_t,
            out_t,
            cr_t,
            cw_t,
            int(tot_t) if isinstance(tot_t, (int, float)) else None,
        )
        parts = [f"in={in_t:,}", f"out={out_t:,}"]
        if r_t:
            parts.append(f"reason={r_t:,}")
        if cr_t:
            pct_s = f" ({step_cache_pct}% hit)" if step_cache_pct is not None else ""
            parts.append(f"cache_read={cr_t:,}{pct_s}")
        if cw_t:
            parts.append(f"cache_write={cw_t:,}")
        if step_dur is not None:
            parts.append(f"dur={step_dur:.1f}s")
        if step_tok_s is not None:
            parts.append(f"speed={step_tok_s:.1f} tok/s")

        line = f"STEP {self.turn}.{self.step} END | " + " | ".join(parts)
        self.last_message = line
        self._log(line)

    def finish(
        self,
        exit_code: int,
        timed_out: bool = False,
        idle_timed_out: bool = False,
        stderr_text: str = "",
        result_limit: int = MAX_LOG_CHARS,
        cancelled: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            self.exit_code = exit_code
            self.active_tool = None
            if cancelled:
                self.state = "cancelled"
                self.last_message = "Cancelled"
            elif timed_out or idle_timed_out:
                self.state = "timeout"
                if idle_timed_out:
                    self.last_message = "Idle timeout (no activity)"
                else:
                    self.last_message = "Timed out"
            elif exit_code != 0 or self.errors:
                self.state = "failed"
                self.last_message = f"Failed (exit {exit_code})"
            else:
                self.state = "completed"
                self.last_message = "Completed"
            snap = self.write_status()

            summary_lines = [
                f"=== DSH WORKER {self.label} {self.state.upper()} "
                f"(exit={exit_code}, elapsed={snap['elapsed_s']}s) ==="
            ]
            u = snap["usage"]
            if u:
                summary_lines.append(format_usage_line(u))
            self._log("\n".join(summary_lines))

            out: list[str] = []
            if self.session_id:
                out.append(f"session_id: {self.session_id}")
            out.append(f"mode: {self.mode} | exit_code: {exit_code}")
            if cancelled:
                out.append("cancelled: true")
            if idle_timed_out:
                out.append("idle_timed_out: true")
            elif timed_out:
                out.append("timed_out: true")
            if self.final_reason is not None:
                out.append(f"stop_reason: {self.final_reason}")
            out.append(
                f"elapsed: {snap['elapsed_s']}s | turns: {self.turn} | "
                f"steps: {self.steps_completed} | tools: {self.tool_call_count}"
                + (f" ({self.tool_error_count} err)" if self.tool_error_count else "")
            )
            if u:
                out.append(format_usage_line(u))
            if self.tool_calls:
                out.append(f"tools_used ({len(self.tool_calls)}): {', '.join(self.tool_calls)}")
            out.append(f"live_log: {self.worker_log_path}")

            if self.errors:
                out.append("\nErrors:")
                out.extend(f"- {e}" for e in self.errors)

            answer = self.final_text if self.final_text is not None else "".join(self.text_chunks)
            if not answer and self.non_json:
                answer = "\n".join(self.non_json)
            if answer:
                out.append("\nResult:")
                out.append(truncate(answer, result_limit))

            if exit_code != 0 and stderr_text.strip():
                out.append("\nStderr:")
                out.append(truncate(stderr_text.strip(), 4000))

            return {
                "worker_id": self.worker_id,
                "label": self.label,
                "session_id": self.session_id,
                "state": self.state,
                "exit_code": exit_code,
                "timed_out": timed_out,
                "idle_timed_out": idle_timed_out,
                "cancelled": cancelled,
                "is_error": bool(cancelled) or exit_code != 0 or bool(self.errors),
                "snapshot": snap,
                "text": "\n".join(out).strip() or "(no output)",
                "answer": truncate(answer, result_limit) if answer else "",
                "errors": list(self.errors),
            }
