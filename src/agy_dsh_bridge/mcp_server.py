#!/usr/bin/env python3
"""Zero-dependency MCP stdio server bridging Google Antigravity -> DeepSeek Harness.

Uses only the Python standard library.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_dsh_bridge import __version__
from agy_dsh_bridge.discovery import (
    kill_process_tree,
    resolve_dsh_invocation,
    resolve_headless_patch_path,
    resolve_logs_dir,
    resolve_profile,
)
from agy_dsh_bridge.telemetry import (
    MAX_LOG_CHARS,
    MAX_RETAINED_WORKERS,
    MAX_SWARM_RESULT_CHARS,
    MAX_TOOL_SUMMARY,
    STALL_WARN_SECONDS,
    LiveTracker,
    aggregate_swarm_usage,
    atomic_write_json,
    compact_preview,
    format_usage_line,
    now_hhmmss,
    prune_old_workers,
    reconcile_liveness,
    slugify,
    truncate,
)

DEFAULT_TIMEOUT_SEC = 600
DEFAULT_MAX_PARALLEL = 4
HARD_MAX_PARALLEL = 8
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")

AGENTIC_PREAMBLE = (
    "[AGENTIC EXECUTION MODE]\n"
    "Operate autonomously end-to-end until the task is completely verified:\n"
    "1. Quickly inspect only the files relevant to the task.\n"
    "2. Make a minimal, focused implementation plan internally and execute it cleanly.\n"
    "3. Run the relevant build/tests/checks to verify your work.\n"
    "4. If any check fails, diagnose and fix the root cause and re-run until green.\n"
    "5. Finish with a concise summary: files changed, verification command & result, "
    "and any remaining risks or blockers. Do NOT dump entire file contents.\n\n"
    "TASK:\n"
)

_stdout_lock = threading.Lock()


def build_tools() -> list[dict[str, Any]]:
    idle_timeout_prop = {
        "type": "integer",
        "description": (
            "Optional idle timeout in seconds; aborts the worker when no output "
            "arrives for this long (default 0 = disabled)."
        ),
        "default": 0,
    }
    return [
        {
            "name": "dsh_run",
            "description": (
                "Delegate a self-contained coding, research, build, or test task to "
                "DeepSeek Harness (dsh --profile headless). Supports mode='standard' or "
                "mode='agentic' (autonomous plan->edit->verify->fix loop). Streams live "
                "progress, tokens, cache hit %, and tok/s to logs/latest.log and watch-dsh.cmd."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "Self-contained task instructions for DeepSeek Harness.",
                    },
                    "cwd": {
                        "type": "string",
                        "description": "Absolute working directory for the task.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["standard", "agentic"],
                        "description": (
                            "standard (default): execute the prompt directly. "
                            "agentic: prepend autonomous plan->implement->verify->fix instructions "
                            "and default approval_policy to 'never'."
                        ),
                        "default": "standard",
                    },
                    "session_id": {
                        "type": "string",
                        "description": "Optional existing DSH sessionId to continue.",
                    },
                    "permission_mode": {
                        "type": "string",
                        "description": "Optional DSH permission preset (e.g. workspace-write, read-only).",
                    },
                    "approval_policy": {
                        "type": "string",
                        "enum": ["ask", "never"],
                        "description": "Optional DSH approval policy override.",
                    },
                    "add_dirs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional extra absolute directories writable under workspace-write.",
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "description": "Execution timeout in seconds (default 600, max 1800).",
                        "default": DEFAULT_TIMEOUT_SEC,
                    },
                    "idle_timeout_seconds": idle_timeout_prop,
                },
                "required": ["prompt", "cwd"],
            },
        },
        {
            "name": "dsh_swarm",
            "description": (
                "Launch multiple DeepSeek Harness instances IN PARALLEL to speed up "
                "independent tasks (disjoint files/modules, parallel research/audits, "
                "multi-target refactors/tests). Each worker has its own session, live log, "
                "and token/cache/speed stats visible simultaneously in watch-dsh.cmd. "
                "Returns aggregated stats and per-worker summaries + session_ids."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": HARD_MAX_PARALLEL,
                        "description": "List of independent tasks to run concurrently.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "label": {
                                    "type": "string",
                                    "description": (
                                        "Short worker label (e.g. 'backend-api', "
                                        "'unit-tests', 'security-audit')."
                                    ),
                                },
                                "prompt": {
                                    "type": "string",
                                    "description": "Self-contained instructions for this worker.",
                                },
                                "cwd": {
                                    "type": "string",
                                    "description": "Optional per-worker cwd (overrides default cwd).",
                                },
                                "permission_mode": {
                                    "type": "string",
                                    "description": (
                                        "Optional per-worker permission preset (overrides default)."
                                    ),
                                },
                                "add_dirs": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Optional extra writable directories for this worker.",
                                },
                                "idle_timeout_seconds": idle_timeout_prop,
                            },
                            "required": ["label", "prompt"],
                        },
                    },
                    "cwd": {
                        "type": "string",
                        "description": "Default absolute working directory for workers that omit cwd.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["standard", "agentic"],
                        "description": "Execution mode for all workers (default: agentic).",
                        "default": "agentic",
                    },
                    "permission_mode": {
                        "type": "string",
                        "description": (
                            "Default permission preset for all workers "
                            "(e.g. read-only, workspace-write)."
                        ),
                    },
                    "approval_policy": {
                        "type": "string",
                        "enum": ["ask", "never"],
                        "description": (
                            "Optional approval policy override (defaults to 'never' in agentic mode)."
                        ),
                    },
                    "max_parallel": {
                        "type": "integer",
                        "description": (
                            f"Max simultaneous DSH instances "
                            f"(default {DEFAULT_MAX_PARALLEL}, max {HARD_MAX_PARALLEL})."
                        ),
                        "default": DEFAULT_MAX_PARALLEL,
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "description": "Per-worker timeout in seconds (default 600, max 1800).",
                        "default": DEFAULT_TIMEOUT_SEC,
                    },
                    "idle_timeout_seconds": idle_timeout_prop,
                },
                "required": ["tasks"],
            },
        },
        {
            "name": "dsh_resume",
            "description": (
                "Send follow-up instructions or review feedback to an existing DeepSeek "
                "Harness session returned by dsh_run or dsh_swarm. The cwd must match the "
                "session's recorded working directory."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "session_id": {
                        "type": "string",
                        "description": "The exact sessionId returned by an earlier dsh_run/dsh_swarm call.",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "Follow-up instructions or corrections for DeepSeek Harness.",
                    },
                    "cwd": {
                        "type": "string",
                        "description": "Absolute working directory matching the original session.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["standard", "agentic"],
                        "description": "Optional mode for the follow-up turn (default: standard).",
                        "default": "standard",
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "description": "Execution timeout in seconds (default 600, max 1800).",
                        "default": DEFAULT_TIMEOUT_SEC,
                    },
                    "idle_timeout_seconds": idle_timeout_prop,
                },
                "required": ["session_id", "prompt", "cwd"],
            },
        },
        {
            "name": "dsh_status",
            "description": (
                "Return live status, elapsed time, idle/stall warnings, token counts, "
                "cache hit %, and token speed across the latest run, active workers, "
                "and most recent swarm."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
            },
        },
        {
            "name": "dsh_health",
            "description": (
                "Check whether DeepSeek Harness executable and the headless profile "
                "patch configuration are installed and ready."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
            },
        },
    ]


def send_json(obj: dict[str, Any]) -> None:
    with _stdout_lock:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def emit_progress(progress_token: Any, step: int, message: str) -> None:
    if progress_token is None:
        return
    send_json(
        {
            "jsonrpc": "2.0",
            "method": "notifications/progress",
            "params": {
                "progressToken": progress_token,
                "progress": step,
                "message": message,
            },
        }
    )


def prepare_prompt(prompt: str, mode: str) -> str:
    if mode == "agentic":
        return AGENTIC_PREAMBLE + prompt.strip()
    return prompt


def run_dsh_worker(
    prompt: str,
    cwd: str,
    mode: str = "standard",
    session_id: str | None = None,
    permission_mode: str | None = None,
    approval_policy: str | None = None,
    add_dirs: list[str] | None = None,
    timeout_seconds: int | float = DEFAULT_TIMEOUT_SEC,
    idle_timeout_seconds: int | float = 0,
    worker_id: str | None = None,
    label: str | None = None,
    swarm_id: str | None = None,
    update_latest: bool = True,
    progress_token: Any = None,
    on_update: Any = None,
    logs_dir: Path | None = None,
    result_limit: int = MAX_LOG_CHARS,
) -> dict[str, Any]:
    argv_prefix, env_overrides, target = resolve_dsh_invocation()
    if not Path(target).is_file():
        return {
            "worker_id": worker_id or "error",
            "label": label or "error",
            "session_id": None,
            "state": "failed",
            "exit_code": 1,
            "is_error": True,
            "snapshot": None,
            "text": f"Error: DeepSeek Harness executable not found at {target}",
            "answer": "",
            "errors": [f"Executable not found: {target}"],
        }

    workdir = Path(cwd)
    if not workdir.is_dir():
        return {
            "worker_id": worker_id or "error",
            "label": label or "error",
            "session_id": None,
            "state": "failed",
            "exit_code": 1,
            "is_error": True,
            "snapshot": None,
            "text": f"Error: cwd does not exist or is not a directory: {cwd}",
            "answer": "",
            "errors": [f"Invalid cwd: {cwd}"],
        }

    if not prompt or not prompt.strip():
        return {
            "worker_id": worker_id or "error",
            "label": label or "error",
            "session_id": None,
            "state": "failed",
            "exit_code": 1,
            "is_error": True,
            "snapshot": None,
            "text": "Error: prompt must not be blank",
            "answer": "",
            "errors": ["Blank prompt"],
        }

    eff_mode = "agentic" if mode == "agentic" else "standard"
    eff_approval = approval_policy or ("never" if eff_mode == "agentic" else None)
    eff_prompt = prepare_prompt(prompt, eff_mode)
    try:
        timeout_s = float(timeout_seconds if timeout_seconds is not None else DEFAULT_TIMEOUT_SEC)
    except (TypeError, ValueError):
        timeout_s = float(DEFAULT_TIMEOUT_SEC)
    if timeout_s <= 0:
        timeout_s = float(DEFAULT_TIMEOUT_SEC)
    timeout_s = min(max(0.1, timeout_s), 1800.0)
    try:
        idle_timeout_s = float(
            idle_timeout_seconds if idle_timeout_seconds is not None else 0
        )
    except (TypeError, ValueError):
        idle_timeout_s = 0.0
    idle_timeout_s = max(0.0, idle_timeout_s)

    cmd = [*argv_prefix, "--profile", resolve_profile(), "--json"]
    if session_id:
        cmd.extend(["--session-id", str(session_id)])
    if permission_mode:
        cmd.extend(["--permission-mode", str(permission_mode)])
    if eff_approval:
        cmd.extend(["--approval-policy", str(eff_approval)])
    if add_dirs:
        for d in add_dirs:
            cmd.extend(["--add-dir", str(d)])

    env = os.environ.copy()
    env.update(env_overrides)
    env.setdefault("PYTHONUTF8", "1")

    tracker = LiveTracker(
        cwd=str(workdir),
        prompt=prompt,
        worker_id=worker_id,
        label=label,
        mode=eff_mode,
        swarm_id=swarm_id,
        update_latest=update_latest,
        progress_token=progress_token,
        on_update=on_update,
        logs_dir=logs_dir,
        emitter=send_json if progress_token is not None else None,
    )
    stderr_chunks: list[str] = []
    timed_out = False
    idle_timed_out = False

    popen_kwargs: dict[str, Any] = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            cwd=str(workdir),
            env=env,
            shell=False,
            **popen_kwargs,
        )
    except Exception as exc:
        return tracker.finish(
            1, stderr_text=f"Error launching DeepSeek Harness: {exc}", result_limit=result_limit
        )

    tracker.set_pid(proc.pid)

    def read_stderr() -> None:
        if proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                stderr_chunks.append(line)
        except Exception:
            pass

    stdout_queue: queue.Queue[str | None] = queue.Queue()

    def read_stdout() -> None:
        if proc.stdout is None:
            stdout_queue.put(None)
            return
        try:
            for line in proc.stdout:
                stdout_queue.put(line)
        except Exception:
            pass
        finally:
            stdout_queue.put(None)

    stderr_thread = threading.Thread(target=read_stderr, daemon=True)
    stdout_thread = threading.Thread(target=read_stdout, daemon=True)
    stderr_thread.start()
    stdout_thread.start()

    try:
        if proc.stdin is not None:
            try:
                proc.stdin.write(eff_prompt)
                proc.stdin.close()
            except Exception:
                pass

        deadline = time.monotonic() + timeout_s
        last_hb = time.monotonic()
        eof = False

        while not eof:
            now = time.monotonic()
            if now >= deadline:
                timed_out = True
                kill_process_tree(proc)
                break
            if idle_timeout_s > 0 and tracker.idle_seconds() >= idle_timeout_s:
                idle_timed_out = True
                kill_process_tree(proc)
                break
            if now - last_hb >= 0.25:
                try:
                    tracker.heartbeat()
                except Exception:
                    pass
                last_hb = now

            try:
                item = stdout_queue.get(timeout=0.1)
            except queue.Empty:
                continue

            if item is None:
                eof = True
                break
            tracker.handle_line(item)

        try:
            proc.wait(timeout=5 if (timed_out or idle_timed_out) else 15)
        except subprocess.TimeoutExpired:
            if not (timed_out or idle_timed_out):
                timed_out = True
            kill_process_tree(proc)
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
    finally:
        if timed_out or idle_timed_out:
            # Ensure grandchild pipes cannot keep daemon reader threads or test cleanup hanging.
            pass
        else:
            stdout_thread.join(timeout=1)
            stderr_thread.join(timeout=1)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    if not (timed_out or idle_timed_out):
                        stream.close()
                except Exception:
                    pass

    exit_code = -1 if (timed_out or idle_timed_out) else (
        proc.returncode if proc.returncode is not None else 1
    )
    stderr_text = "".join(stderr_chunks)
    if idle_timed_out:
        stderr_text = (
            f"DeepSeek Harness idle timeout after {idle_timeout_s:g}s without activity.\n"
            f"{stderr_text}"
        )
    elif timed_out:
        stderr_text = f"DeepSeek Harness timed out after {timeout_s:g}s.\n{stderr_text}"
    return tracker.finish(
        exit_code,
        timed_out=timed_out,
        idle_timed_out=idle_timed_out,
        stderr_text=stderr_text,
        result_limit=result_limit,
    )


def run_dsh_swarm(
    args: dict[str, Any],
    progress_token: Any = None,
    logs_dir: Path | None = None,
) -> tuple[str, bool]:
    raw_tasks = args.get("tasks") or []
    if not isinstance(raw_tasks, list) or not raw_tasks:
        return ("Error: tasks must be a non-empty array of {label, prompt, ...}.", True)
    if len(raw_tasks) > HARD_MAX_PARALLEL:
        return (
            f"Error: max {HARD_MAX_PARALLEL} tasks per swarm call (got {len(raw_tasks)}).",
            True,
        )

    default_cwd = args.get("cwd")
    mode = "agentic" if args.get("mode", "agentic") == "agentic" else "standard"
    default_perm = args.get("permission_mode")
    approval_policy = args.get("approval_policy")
    try:
        requested_parallel = int(args.get("max_parallel") or DEFAULT_MAX_PARALLEL)
    except (TypeError, ValueError):
        requested_parallel = DEFAULT_MAX_PARALLEL
    max_parallel = max(1, min(requested_parallel, HARD_MAX_PARALLEL, len(raw_tasks)))
    timeout_seconds = args.get("timeout_seconds", DEFAULT_TIMEOUT_SEC)
    default_idle_timeout = args.get("idle_timeout_seconds", 0)

    normalized: list[dict[str, Any]] = []
    writable_cwd_counts: dict[str, int] = {}
    for idx, item in enumerate(raw_tasks, start=1):
        if not isinstance(item, dict):
            return (f"Error: task #{idx} must be an object.", True)
        label = str(item.get("label") or f"worker-{idx}")
        prompt = str(item.get("prompt") or "")
        cwd = item.get("cwd") or default_cwd
        if not cwd:
            return (f"Error: task '{label}' has no cwd (set task.cwd or swarm cwd).", True)
        perm = item.get("permission_mode") or default_perm
        if perm != "read-only":
            norm_cwd = os.path.normcase(os.path.abspath(str(cwd)))
            writable_cwd_counts[norm_cwd] = writable_cwd_counts.get(norm_cwd, 0) + 1
        normalized.append(
            {
                "idx": idx,
                "label": label,
                "prompt": prompt,
                "cwd": str(cwd),
                "permission_mode": perm,
                "add_dirs": item.get("add_dirs"),
                "idle_timeout_seconds": item.get(
                    "idle_timeout_seconds", default_idle_timeout
                ),
            }
        )

    shared_write_warnings = [
        f"Multiple writable workers shared cwd '{c}' ({n} workers) — "
        f"ensure disjoint files or use git worktrees/read-only."
        for c, n in writable_cwd_counts.items()
        if n > 1
    ]

    logs = Path(logs_dir) if logs_dir is not None else resolve_logs_dir()
    swarms_dir = logs / "swarms"
    swarms_dir.mkdir(parents=True, exist_ok=True)
    swarm_id = f"swarm-{datetime.now().strftime('%H%M%S')}-{uuid.uuid4().hex[:6]}"
    swarm_path = swarms_dir / f"{swarm_id}.json"
    swarm_start = time.monotonic()
    swarm_start_iso = datetime.now().isoformat(timespec="seconds")
    bridge_pid = os.getpid()

    worker_snaps: dict[str, dict[str, Any]] = {}
    swarm_lock = threading.Lock()

    def write_swarm(state: str = "running") -> dict[str, Any]:
        elapsed = round(time.monotonic() - swarm_start, 1)
        counts = {"starting": 0, "running": 0, "completed": 0, "failed": 0, "timeout": 0}
        for s in worker_snaps.values():
            st = str(s.get("state") or "starting")
            counts[st] = counts.get(st, 0) + 1
        agg = aggregate_swarm_usage(worker_snaps)
        # Aggregate wall-clock throughput across parallel workers:
        if agg and elapsed > 0 and agg["output_tokens"] > 0:
            agg["effective_swarm_tok_s"] = round(agg["output_tokens"] / elapsed, 1)
        payload = {
            "swarm_id": swarm_id,
            "state": state,
            "mode": mode,
            "started_at": swarm_start_iso,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "elapsed_s": elapsed,
            "bridge_pid": bridge_pid,
            "max_parallel": max_parallel,
            "total_workers": len(normalized),
            "counts": counts,
            "warnings": shared_write_warnings,
            "usage": agg,
            "workers": worker_snaps,
        }
        atomic_write_json(swarm_path, payload)
        return payload

    def on_worker_update(snap: dict[str, Any]) -> None:
        with swarm_lock:
            worker_snaps[snap["worker_id"]] = snap
            write_swarm("running")

    # Seed queued entries so watch-dsh.cmd immediately shows all swarm workers.
    for t in normalized:
        wid = f"{swarm_id}-w{t['idx']}-{slugify(t['label'])}"
        t["worker_id"] = wid
        worker_snaps[wid] = {
            "worker_id": wid,
            "label": t["label"],
            "mode": mode,
            "swarm_id": swarm_id,
            "state": "queued",
            "stalled": False,
            "elapsed_s": 0.0,
            "idle_s": 0.0,
            "pid": None,
            "bridge_pid": bridge_pid,
            "turn": 0,
            "step": 0,
            "steps_completed": 0,
            "tool_call_count": 0,
            "tool_error_count": 0,
            "active_tool": None,
            "last_message": "Queued...",
            "usage": None,
        }
    write_swarm("running")

    results_by_idx: dict[int, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=max_parallel) as pool:
        futs = {
            pool.submit(
                run_dsh_worker,
                prompt=t["prompt"],
                cwd=t["cwd"],
                mode=mode,
                permission_mode=t["permission_mode"],
                approval_policy=approval_policy,
                add_dirs=t["add_dirs"],
                timeout_seconds=timeout_seconds,
                idle_timeout_seconds=t["idle_timeout_seconds"],
                worker_id=t["worker_id"],
                label=t["label"],
                swarm_id=swarm_id,
                update_latest=False,
                progress_token=progress_token,
                on_update=on_worker_update,
                logs_dir=logs,
                result_limit=MAX_SWARM_RESULT_CHARS,
            ): t
            for t in normalized
        }
        for fut in as_completed(futs):
            t = futs[fut]
            try:
                res = fut.result()
            except Exception as exc:
                res = {
                    "worker_id": t["worker_id"],
                    "label": t["label"],
                    "session_id": None,
                    "state": "failed",
                    "exit_code": 1,
                    "is_error": True,
                    "snapshot": None,
                    "text": f"Worker exception: {exc}",
                    "answer": "",
                    "errors": [str(exc)],
                }
            results_by_idx[t["idx"]] = res
            if res.get("snapshot"):
                on_worker_update(res["snapshot"])

    any_err = any(r["is_error"] for r in results_by_idx.values())
    all_err = all(r["is_error"] for r in results_by_idx.values())
    final_state = "failed" if all_err else ("partial" if any_err else "completed")
    with swarm_lock:
        final_swarm = write_swarm(final_state)

    lines = [
        f"swarm_id: {swarm_id}",
        f"state: {final_state} | mode: {mode} | parallel: {max_parallel}/{len(normalized)}",
        f"wall_elapsed: {final_swarm['elapsed_s']}s | "
        f"succeeded: {sum(1 for r in results_by_idx.values() if not r['is_error'])}/{len(normalized)}",
    ]
    u = final_swarm.get("usage")
    if u:
        eff_s = (
            f" | effective_swarm_speed: {u['effective_swarm_tok_s']} out tok/s"
            if u.get("effective_swarm_tok_s") is not None
            else ""
        )
        lines.append(format_usage_line(u) + eff_s)
    lines.append(f"swarm_status: {swarm_path}")
    for w in shared_write_warnings:
        lines.append(f"WARNING: {w}")

    lines.append("")
    for idx in sorted(results_by_idx):
        r = results_by_idx[idx]
        snap = r.get("snapshot") or {}
        wu = snap.get("usage")
        lines.append(f"--- Worker {idx}: {r['label']} [{r['state'].upper()}] ---")
        lines.append(
            f"session_id: {r['session_id'] or '-'} | elapsed: {snap.get('elapsed_s', '-')}s | "
            f"steps: {snap.get('steps_completed', 0)} | tools: {snap.get('tool_call_count', 0)}"
        )
        if wu:
            lines.append(format_usage_line(wu))
        lines.append(f"log: {snap.get('log_path', '-')}")
        if r.get("errors"):
            lines.append("errors: " + "; ".join(r["errors"]))
        if r.get("answer"):
            lines.append(r["answer"])
        lines.append("")

    return ("\n".join(lines).strip(), any_err)


def build_status_report(logs_dir: Path | None = None) -> str:
    logs = Path(logs_dir) if logs_dir is not None else resolve_logs_dir()
    latest_status = logs / "latest-status.json"
    swarms_dir = logs / "swarms"
    workers_dir = logs / "workers"
    payload: dict[str, Any] = {}

    if latest_status.is_file():
        try:
            single = json.loads(latest_status.read_text(encoding="utf-8"))
            if isinstance(single, dict):
                payload["latest_single_run"] = reconcile_liveness(single)
        except Exception:
            pass

    if swarms_dir.is_dir():
        try:
            swarms = sorted(
                swarms_dir.glob("*.json"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        except Exception:
            swarms = []
        if swarms:
            try:
                swarm = json.loads(swarms[0].read_text(encoding="utf-8"))
                if isinstance(swarm, dict):
                    workers = swarm.get("workers")
                    if isinstance(workers, dict):
                        swarm["workers"] = {
                            wid: reconcile_liveness(ws) if isinstance(ws, dict) else ws
                            for wid, ws in workers.items()
                        }
                    payload["latest_swarm"] = swarm
            except Exception:
                pass

    if workers_dir.is_dir():
        try:
            workers = sorted(
                workers_dir.glob("*.json"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:10]
        except Exception:
            workers = []
        active = []
        for wp in workers:
            try:
                ws = json.loads(wp.read_text(encoding="utf-8"))
                if isinstance(ws, dict) and ws.get("state") in ("queued", "starting", "running"):
                    active.append(reconcile_liveness(ws))
            except Exception:
                pass
        payload["active_workers"] = active

    if not payload:
        return "No DeepSeek Harness run or swarm recorded yet."
    return json.dumps(payload, indent=2, ensure_ascii=False)


def handle_tool_call(
    name: str, args: dict[str, Any], progress_token: Any = None
) -> tuple[str, bool]:
    if name == "dsh_health":
        _, _, target = resolve_dsh_invocation()
        target_exists = Path(target).is_file()
        patch_path = resolve_headless_patch_path()
        logs_dir = resolve_logs_dir()
        info = {
            "dsh_target": target,
            "dsh_target_exists": target_exists,
            "profile": resolve_profile(),
            "profile_patch": str(patch_path),
            "profile_patch_exists": patch_path.is_file(),
            "logs_dir": str(logs_dir),
            "workers_dir": str(logs_dir / "workers"),
            "swarms_dir": str(logs_dir / "swarms"),
            "python": sys.executable,
            "python_version": sys.version.split()[0],
            "capabilities": ["standard", "agentic", "swarm", "live_telemetry"],
        }
        return (json.dumps(info, indent=2), not target_exists)

    if name == "dsh_status":
        return (build_status_report(), False)

    if name == "dsh_run":
        res = run_dsh_worker(
            prompt=str(args.get("prompt", "")),
            cwd=str(args.get("cwd", "")),
            mode=str(args.get("mode") or "standard"),
            session_id=args.get("session_id"),
            permission_mode=args.get("permission_mode"),
            approval_policy=args.get("approval_policy"),
            add_dirs=args.get("add_dirs"),
            timeout_seconds=args.get("timeout_seconds", DEFAULT_TIMEOUT_SEC),
            idle_timeout_seconds=args.get("idle_timeout_seconds", 0),
            progress_token=progress_token,
        )
        return (res["text"], res["is_error"])

    if name == "dsh_swarm":
        return run_dsh_swarm(args, progress_token=progress_token)

    if name == "dsh_resume":
        res = run_dsh_worker(
            prompt=str(args.get("prompt", "")),
            cwd=str(args.get("cwd", "")),
            mode=str(args.get("mode") or "standard"),
            session_id=str(args.get("session_id", "")),
            permission_mode=args.get("permission_mode"),
            approval_policy=args.get("approval_policy"),
            add_dirs=args.get("add_dirs"),
            timeout_seconds=args.get("timeout_seconds", DEFAULT_TIMEOUT_SEC),
            idle_timeout_seconds=args.get("idle_timeout_seconds", 0),
            progress_token=progress_token,
        )
        return (res["text"], res["is_error"])

    return (f"Unknown tool: {name}", True)


def handle_request(msg: dict[str, Any]) -> None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params")
    if not isinstance(params, dict):
        params = {}

    if req_id is None:
        return

    if method == "initialize":
        client_ver = params.get("protocolVersion")
        ver = (
            client_ver
            if client_ver in SUPPORTED_PROTOCOL_VERSIONS
            else SUPPORTED_PROTOCOL_VERSIONS[0]
        )
        send_json(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": ver,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "agy-dsh-bridge", "version": __version__},
                },
            }
        )
        return

    if method == "ping":
        send_json({"jsonrpc": "2.0", "id": req_id, "result": {}})
        return

    if method == "tools/list":
        send_json({"jsonrpc": "2.0", "id": req_id, "result": {"tools": build_tools()}})
        return

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments", {})
        if tool_args is None:
            tool_args = {}
        meta = params.get("_meta")
        progress_token = meta.get("progressToken") if isinstance(meta, dict) else None
        if not isinstance(tool_args, dict):
            send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "arguments must be an object"},
                }
            )
            return
        if progress_token is not None:
            emit_progress(progress_token, 0, f"[agy-dsh-bridge] Starting {tool_name}")
        text, is_error = handle_tool_call(
            tool_name, tool_args, progress_token=progress_token
        )
        send_json(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": text}],
                    "isError": bool(is_error),
                },
            }
        )
        return

    if method == "resources/list":
        send_json({"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}})
        return

    if method == "prompts/list":
        send_json({"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}})
        return

    send_json(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    )


def main() -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            send_json(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
            )
            continue
        if not isinstance(msg, dict):
            continue
        try:
            handle_request(msg)
        except Exception as exc:
            sys.stderr.write(traceback.format_exc() + "\n")
            sys.stderr.flush()
            if msg.get("id") is not None:
                send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "error": {"code": -32603, "message": str(exc)},
                    }
                )
    return 0


if __name__ == "__main__":
    sys.exit(main())
