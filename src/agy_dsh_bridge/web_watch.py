#!/usr/bin/env python3
"""Zero-dependency local HTTP + SSE dashboard for agy-dsh-bridge.

Serves a single-page dashboard bound to 127.0.0.1 by default, reading worker
and swarm status JSON from the bridge logs directory. Standard library only
(Python >= 3.10).
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

# Allow both `python src/agy_dsh_bridge/web_watch.py` and `python -m agy_dsh_bridge.web_watch`.
if __package__ in (None, ""):
    _SRC_DIR = Path(__file__).resolve().parent.parent
    if str(_SRC_DIR) not in sys.path:
        sys.path.insert(0, str(_SRC_DIR))

try:  # Reuse discovery when available.
    from agy_dsh_bridge.discovery import resolve_logs_dir as _external_resolve_logs_dir
except Exception:  # pragma: no cover - fallback defined below
    _external_resolve_logs_dir = None

try:  # Reuse telemetry liveness reconciliation when available.
    from agy_dsh_bridge.telemetry import reconcile_liveness as _external_reconcile_liveness
except Exception:  # pragma: no cover - fallback defined below
    _external_reconcile_liveness = None


EVENT_INTERVAL_SECONDS = 1.0
LOG_TAIL_LINES = 200
_WORKER_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_TERMINAL_STATES = frozenset(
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


# ---------------------------------------------------------------------------
# Discovery + liveness helpers (with clean fallbacks)
# ---------------------------------------------------------------------------


def resolve_logs_dir(logs_dir: Path | None = None) -> Path:
    """Resolve the bridge logs directory, preferring discovery when available."""
    if logs_dir is not None:
        return Path(logs_dir)
    if _external_resolve_logs_dir is not None:
        try:
            result = _external_resolve_logs_dir()
            if result:
                return Path(result)
        except Exception:
            pass
    override = os.environ.get("DSH_BRIDGE_LOGS_DIR")
    if override:
        return Path(override).expanduser()
    dsh_home = os.environ.get("DSH_HOME")
    base = Path(dsh_home).expanduser() if dsh_home else (Path.home() / ".dsh")
    return base / "bridge-logs"


def _pid_alive(pid: Any) -> bool:
    if pid is None:
        return False
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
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


def _fallback_reconcile_liveness(snap: Any) -> Any:
    out = copy.deepcopy(snap)
    if not isinstance(out, dict):
        return out
    if out.get("state") in ("starting", "running", "queued") and out.get("bridge_pid"):
        if not _pid_alive(out.get("bridge_pid")):
            out["state"] = "interrupted"
            out["stalled"] = False
            out["last_message"] = "Interrupted (bridge process exited)"
    return out


def reconcile_liveness(snap: dict[str, Any]) -> dict[str, Any]:
    """Reconcile dead bridge PIDs via telemetry when available, else inline."""
    if _external_reconcile_liveness is not None:
        try:
            result = _external_reconcile_liveness(snap)
            if isinstance(result, dict):
                return result
        except Exception:
            pass
    result = _fallback_reconcile_liveness(snap)
    return result if isinstance(result, dict) else {}


# ---------------------------------------------------------------------------
# Logs reading / status assembly
# ---------------------------------------------------------------------------


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _latest_single(logs_dir: Path) -> dict[str, Any] | None:
    data = _read_json(logs_dir / "latest-status.json")
    return reconcile_liveness(data) if data is not None else None


def _latest_swarm(logs_dir: Path) -> dict[str, Any] | None:
    swarms_dir = logs_dir / "swarms"
    if not swarms_dir.is_dir():
        return None
    scored: list[tuple[float, Path]] = []
    try:
        for path in swarms_dir.glob("*.json"):
            try:
                if path.is_file():
                    scored.append((path.stat().st_mtime, path))
            except OSError:
                continue
    except OSError:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    for _, path in scored:
        data = _read_json(path)
        if data is not None:
            return reconcile_liveness(data)
    return None


def _collect_workers(logs_dir: Path) -> list[dict[str, Any]]:
    workers_dir = logs_dir / "workers"
    if not workers_dir.is_dir():
        return []
    workers: list[dict[str, Any]] = []
    try:
        for path in workers_dir.glob("*.json"):
            data = _read_json(path)
            if data is None:
                continue
            reconciled = reconcile_liveness(data)
            if not reconciled.get("worker_id"):
                reconciled["worker_id"] = path.stem
            workers.append(reconciled)
    except OSError:
        return workers
    workers.sort(key=lambda w: str(w.get("worker_id") or ""))
    return workers


def build_status(logs_dir: Path) -> dict[str, Any]:
    """Build the full status payload with liveness reconciled everywhere."""
    logs = Path(logs_dir)
    return {
        "logs_dir": str(logs),
        "single": _latest_single(logs),
        "swarm": _latest_swarm(logs),
        "workers": _collect_workers(logs),
    }


def _tail_file(path: Path, max_lines: int = LOG_TAIL_LINES) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            remaining = fh.tell()
            block = 16 * 1024
            data = b""
            while remaining > 0 and data.count(b"\n") <= max_lines:
                size = min(block, remaining)
                remaining -= size
                fh.seek(remaining)
                data = fh.read(size) + data
        text = data.decode("utf-8", errors="replace")
        lines = text.splitlines()
        return "\n".join(lines[-max_lines:])
    except OSError:
        return ""


def is_safe_worker_id(worker_id: str) -> bool:
    """Return True only for a flat, safe worker id (no traversal)."""
    if not isinstance(worker_id, str) or not worker_id:
        return False
    if ".." in worker_id or "/" in worker_id or "\\" in worker_id:
        return False
    return bool(_WORKER_ID_RE.match(worker_id))


# ---------------------------------------------------------------------------
# HTML dashboard (single page; all worker data inserted via textContent)
# ---------------------------------------------------------------------------


_DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DSH Swarm Monitor</title>
<style>
  :root {
    --bg: #f4f6f9;
    --panel: #ffffff;
    --panel-alt: #f8fafc;
    --text: #18202a;
    --muted: #5b6672;
    --border: #e1e6ec;
    --accent: #2563eb;
    --accent-soft: rgba(37, 99, 235, 0.14);
    --shadow: 0 1px 3px rgba(15, 23, 42, 0.08);
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
  }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) {
      --bg: #0d1117;
      --panel: #161b22;
      --panel-alt: #1c2330;
      --text: #e6edf3;
      --muted: #8b98a5;
      --border: #2a3340;
      --accent: #4f8cff;
      --accent-soft: rgba(79, 140, 255, 0.18);
      --shadow: 0 1px 3px rgba(0, 0, 0, 0.4);
    }
  }
  :root[data-theme="dark"] {
    --bg: #0d1117;
    --panel: #161b22;
    --panel-alt: #1c2330;
    --text: #e6edf3;
    --muted: #8b98a5;
    --border: #2a3340;
    --accent: #4f8cff;
    --accent-soft: rgba(79, 140, 255, 0.18);
    --shadow: 0 1px 3px rgba(0, 0, 0, 0.4);
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    font-size: 14px;
    line-height: 1.45;
  }
  .topbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 14px 20px;
    background: var(--panel);
    border-bottom: 1px solid var(--border);
    position: sticky;
    top: 0;
    z-index: 10;
  }
  .brand { display: flex; align-items: center; gap: 10px; min-width: 0; }
  .brand h1 { margin: 0; font-size: 16px; font-weight: 650; white-space: nowrap; }
  .dot {
    width: 9px; height: 9px; border-radius: 50%;
    background: #22c55e; box-shadow: 0 0 0 3px rgba(34, 197, 94, 0.18);
    flex: none;
  }
  .conn {
    font-size: 12px; color: var(--muted); white-space: nowrap;
    padding: 2px 8px; border: 1px solid var(--border); border-radius: 999px;
  }
  .theme-btn {
    background: var(--panel-alt); color: var(--text);
    border: 1px solid var(--border); border-radius: 8px;
    padding: 6px 10px; cursor: pointer; font-size: 13px;
  }
  .theme-btn:hover { border-color: var(--accent); }
  main { max-width: 1280px; margin: 0 auto; padding: 18px 16px 40px; }
  .cards {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
    gap: 12px;
    margin-bottom: 16px;
  }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 14px 16px;
    box-shadow: var(--shadow);
    min-width: 0;
  }
  .card-label {
    font-size: 11px; letter-spacing: 0.06em; text-transform: uppercase;
    color: var(--muted); margin-bottom: 6px;
  }
  .card-value { font-size: 22px; font-weight: 700; font-variant-numeric: tabular-nums; }
  .card-value.mono { font-family: var(--mono); font-size: 15px; word-break: break-all; }
  .card-sub { font-size: 12px; color: var(--muted); margin-top: 6px; word-break: break-word; }
  .bar {
    height: 10px; border-radius: 999px; background: var(--panel-alt);
    overflow: hidden; border: 1px solid var(--border); margin-top: 4px;
  }
  .bar-fill {
    height: 100%; width: 0%;
    background: linear-gradient(90deg, #22c55e, #16a34a);
    transition: width 0.35s ease;
  }
  .panel {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    box-shadow: var(--shadow);
    margin-bottom: 16px;
    overflow: hidden;
  }
  .panel-head {
    display: flex; align-items: center; gap: 10px;
    padding: 12px 16px; border-bottom: 1px solid var(--border);
  }
  .panel-head h2 { margin: 0; font-size: 14px; font-weight: 650; }
  .badge {
    font-size: 11px; color: var(--muted); border: 1px solid var(--border);
    border-radius: 999px; padding: 2px 8px; background: var(--panel-alt);
  }
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; min-width: 860px; }
  th, td { padding: 9px 12px; text-align: left; white-space: nowrap; }
  th {
    font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em;
    color: var(--muted); background: var(--panel-alt);
    border-bottom: 1px solid var(--border); font-weight: 600;
  }
  td { border-bottom: 1px solid var(--border); }
  tbody tr { cursor: pointer; }
  tbody tr:hover { background: var(--panel-alt); }
  tbody tr.selected { background: var(--accent-soft); }
  tbody tr:last-child td { border-bottom: none; }
  .num { text-align: right; font-variant-numeric: tabular-nums; }
  .mono { font-family: var(--mono); }
  .ellipsis { max-width: 260px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .pill {
    display: inline-block; padding: 2px 9px; border-radius: 999px;
    font-size: 11px; font-weight: 700; letter-spacing: 0.02em;
    border: 1px solid transparent; white-space: nowrap;
  }
  .st-running { background: rgba(37, 99, 235, 0.15); color: #2563eb; border-color: rgba(37, 99, 235, 0.35); }
  .st-completed { background: rgba(34, 197, 94, 0.15); color: #16a34a; border-color: rgba(34, 197, 94, 0.35); }
  .st-failed { background: rgba(239, 68, 68, 0.15); color: #dc2626; border-color: rgba(239, 68, 68, 0.35); }
  .st-timeout { background: rgba(245, 158, 11, 0.16); color: #b45309; border-color: rgba(245, 158, 11, 0.35); }
  .st-interrupted { background: rgba(168, 85, 247, 0.16); color: #9333ea; border-color: rgba(168, 85, 247, 0.35); }
  .st-cancelled { background: rgba(107, 114, 128, 0.18); color: #4b5563; border-color: rgba(107, 114, 128, 0.35); }
  .st-stalled { background: rgba(239, 68, 68, 0.22); color: #b91c1c; border-color: rgba(239, 68, 68, 0.5); }
  .st-pending { background: rgba(245, 158, 11, 0.14); color: #b45309; border-color: rgba(245, 158, 11, 0.3); }
  .st-unknown { background: rgba(107, 114, 128, 0.14); color: #6b7280; border-color: rgba(107, 114, 128, 0.3); }
  :root[data-theme="dark"] .st-completed { color: #4ade80; }
  :root[data-theme="dark"] .st-running { color: #60a5fa; }
  :root[data-theme="dark"] .st-failed { color: #f87171; }
  :root[data-theme="dark"] .st-stalled { color: #fca5a5; }
  :root[data-theme="dark"] .st-interrupted { color: #c084fc; }
  :root[data-theme="dark"] .st-timeout { color: #fbbf24; }
  :root[data-theme="dark"] .st-cancelled { color: #9ca3af; }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) .st-completed { color: #4ade80; }
    :root:not([data-theme="light"]) .st-running { color: #60a5fa; }
    :root:not([data-theme="light"]) .st-failed { color: #f87171; }
    :root:not([data-theme="light"]) .st-stalled { color: #fca5a5; }
    :root:not([data-theme="light"]) .st-interrupted { color: #c084fc; }
    :root:not([data-theme="light"]) .st-timeout { color: #fbbf24; }
    :root:not([data-theme="light"]) .st-cancelled { color: #9ca3af; }
  }
  .empty { padding: 18px 16px; color: var(--muted); font-size: 13px; }
  .log {
    margin: 0; padding: 14px 16px; font-family: var(--mono); font-size: 12px;
    line-height: 1.5; white-space: pre-wrap; word-break: break-word;
    max-height: 420px; overflow: auto; background: var(--panel-alt); color: var(--text);
  }
  @media (max-width: 640px) {
    .topbar { padding: 10px 12px; }
    .brand h1 { font-size: 14px; }
    .conn { display: none; }
    main { padding: 12px 10px 32px; }
    .card-value { font-size: 19px; }
  }
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">
    <span class="dot" id="pulse"></span>
    <h1>DSH Swarm Monitor</h1>
    <span class="conn" id="conn">connecting&#8230;</span>
  </div>
  <button class="theme-btn" id="theme-btn" type="button" title="Toggle dark/light">&#9680; Theme</button>
</header>
<main>
  <section class="cards">
    <div class="card">
      <div class="card-label">Swarm</div>
      <div class="card-value mono" id="swarm-id">&#8212;</div>
      <div class="card-sub" id="swarm-meta">&#8212;</div>
    </div>
    <div class="card">
      <div class="card-label">Total Tokens</div>
      <div class="card-value" id="total-tokens">0</div>
      <div class="card-sub" id="token-sub">&#8212;</div>
    </div>
    <div class="card">
      <div class="card-label">Cache Hit</div>
      <div class="bar"><div class="bar-fill" id="cache-fill"></div></div>
      <div class="card-sub" id="cache-pct">&#8212;</div>
    </div>
    <div class="card">
      <div class="card-label">Effective Swarm Speed</div>
      <div class="card-value" id="swarm-speed">&#8212;</div>
      <div class="card-sub" id="speed-sub">output tok/s</div>
    </div>
  </section>

  <section class="panel">
    <div class="panel-head">
      <h2>Workers</h2>
      <span class="badge" id="worker-count">0</span>
      <span class="badge" id="worker-counts">&#8212;</span>
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Worker</th>
            <th>State</th>
            <th class="num">Elapsed</th>
            <th class="num">Idle</th>
            <th class="num">Step</th>
            <th class="num">Tools</th>
            <th class="num">Tokens</th>
            <th class="num">Cache</th>
            <th class="num">Tok/s</th>
            <th>Active</th>
          </tr>
        </thead>
        <tbody id="worker-body"></tbody>
      </table>
      <div class="empty" id="workers-empty">No workers reported yet.</div>
    </div>
  </section>

  <section class="panel">
    <div class="panel-head">
      <h2 id="log-title">Worker Log</h2>
      <span class="badge" id="log-hint">select a worker row</span>
    </div>
    <pre class="log" id="log-body">Click a worker row to load its log tail.</pre>
  </section>
</main>

<script>
(function () {
  "use strict";

  var THEME_KEY = "agy-dsh-theme";
  var ACTIVE = ["RUNNING", "STARTING", "QUEUED", "PENDING", "IN_PROGRESS", "WORKING", "ACTIVE"];
  var TERMINAL = ["COMPLETED", "COMPLETE", "DONE", "SUCCESS", "SUCCEEDED", "FAILED", "ERROR",
                  "CANCELLED", "CANCELED", "TIMEOUT", "TIMED_OUT", "INTERRUPTED", "ABORTED", "SKIPPED"];

  // ---- Theme -------------------------------------------------------------
  try {
    var savedTheme = localStorage.getItem(THEME_KEY);
    if (savedTheme) { document.documentElement.setAttribute("data-theme", savedTheme); }
  } catch (e) { /* ignore */ }

  function initThemeButton() {
    var btn = document.getElementById("theme-btn");
    if (!btn) { return; }
    btn.addEventListener("click", function () {
      var cur = document.documentElement.getAttribute("data-theme");
      var next;
      if (cur === "dark") { next = "light"; }
      else if (cur === "light") { next = "dark"; }
      else {
        var prefersDark = window.matchMedia &&
          window.matchMedia("(prefers-color-scheme: dark)").matches;
        next = prefersDark ? "light" : "dark";
      }
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem(THEME_KEY, next); } catch (e) { /* ignore */ }
    });
  }

  // ---- Helpers -----------------------------------------------------------
  function num(v) { var n = Number(v); return isFinite(n) ? n : 0; }
  function fmtInt(v) { return Math.round(num(v)).toLocaleString(); }
  function fmtNum(v) {
    if (v === null || v === undefined || v === "") { return "-"; }
    var n = Number(v);
    if (!isFinite(n)) { return "-"; }
    return n.toFixed(1);
  }
  function setText(id, text) {
    var node = document.getElementById(id);
    if (node) { node.textContent = text; }
  }
  function make(tag, className, text) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    return node;
  }
  function displayState(worker) {
    var raw = worker && worker.state !== undefined && worker.state !== null
      ? String(worker.state).trim() : "";
    var upper = raw ? raw.toUpperCase() : "UNKNOWN";
    if (TERMINAL.indexOf(upper) !== -1) { return upper; }
    var idle = num(worker && worker.idle_s);
    if (ACTIVE.indexOf(upper) !== -1 && (worker && worker.stalled === true || idle >= 45)) {
      return "STALLED!";
    }
    return upper;
  }
  function stateClass(state) {
    var s = String(state || "").replace("!", "").toLowerCase();
    if (s === "completed" || s === "complete" || s === "done" || s === "success" || s === "succeeded") { return "st-completed"; }
    if (s === "failed" || s === "error") { return "st-failed"; }
    if (s === "timeout" || s === "timed_out") { return "st-timeout"; }
    if (s === "interrupted") { return "st-interrupted"; }
    if (s === "cancelled" || s === "canceled") { return "st-cancelled"; }
    if (s === "stalled") { return "st-stalled"; }
    if (s === "running" || s === "active" || s === "working" || s === "in_progress") { return "st-running"; }
    if (s === "starting" || s === "queued" || s === "pending") { return "st-pending"; }
    return "st-unknown";
  }

  // ---- Worker selection + log tail --------------------------------------
  var selectedWorkerId = null;

  function loadWorkerLog(workerId) {
    selectedWorkerId = workerId;
    setText("log-title", "Worker Log \u2014 " + workerId);
    setText("log-hint", "loading\u2026");
    var body = document.getElementById("log-body");
    if (body) { body.textContent = "Loading\u2026"; }
    // Mark selected row.
    var rows = document.querySelectorAll("#worker-body tr");
    for (var i = 0; i < rows.length; i++) {
      if (rows[i].getAttribute("data-worker-id") === workerId) {
        rows[i].classList.add("selected");
      } else {
        rows[i].classList.remove("selected");
      }
    }
    fetch("/api/worker/" + encodeURIComponent(workerId) + "/log")
      .then(function (resp) {
        if (!resp.ok) { throw new Error("HTTP " + resp.status); }
        return resp.text();
      })
      .then(function (text) {
        if (body) { body.textContent = text && text.length ? text : "(empty log)"; }
        setText("log-hint", "last 200 lines");
      })
      .catch(function (err) {
        if (body) { body.textContent = "Failed to load log: " + String(err && err.message ? err.message : err); }
        setText("log-hint", "error");
      });
  }

  // ---- Table + cards rendering ------------------------------------------
  function workerList(status) {
    var swarm = status && status.swarm;
    if (swarm && swarm.workers) {
      var list = [];
      if (Array.isArray(swarm.workers)) {
        list = swarm.workers.slice();
      } else {
        for (var key in swarm.workers) {
          if (Object.prototype.hasOwnProperty.call(swarm.workers, key)) {
            var w = swarm.workers[key];
            if (w && typeof w === "object") {
              if (!w.worker_id) { w = Object.assign({}, w, { worker_id: key }); }
              list.push(w);
            }
          }
        }
      }
      if (list.length) { return list; }
    }
    return (status && Array.isArray(status.workers)) ? status.workers : [];
  }

  function renderWorkers(workers) {
    var body = document.getElementById("worker-body");
    var empty = document.getElementById("workers-empty");
    if (!body) { return; }
    while (body.firstChild) { body.removeChild(body.firstChild); }

    if (!workers.length) {
      if (empty) { empty.style.display = "block"; }
      setText("worker-count", "0");
      return;
    }
    if (empty) { empty.style.display = "none"; }
    setText("worker-count", String(workers.length));

    for (var i = 0; i < workers.length; i++) {
      var w = workers[i] || {};
      var wid = String(w.worker_id || w.id || w.label || ("worker-" + i));
      var usage = (w.usage && typeof w.usage === "object") ? w.usage : {};
      var state = displayState(w);

      var tr = document.createElement("tr");
      tr.setAttribute("data-worker-id", wid);
      if (wid === selectedWorkerId) { tr.classList.add("selected"); }

      // Worker label / id
      var tdLabel = make("td", "ellipsis");
      var labelText = w.label ? String(w.label) : wid;
      tdLabel.appendChild(make("span", "mono", labelText));
      tdLabel.title = labelText;
      tr.appendChild(tdLabel);

      // State pill
      var tdState = make("td", "");
      tdState.appendChild(make("span", "pill " + stateClass(state), state));
      tr.appendChild(tdState);

      // Numeric columns
      tr.appendChild(make("td", "num mono", fmtNum(w.elapsed_s) + "s"));
      tr.appendChild(make("td", "num mono", Math.round(num(w.idle_s)) + "s"));
      tr.appendChild(make("td", "num mono", fmtInt(w.steps_completed)));
      tr.appendChild(make("td", "num mono", fmtInt(w.tool_call_count)));

      var totalTok = usage.total_tokens !== undefined && usage.total_tokens !== null
        ? fmtInt(usage.total_tokens) : "-";
      tr.appendChild(make("td", "num mono", totalTok));

      var cache = (usage.cache_hit_pct === null || usage.cache_hit_pct === undefined)
        ? "-" : (fmtNum(usage.cache_hit_pct) + "%");
      tr.appendChild(make("td", "num mono", cache));

      var speed = (usage.avg_tok_s === null || usage.avg_tok_s === undefined)
        ? "-" : fmtNum(usage.avg_tok_s);
      tr.appendChild(make("td", "num mono", speed));

      var activeText = w.active_tool
        ? String(w.active_tool)
        : (w.last_message ? String(w.last_message) : "-");
      var tdActive = make("td", "ellipsis", activeText);
      tdActive.title = activeText;
      tr.appendChild(tdActive);

      (function (workerId) {
        tr.addEventListener("click", function () { loadWorkerLog(workerId); });
      })(wid);

      body.appendChild(tr);
    }
  }

  function renderCounts(workers) {
    var counts = {};
    for (var i = 0; i < workers.length; i++) {
      var st = displayState(workers[i]);
      counts[st] = (counts[st] || 0) + 1;
    }
    var parts = [];
    for (var key in counts) {
      if (Object.prototype.hasOwnProperty.call(counts, key)) {
        parts.push(key + "=" + counts[key]);
      }
    }
    setText("worker-counts", parts.length ? parts.join("  ") : "\u2014");
  }

  function render(status) {
    if (!status || typeof status !== "object") { return; }
    var swarm = (status.swarm && typeof status.swarm === "object") ? status.swarm : null;
    var single = (status.single && typeof status.single === "object") ? status.single : null;
    var run = swarm || single || {};
    var workers = workerList(status);

    // Header / swarm card
    var swarmId = swarm && swarm.swarm_id ? String(swarm.swarm_id)
      : (single ? String(single.label || single.worker_id || single.session_id || "single-run") : "\u2014");
    setText("swarm-id", swarmId);

    var metaParts = [];
    var runState = run.state !== undefined && run.state !== null ? String(run.state).toUpperCase() : "UNKNOWN";
    metaParts.push("state " + runState);
    if (run.mode !== undefined && run.mode !== null) { metaParts.push(String(run.mode)); }
    if (run.elapsed_s !== undefined && run.elapsed_s !== null) { metaParts.push(fmtNum(run.elapsed_s) + "s elapsed"); }
    if (swarm && swarm.max_parallel !== undefined && swarm.total_workers !== undefined) {
      metaParts.push(swarm.max_parallel + "/" + swarm.total_workers + " parallel");
    }
    setText("swarm-meta", metaParts.join(" \u00b7 "));

    // Usage / totals
    var usage = (run.usage && typeof run.usage === "object") ? run.usage : {};
    var totalTokens = num(usage.total_tokens);
    if (!totalTokens && workers.length) {
      for (var i = 0; i < workers.length; i++) {
        var u = workers[i] && workers[i].usage;
        if (u) { totalTokens += num(u.total_tokens); }
      }
    }
    setText("total-tokens", fmtInt(totalTokens));

    var inTok = num(usage.input_tokens);
    var outTok = num(usage.output_tokens);
    var cachedTok = num(usage.cache_read_tokens);
    var subParts = [];
    if (inTok || outTok) { subParts.push("in " + fmtInt(inTok) + " / out " + fmtInt(outTok)); }
    if (cachedTok) { subParts.push("cache_read " + fmtInt(cachedTok)); }
    if (!subParts.length) { subParts.push("aggregated across workers"); }
    setText("token-sub", subParts.join(" \u00b7 "));

    // Cache hit bar
    var cachePct = usage.cache_hit_pct;
    if ((cachePct === null || cachePct === undefined) && workers.length) {
      var weighted = 0, weight = 0;
      for (var j = 0; j < workers.length; j++) {
        var wu = workers[j] && workers[j].usage;
        if (wu && wu.cache_hit_pct !== null && wu.cache_hit_pct !== undefined) {
          var wt = num(wu.total_tokens) || 1;
          weighted += num(wu.cache_hit_pct) * wt;
          weight += wt;
        }
      }
      if (weight > 0) { cachePct = weighted / weight; }
    }
    var fill = document.getElementById("cache-fill");
    if (cachePct === null || cachePct === undefined || !isFinite(Number(cachePct))) {
      if (fill) { fill.style.width = "0%"; }
      setText("cache-pct", "no data yet");
    } else {
      var clamped = Math.max(0, Math.min(100, Number(cachePct)));
      if (fill) { fill.style.width = clamped.toFixed(1) + "%"; }
      setText("cache-pct", fmtNum(clamped) + "% cache hit");
    }

    // Effective swarm speed
    var effSpeed = usage.effective_swarm_tok_s;
    if (effSpeed === null || effSpeed === undefined) {
      var altSpeed = usage.avg_tok_s;
      if (altSpeed !== null && altSpeed !== undefined) {
        setText("swarm-speed", fmtNum(altSpeed) + " tok/s");
        setText("speed-sub", "avg output tok/s");
      } else {
        setText("swarm-speed", "\u2014");
        setText("speed-sub", "effective output tok/s");
      }
    } else {
      setText("swarm-speed", fmtNum(effSpeed) + " tok/s");
      setText("speed-sub", "effective output tok/s");
    }

    renderWorkers(workers);
    renderCounts(workers);
  }

  // ---- Data source: SSE with fetch fallback -----------------------------
  var fallbackTimer = null;
  var eventSource = null;

  function fetchStatus() {
    return fetch("/api/status", { cache: "no-store" })
      .then(function (resp) {
        if (!resp.ok) { throw new Error("HTTP " + resp.status); }
        return resp.json();
      })
      .then(function (data) {
        render(data);
        setText("conn", "live");
      })
      .catch(function () {
        setText("conn", "offline");
      });
  }

  function startFallback() {
    if (fallbackTimer) { return; }
    setText("conn", "polling");
    fallbackTimer = window.setInterval(fetchStatus, 1000);
    fetchStatus();
  }

  function startEvents() {
    if (typeof window.EventSource !== "function") {
      startFallback();
      return;
    }
    try {
      eventSource = new EventSource("/events");
      eventSource.onopen = function () { setText("conn", "streaming (SSE)"); };
      eventSource.onmessage = function (evt) {
        try {
          var data = JSON.parse(evt.data);
          render(data);
          setText("conn", "streaming (SSE)");
        } catch (e) { /* ignore malformed frame */ }
      };
      eventSource.onerror = function () {
        if (eventSource && eventSource.readyState === 2) {
          startFallback();
        } else {
          setText("conn", "reconnecting\u2026");
        }
      };
    } catch (e) {
      startFallback();
    }
  }

  window.addEventListener("DOMContentLoaded", function () {
    initThemeButton();
    fetchStatus();
    startEvents();
  });
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTTP server / handler
# ---------------------------------------------------------------------------


class _DashboardHandler(BaseHTTPRequestHandler):
    server_version = "AgyDshWatch/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep console output clean; errors are surfaced via HTTP responses.
        return

    # -- response helpers --------------------------------------------------
    def _send_bytes(
        self,
        status: HTTPStatus | int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        try:
            self.send_response(int(status))
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if extra_headers:
                for key, value in extra_headers.items():
                    self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _send_text(self, status: HTTPStatus | int, text: str) -> None:
        self._send_bytes(status, text.encode("utf-8", errors="replace"), "text/plain; charset=utf-8")

    def _send_json(self, status: HTTPStatus | int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    # -- routing -----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            self._serve_dashboard()
        elif path == "/api/status":
            self._serve_status()
        elif path == "/events":
            self._serve_events()
        elif path.startswith("/api/worker/") and path.endswith("/log"):
            raw_id = path[len("/api/worker/") : -len("/log")]
            self._serve_worker_log(unquote(raw_id))
        else:
            self._send_text(HTTPStatus.NOT_FOUND, "Not Found")

    def _serve_dashboard(self) -> None:
        self._send_bytes(
            HTTPStatus.OK,
            _DASHBOARD_HTML.encode("utf-8"),
            "text/html; charset=utf-8",
        )

    def _serve_status(self) -> None:
        try:
            status = build_status(Path(self.server.logs_dir))  # type: ignore[attr-defined]
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return
        self._send_json(HTTPStatus.OK, status)

    def _serve_worker_log(self, worker_id: str) -> None:
        if not is_safe_worker_id(worker_id):
            self._send_text(HTTPStatus.BAD_REQUEST, "Invalid worker id")
            return

        base = Path(self.server.logs_dir) / "workers"  # type: ignore[attr-defined]
        log_path = base / f"{worker_id}.log"

        # Defense in depth: ensure the resolved path stays inside workers/.
        try:
            resolved_base = base.resolve()
            resolved_log = log_path.resolve()
            if resolved_log != resolved_base and resolved_base not in resolved_log.parents:
                self._send_text(HTTPStatus.BAD_REQUEST, "Invalid worker id")
                return
        except Exception:
            self._send_text(HTTPStatus.BAD_REQUEST, "Invalid worker id")
            return

        if not log_path.is_file():
            self._send_text(HTTPStatus.NOT_FOUND, "Worker log not found")
            return

        self._send_text(HTTPStatus.OK, _tail_file(log_path, LOG_TAIL_LINES))

    def _serve_events(self) -> None:
        try:
            self.send_response(int(HTTPStatus.OK))
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            return

        logs_dir = Path(self.server.logs_dir)  # type: ignore[attr-defined]
        try:
            while True:
                payload = json.dumps(build_status(logs_dir), ensure_ascii=False)
                self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()
                time.sleep(EVENT_INTERVAL_SECONDS)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return


def create_server(
    logs_dir: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ThreadingHTTPServer:
    """Create (but do not start) the dashboard server bound to host:port."""
    resolved = resolve_logs_dir(logs_dir)
    server = ThreadingHTTPServer((host, int(port)), _DashboardHandler)
    server.daemon_threads = True
    server.logs_dir = Path(resolved)  # type: ignore[attr-defined]
    return server


def serve(
    logs_dir: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
) -> int:
    """Start the dashboard server and block until interrupted."""
    server = create_server(logs_dir=logs_dir, host=host, port=port)
    bound_host = server.server_address[0]
    bound_port = server.server_address[1]
    display_host = "127.0.0.1" if bound_host in ("0.0.0.0", "::", "") else bound_host
    url = f"http://{display_host}:{bound_port}/"
    print(f"DSH Swarm Monitor: {url}")
    print(f"Watching logs: {server.logs_dir}")  # type: ignore[attr-defined]
    print("Press Ctrl+C to stop.")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\nStopping DSH Swarm Monitor...")
    finally:
        try:
            server.server_close()
        except Exception:
            pass
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agy-dsh-web-watch",
        description="Local HTTP + SSE dashboard for agy-dsh-bridge logs.",
    )
    parser.add_argument(
        "--logs-dir",
        type=Path,
        default=None,
        help="override the bridge logs directory",
    )
    parser.add_argument("--host", default="127.0.0.1", help="bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="bind port (default: 8765)")
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="do not open a browser window on startup",
    )
    args = parser.parse_args(argv)
    return serve(
        logs_dir=args.logs_dir,
        host=args.host,
        port=args.port,
        open_browser=not args.no_browser,
    )


if __name__ == "__main__":
    sys.exit(main())
