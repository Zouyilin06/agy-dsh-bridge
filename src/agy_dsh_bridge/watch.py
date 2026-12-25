#!/usr/bin/env python3
"""Live terminal dashboard for agy-dsh-bridge.

Renders single runs, agentic runs, and parallel multi-worker swarms from the
bridge logs directory. Standard library only (Python >= 3.10).
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

# Allow both `python src/agy_dsh_bridge/watch.py` and `python -m agy_dsh_bridge.watch`.
if __package__ in (None, ""):
    _SRC_DIR = Path(__file__).resolve().parent.parent
    if str(_SRC_DIR) not in sys.path:
        sys.path.insert(0, str(_SRC_DIR))

try:  # Reuse the bridge discovery helpers when they are available.
    from agy_dsh_bridge.discovery import resolve_logs_dir as _external_resolve_logs_dir
except Exception:  # pragma: no cover - lightweight fallback below
    _external_resolve_logs_dir = None

try:  # Reuse the bridge telemetry liveness reconciliation when available.
    from agy_dsh_bridge.telemetry import reconcile_liveness as _external_reconcile_liveness
except Exception:  # pragma: no cover - lightweight fallback below
    _external_reconcile_liveness = None


TERMINAL_STATES = frozenset(
    {
        "completed",
        "complete",
        "done",
        "success",
        "succeeded",
        "failed",
        "error",
        "cancelled",
        "canceled",
        "timeout",
        "timed_out",
        "interrupted",
        "aborted",
        "skipped",
    }
)
ACTIVE_STATES = frozenset(
    {
        "running",
        "starting",
        "queued",
        "pending",
        "in_progress",
        "working",
        "active",
    }
)
STALL_IDLE_SECONDS = 45.0
SEPARATOR = "-" * 88
HEADER_RULE = "=" * 88


# ---------------------------------------------------------------------------
# Small coercion helpers so malformed/partial JSON never crashes the dashboard
# ---------------------------------------------------------------------------


def _as_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    if math.isnan(result) or math.isinf(result):
        return default
    return result


def _opt_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(result) or math.isinf(result):
        return None
    return result


def _as_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def _opt_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def _as_text(value: Any, default: str = "-") -> str:
    if value is None:
        return default
    text = str(value)
    return text if text.strip() else default


def _one_line(value: Any, default: str = "-", limit: int | None = None) -> str:
    text = _as_text(value, default).replace("\r", " ").replace("\n", " ").strip()
    if not text:
        text = default
    if limit is not None and len(text) > limit:
        text = text[: max(0, limit - 3)] + "..."
    return text


def _is_terminal(state: Any) -> bool:
    return str(state or "").strip().lower() in TERMINAL_STATES


def _is_active(state: Any) -> bool:
    return str(state or "").strip().lower() in ACTIVE_STATES


# ---------------------------------------------------------------------------
# Inline liveness reconciliation (fallback for agy_dsh_bridge.telemetry)
# ---------------------------------------------------------------------------


def _pid_alive(pid: Any) -> bool:
    """Return True if *pid* refers to a live process."""
    pid_int = _opt_int(pid)
    if pid_int is None or pid_int <= 0:
        return False

    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            process_query_limited_information = 0x1000
            still_active = 259
            error_access_denied = 5

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.DWORD),
            ]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.OpenProcess(
                process_query_limited_information, False, pid_int
            )
            if not handle:
                # Access denied means the process exists but belongs to someone else.
                return ctypes.get_last_error() == error_access_denied
            try:
                exit_code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return True
                return exit_code.value == still_active
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False

    try:
        os.kill(pid_int, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _fallback_reconcile(state_obj: Any) -> Any:
    """Deep-copy *state_obj* and mark dead bridge processes as interrupted."""
    try:
        obj = copy.deepcopy(state_obj)
    except Exception:
        return state_obj
    if not isinstance(obj, dict):
        return obj

    has_swarm_pid = "bridge_pid" in obj and obj.get("bridge_pid") is not None
    swarm_dead = bool(has_swarm_pid and not _pid_alive(obj.get("bridge_pid")))
    if swarm_dead and not _is_terminal(obj.get("state")):
        obj["state"] = "interrupted"
        obj["stalled"] = False

    workers = obj.get("workers")
    worker_dicts: list[dict[str, Any]] = []
    if isinstance(workers, dict):
        worker_dicts = [w for w in workers.values() if isinstance(w, dict)]
    elif isinstance(workers, list):
        worker_dicts = [w for w in workers if isinstance(w, dict)]

    for worker in worker_dicts:
        if "bridge_pid" in worker and worker.get("bridge_pid") is not None:
            worker_dead = not _pid_alive(worker.get("bridge_pid"))
        else:
            worker_dead = swarm_dead
        if worker_dead and not _is_terminal(worker.get("state")):
            worker["state"] = "interrupted"
            worker["stalled"] = False

    return obj


def reconcile_liveness(state_obj: Any) -> Any:
    """Reconcile dead bridge PIDs via telemetry when available, else inline."""
    if _external_reconcile_liveness is not None:
        try:
            result = _external_reconcile_liveness(state_obj)
            if isinstance(result, dict):
                return result
        except Exception:
            pass
    return _fallback_reconcile(state_obj)


def _is_stalled(obj: dict[str, Any]) -> bool:
    if not _is_active(obj.get("state")):
        return False
    if bool(obj.get("stalled")):
        return True
    return _as_float(obj.get("idle_s"), 0.0) >= STALL_IDLE_SECONDS


def _display_state(obj: dict[str, Any]) -> str:
    raw = str(obj.get("state") or "unknown").strip()
    upper = raw.upper() if raw else "UNKNOWN"
    if upper in ("CANCELLED", "CANCELED"):
        return "CANCELLED"
    if _is_terminal(raw):
        return upper
    if _is_stalled(obj):
        return "STALLED!"
    return upper


# ---------------------------------------------------------------------------
# Logs directory discovery and JSON readers
# ---------------------------------------------------------------------------


def resolve_logs_dir(logs_dir: Path | str | None = None) -> Path:
    """Resolve the bridge logs directory.

    Explicit path wins, then DSH_BRIDGE_LOGS_DIR, then discovery.resolve_logs_dir
    (if importable), then (DSH_HOME or ~/.dsh) / "bridge-logs".
    """
    if logs_dir is not None:
        return Path(logs_dir)

    override = os.environ.get("DSH_BRIDGE_LOGS_DIR")
    if override:
        return Path(override).expanduser()

    if _external_resolve_logs_dir is not None:
        try:
            result = _external_resolve_logs_dir()
            if result:
                return Path(result)
        except TypeError:
            try:
                result = _external_resolve_logs_dir(os.environ)
                if result:
                    return Path(result)
            except Exception:
                pass
        except Exception:
            pass

    dsh_home = os.environ.get("DSH_HOME")
    base = Path(dsh_home).expanduser() if dsh_home else (Path.home() / ".dsh")
    return base / "bridge-logs"


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _latest_single(logs_dir: Path) -> dict[str, Any] | None:
    candidates = [
        logs_dir / "latest-status.json",
        logs_dir / "status.json",
        logs_dir / "single.json",
        logs_dir / "latest.json",
        logs_dir / "single" / "latest-status.json",
    ]
    for path in candidates:
        data = _read_json(path)
        if data is not None:
            return data
    return None


def _latest_swarm(logs_dir: Path) -> dict[str, Any] | None:
    candidates: list[Path] = []
    swarms_dir = logs_dir / "swarms"
    if swarms_dir.is_dir():
        try:
            candidates.extend(p for p in swarms_dir.glob("*.json") if p.is_file())
        except OSError:
            pass
    if logs_dir.is_dir():
        try:
            candidates.extend(p for p in logs_dir.glob("swarm*.json") if p.is_file())
        except OSError:
            pass
    if not candidates:
        return None

    scored: list[tuple[float, Path]] = []
    for path in candidates:
        try:
            scored.append((path.stat().st_mtime, path))
        except OSError:
            continue
    scored.sort(key=lambda item: item[0], reverse=True)
    for _, path in scored:
        data = _read_json(path)
        if data is not None:
            return data
    return None


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def cache_bar(pct: float | None, width: int = 12) -> str:
    """Render an ASCII cache-hit bar like ``[######------] 50.0%``."""
    value = _opt_float(pct)
    if value is None:
        return "[no data]"
    value = max(0.0, min(100.0, value))
    width = max(0, _as_int(width, 12))
    filled = max(0, min(width, int(round(width * value / 100.0))))
    return f"[{'#' * filled}{'-' * (width - filled)}] {value:.1f}%"


def _iter_workers(sw: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    workers = sw.get("workers")
    items: list[tuple[str, dict[str, Any]]] = []
    if isinstance(workers, dict):
        for wid, worker in workers.items():
            if isinstance(worker, dict):
                items.append((str(wid), worker))
    elif isinstance(workers, list):
        for index, worker in enumerate(workers):
            if isinstance(worker, dict):
                wid = worker.get("worker_id") or worker.get("id") or worker.get("label") or index
                items.append((str(wid), worker))
    items.sort(key=lambda item: item[0])
    return items


def render_swarm(sw: dict[str, Any]) -> list[str]:
    """Render a swarm status document as ASCII text lines."""
    sw = reconcile_liveness(sw) if isinstance(sw, dict) else {}
    if not isinstance(sw, dict):
        sw = {}

    state = _display_state(sw)
    counts = sw.get("counts") if isinstance(sw.get("counts"), dict) else {}
    max_parallel = sw.get("max_parallel")
    total_workers = sw.get("total_workers")
    if max_parallel is None:
        max_parallel = "-"
    if total_workers is None:
        total_workers = "-"

    lines = [
        f" SWARM: {_one_line(sw.get('swarm_id'), '?')}  |  Status: {state}  |  "
        f"Mode: {_one_line(sw.get('mode'))}  |  "
        f"Elapsed: {_as_float(sw.get('elapsed_s')):.1f}s  |  "
        f"Parallel: {max_parallel}/{total_workers}",
    ]
    counts_line = (
        f" Counts: run={_as_int(counts.get('running'))}  "
        f"start={_as_int(counts.get('starting'))}  "
        f"done={_as_int(counts.get('completed'))}  "
        f"fail={_as_int(counts.get('failed'))}  "
        f"timeout={_as_int(counts.get('timeout'))}"
    )
    interrupted_count = _as_int(counts.get("interrupted"))
    if interrupted_count:
        counts_line += f"  intr={interrupted_count}"
    cancelled_count = _as_int(counts.get("cancelled")) + _as_int(counts.get("canceled"))
    if cancelled_count:
        counts_line += f"  canc={cancelled_count}"
    lines.append(counts_line)

    usage = sw.get("usage") if isinstance(sw.get("usage"), dict) else {}
    if usage:
        eff = ""
        speed = _opt_float(usage.get("effective_swarm_tok_s"))
        if speed is not None:
            eff = f"  |  Swarm Speed: {speed:.1f} out tok/s"
        lines.append(
            f" Totals: in {_as_int(usage.get('input_tokens')):,}  |  "
            f"out {_as_int(usage.get('output_tokens')):,}  |  "
            f"cache {cache_bar(usage.get('cache_hit_pct'))}{eff}"
        )

    lines.append(" " + SEPARATOR)
    lines.append(
        f" {'WORKER':<19}  {'STATE':<12}  {'ELAP':>6}  {'IDLE':>5}  {'STEP':>5}  "
        f"{'TOOLS':>6}  {'TOTAL TOK':>10}  {'CACHE%':>7}  {'TOK/S':>6}  ACTIVE"
    )

    workers = _iter_workers(sw)
    if not workers:
        lines.append(" (no workers reported yet)")
        return lines

    for wid, worker in workers:
        label = _one_line(worker.get("label") or wid, wid, limit=19).ljust(19)
        worker_state = _display_state(worker)[:12].ljust(12)
        elapsed = f"{_as_float(worker.get('elapsed_s')):.1f}s".rjust(6)
        idle = f"{_as_float(worker.get('idle_s')):.0f}s".rjust(5)
        step = f"{_as_int(worker.get('steps_completed'))}".rjust(5)
        tools = f"{_as_int(worker.get('tool_call_count'))}".rjust(6)

        usage_obj = worker.get("usage") if isinstance(worker.get("usage"), dict) else {}
        if usage_obj:
            tok = f"{_as_int(usage_obj.get('total_tokens')):,}".rjust(10)
            cache_pct = _opt_float(usage_obj.get("cache_hit_pct"))
            cache_txt = f"{cache_pct:.1f}%".rjust(7) if cache_pct is not None else "-".rjust(7)
            avg_speed = _opt_float(usage_obj.get("avg_tok_s"))
            speed_txt = (
                f"{avg_speed:.1f}".rjust(6) if avg_speed is not None else "-".rjust(6)
            )
        else:
            tok = "-".rjust(10)
            cache_txt = "-".rjust(7)
            speed_txt = "-".rjust(6)

        active = _one_line(
            worker.get("active_tool") or worker.get("last_message"), "-", limit=28
        )
        lines.append(
            f" {label}  {worker_state}  {elapsed}  {idle}  {step}  {tools}  "
            f"{tok}  {cache_txt}  {speed_txt}  {active}"
        )
    return lines


def render_single(s: dict[str, Any]) -> list[str]:
    """Render a single/agentic run status document as ASCII text lines."""
    s = reconcile_liveness(s) if isinstance(s, dict) else {}
    if not isinstance(s, dict):
        s = {}

    state = _display_state(s)
    if state == "STALLED!":
        badge = "STALLED!  [! IDLE WARNING >= 45s]"
    elif state == "INTERRUPTED":
        badge = "INTERRUPTED  [bridge process not running]"
    else:
        badge = state

    lines = [
        f" SINGLE RUN  |  Mode: {_one_line(s.get('mode'), 'standard')}  |  Status: {badge}",
        f" Session : {_one_line(s.get('session_id'), '(starting...)')}",
        f" CWD     : {_one_line(s.get('cwd'))}",
        f" Task    : {_one_line(s.get('prompt_preview'), '-', limit=120)}",
        f" Time    : elapsed {_as_float(s.get('elapsed_s')):.1f}s  |  "
        f"last event {_as_float(s.get('idle_s')):.1f}s ago",
        f" Progress: turn {_as_int(s.get('turn'))}  |  "
        f"step {_as_int(s.get('step'))} ({_as_int(s.get('steps_completed'))} done)  |  "
        f"tools: {_as_int(s.get('tool_call_count'))} "
        f"({_as_int(s.get('tool_error_count'))} err)",
        f" Active  : {_one_line(s.get('active_tool') or s.get('last_message'))}",
    ]

    usage = s.get("usage") if isinstance(s.get("usage"), dict) else {}
    if usage:
        last_speed = _opt_float(usage.get("last_step_tok_s"))
        avg_speed = _opt_float(usage.get("avg_tok_s"))
        spd_last = f"{last_speed:.1f} tok/s" if last_speed is not None else "-"
        spd_avg = f"{avg_speed:.1f} tok/s" if avg_speed is not None else "-"
        lines.extend(
            [
                f" Tokens  : in {_as_int(usage.get('input_tokens')):,}  |  "
                f"out {_as_int(usage.get('output_tokens')):,}  |  "
                f"reason {_as_int(usage.get('reasoning_tokens')):,}  |  "
                f"total {_as_int(usage.get('total_tokens')):,}",
                f" Cache   : read {_as_int(usage.get('cache_read_tokens')):,}  |  "
                f"write {_as_int(usage.get('cache_write_tokens')):,}  |  "
                f"hit {cache_bar(usage.get('cache_hit_pct'))}",
                f" Speed   : last step {spd_last}  |  avg {spd_avg}",
            ]
        )
    else:
        lines.append(" Tokens  : (waiting for first step_end usage report...)")
    return lines


def _tail_lines(logs_dir: Path, max_lines: int = 8) -> list[str]:
    latest_log = logs_dir / "latest.log"
    if not latest_log.is_file():
        return []
    try:
        raw_lines = latest_log.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return []
    tail = raw_lines[-max_lines:]
    if not tail:
        return []
    output = [" " + SEPARATOR, " Recent Single-Run Log:"]
    for line in tail:
        output.append(f"  {line[:105]}")
    return output


def render(logs_dir: Path | None = None) -> str:
    """Render the full dashboard for *logs_dir* (or the default logs directory)."""
    logs_path = resolve_logs_dir(logs_dir)
    single_raw = _latest_single(logs_path)
    swarm_raw = _latest_swarm(logs_path)

    if single_raw is None and swarm_raw is None:
        return "\n".join(
            [
                "DeepSeek Harness Live Monitor (agy-dsh-bridge)",
                HEADER_RULE,
                "Waiting for first /dsh, /dsh agentic, or /dsh swarm run...",
                f"(Watching {logs_path})",
                "Press Ctrl+C to exit.",
            ]
        )

    single = reconcile_liveness(single_raw) if single_raw is not None else None
    swarm = reconcile_liveness(swarm_raw) if swarm_raw is not None else None
    if not isinstance(single, dict):
        single = single_raw
    if not isinstance(swarm, dict):
        swarm = swarm_raw

    header = [
        HEADER_RULE,
        " DeepSeek Harness Live Monitor (agy-dsh-bridge)  -  Single / Agentic / Parallel Swarm",
        HEADER_RULE,
    ]

    single_ts = str((single or {}).get("updated_at") or "")
    swarm_ts = str((swarm or {}).get("updated_at") or "")
    swarm_running = swarm is not None and _is_active((swarm or {}).get("state"))

    body: list[str] = []
    if swarm is not None and (swarm_running or single is None or swarm_ts >= single_ts):
        body.extend(render_swarm(swarm))
        if single is not None:
            body.append(" " + SEPARATOR)
            body.extend(render_single(single))
    elif single is not None:
        body.extend(render_single(single))
        if swarm is not None:
            body.append(" " + SEPARATOR)
            body.extend(render_swarm(swarm))

    tail: list[str] = []
    if not swarm_running:
        tail = _tail_lines(logs_path)

    footer = [
        HEADER_RULE,
        f" Press Ctrl+C to exit.   Logs: {logs_path}  "
        "(workers/*.log | swarms/*.json)",
    ]
    return "\n".join(header + body + tail + footer)


# ---------------------------------------------------------------------------
# Terminal output and CLI
# ---------------------------------------------------------------------------


def _write(text: str) -> None:
    """Write *text* without raising UnicodeEncodeError on legacy consoles."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        safe = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
    except Exception:
        safe = text.encode("ascii", errors="backslashreplace").decode("ascii")
    try:
        sys.stdout.write(safe)
        sys.stdout.flush()
    except Exception:
        try:
            sys.stdout.buffer.write(safe.encode("utf-8", errors="replace"))
            sys.stdout.buffer.flush()
        except Exception:
            pass


def clear_screen() -> None:
    if sys.stdout.isatty():
        _write("\033[2J\033[H")
    else:
        _write("\n" + HEADER_RULE + "\n")


def _configure_stdout() -> None:
    if os.name == "nt":
        try:
            # Enables ANSI escape processing on Windows terminals when supported.
            os.system("")
        except Exception:
            pass
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(errors="replace")
        except Exception:
            pass


def _print_worker_log(logs_dir: Path, query: str, max_lines: int = 60) -> int:
    """Print the tail of the newest worker log matching *query*."""
    workers_dir = logs_dir / "workers"
    needle = query.strip().lower()

    log_paths: list[Path] = []
    if workers_dir.is_dir():
        try:
            log_paths = [p for p in workers_dir.glob("*.log") if p.is_file()]
        except OSError:
            log_paths = []

    exact: list[tuple[float, Path]] = []
    fuzzy: list[tuple[float, Path]] = []
    for log_path in log_paths:
        try:
            mtime = log_path.stat().st_mtime
        except OSError:
            continue
        stem = log_path.stem
        meta = _read_json(workers_dir / f"{stem}.json") or {}
        meta_id = str(meta.get("worker_id") or meta.get("id") or "").strip()
        is_exact = stem == query or (meta_id and meta_id == query)
        label = str(meta.get("label") or "").strip()
        filename_hit = needle in log_path.name.lower()
        label_hit = bool(needle and label and needle in label.lower())
        if is_exact:
            exact.append((mtime, log_path))
        elif filename_hit or label_hit:
            fuzzy.append((mtime, log_path))

    matches = exact or fuzzy
    if not matches:
        _write(f"No worker log found matching '{query}' under {workers_dir}\n")
        return 1

    matches.sort(key=lambda item: item[0], reverse=True)
    chosen = matches[0][1]
    try:
        raw_lines = chosen.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as exc:
        _write(f"Failed to read worker log {chosen}: {exc}\n")
        return 1

    tail = raw_lines[-max_lines:]
    _write("\n".join(tail) + ("\n" if tail else ""))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="watch-dsh",
        description="Live terminal dashboard for single runs, agentic runs, and swarms.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="render once and exit 0 (great for tests/scripts)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=0.5,
        help="refresh interval in seconds (default: 0.5)",
    )
    parser.add_argument(
        "--logs-dir",
        type=Path,
        default=None,
        help="override the bridge logs directory",
    )
    parser.add_argument(
        "--no-clear",
        action="store_true",
        help="do not emit ANSI clear screen codes",
    )
    parser.add_argument(
        "--web",
        action="store_true",
        help="launch the local HTTP/SSE web dashboard instead",
    )
    parser.add_argument("--host", default="127.0.0.1", help="web bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="web bind port (default: 8765)")
    parser.add_argument(
        "--no-open",
        action="store_true",
        help="do not open a browser window when launching --web",
    )
    parser.add_argument(
        "--worker",
        metavar="ID_OR_LABEL",
        default=None,
        help="print the last 60 lines of the newest matching worker log and exit",
    )
    args = parser.parse_args(argv)

    _configure_stdout()
    logs_dir = args.logs_dir if args.logs_dir is not None else None

    if args.worker is not None:
        return _print_worker_log(resolve_logs_dir(logs_dir), args.worker)

    if args.web:
        from agy_dsh_bridge import web_watch

        return web_watch.serve(
            logs_dir=logs_dir,
            host=args.host,
            port=args.port,
            open_browser=not args.no_open,
        )

    if args.once:
        _write(render(logs_dir) + "\n")
        return 0

    interval = _as_float(args.interval, 0.5)
    if interval <= 0:
        interval = 0.5

    try:
        while True:
            if not args.no_clear:
                clear_screen()
            _write(render(logs_dir) + "\n")
            time.sleep(interval)
    except KeyboardInterrupt:
        _write("\nStopped.\n")
        return 0


if __name__ == "__main__":
    sys.exit(main())
