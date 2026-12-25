"""Thread-safe job and worker-process registry for the agy-dsh bridge.

Tracks active worker processes (``subprocess.Popen``) and background jobs so
callers can cancel work, wait for completion, and inspect what is running.

Process termination is delegated to :func:`agy_dsh_bridge.discovery.kill_process_tree`
so the same cross-platform behaviour (Windows process-tree termination, POSIX
process groups) is reused.

Uses only the Python standard library (Python >= 3.10).
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

# Allow both `python src/agy_dsh_bridge/jobs.py` and
# `python -m agy_dsh_bridge.jobs`.
if __package__ in (None, ""):
    _SRC_DIR = Path(__file__).resolve().parent.parent
    if str(_SRC_DIR) not in sys.path:
        sys.path.insert(0, str(_SRC_DIR))

from agy_dsh_bridge.discovery import kill_process_tree


def _proc_is_active(proc: Any) -> bool:
    """Return True when ``proc`` looks like a still-running Popen."""
    if proc is None:
        return False
    try:
        return proc.poll() is None
    except Exception:
        return False


class JobRegistry:
    """Thread-safe registry of worker processes and background jobs."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._procs: dict[str, Any] = {}
        self._worker_swarm: dict[str, str | None] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._swarm_events: dict[str, threading.Event] = {}
        self._jobs: dict[str, dict[str, Any]] = {}

    # -- worker process tracking -------------------------------------------
    def register_proc(
        self,
        worker_id: str,
        proc: Any,
        swarm_id: str | None = None,
    ) -> None:
        """Register a worker process, optionally associated with a swarm."""
        with self._lock:
            self._procs[worker_id] = proc
            self._worker_swarm[worker_id] = swarm_id
            self._cancel_events.setdefault(worker_id, threading.Event())

    def unregister_proc(self, worker_id: str) -> None:
        """Forget a worker process and its cancellation state."""
        with self._lock:
            self._procs.pop(worker_id, None)
            self._worker_swarm.pop(worker_id, None)
            self._cancel_events.pop(worker_id, None)

    def is_cancelled(self, worker_id: str, swarm_id: str | None = None) -> bool:
        """Return True if this worker or its swarm has been cancelled."""
        with self._lock:
            event = self._cancel_events.get(worker_id)
            if event is not None and event.is_set():
                return True
            if swarm_id is not None:
                swarm_event = self._swarm_events.get(swarm_id)
                if swarm_event is not None and swarm_event.is_set():
                    return True
            return False

    # -- cancellation ------------------------------------------------------
    def cancel(self, target_id: str) -> dict[str, Any]:
        """Cancel a worker, a whole swarm, or a background job.

        ``target_id`` matches an exact ``worker_id``, a ``swarm_id`` (cancelling
        every process in that swarm), or a background ``job_id``. Matching
        cancellation events are set and every active matching process is
        terminated via ``kill_process_tree``.
        """
        target = str(target_id)
        active_procs: list[Any] = []
        with self._lock:
            members: set[str] = set()
            if target in self._procs or target in self._worker_swarm:
                members.add(target)
            for worker_id, swarm_id in self._worker_swarm.items():
                if swarm_id is not None and swarm_id == target:
                    members.add(worker_id)

            # Record cancellation broadly so late-registering members observe it.
            self._cancel_events.setdefault(target, threading.Event()).set()
            self._swarm_events.setdefault(target, threading.Event()).set()

            for worker_id in members:
                self._cancel_events.setdefault(worker_id, threading.Event()).set()
                proc = self._procs.get(worker_id)
                if _proc_is_active(proc):
                    active_procs.append(proc)

            was_active = bool(active_procs)

            job = self._jobs.get(target)
            if job is not None:
                cancel_event = job.get("cancel_event")
                if cancel_event is not None:
                    cancel_event.set()
                if not job["done"].is_set():
                    was_active = True

            cancelled_workers = sorted(members)

        # Kill outside the lock: kill_process_tree may block on taskkill.
        for proc in active_procs:
            try:
                kill_process_tree(proc)
            except Exception:
                pass

        return {
            "target_id": target,
            "cancelled_workers": cancelled_workers,
            "was_active": was_active,
        }

    # -- background jobs ---------------------------------------------------
    def submit_async(
        self,
        job_id: str,
        fn: Callable[[], Any],
        kind: str = "swarm",
    ) -> None:
        """Run ``fn`` in a daemon thread and record its outcome."""
        job: dict[str, Any] = {
            "kind": kind,
            "done": threading.Event(),
            "result": None,
            "error": None,
            "started_at": time.time(),
            "cancel_event": threading.Event(),
            "thread": None,
        }

        def runner() -> None:
            try:
                job["result"] = fn()
            except BaseException as exc:  # noqa: BLE001 - record any failure
                job["error"] = f"{type(exc).__name__}: {exc}"
            finally:
                job["done"].set()

        thread = threading.Thread(target=runner, name=f"job-{job_id}", daemon=True)
        job["thread"] = thread
        with self._lock:
            self._jobs[job_id] = job
        thread.start()

    def wait_job(
        self,
        job_id: str,
        max_wait_seconds: float = 120.0,
    ) -> dict[str, Any]:
        """Wait up to a clamped timeout for ``job_id`` and return its state."""
        try:
            requested = float(max_wait_seconds)
        except (TypeError, ValueError):
            requested = 120.0
        wait_seconds = min(max(0.1, requested), 150.0)

        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return {
                    "job_id": job_id,
                    "found": False,
                    "done": False,
                    "kind": None,
                    "result": None,
                    "error": None,
                }
            done_event = job["done"]

        done_event.wait(wait_seconds)

        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return {
                    "job_id": job_id,
                    "found": False,
                    "done": False,
                    "kind": None,
                    "result": None,
                    "error": None,
                }
            return {
                "job_id": job_id,
                "found": True,
                "done": job["done"].is_set(),
                "kind": job["kind"],
                "result": job["result"],
                "error": job["error"],
            }

    # -- introspection -----------------------------------------------------
    def list_active(self) -> dict[str, list[str]]:
        """Return currently active job ids and worker ids."""
        with self._lock:
            active_jobs = [
                job_id
                for job_id, job in self._jobs.items()
                if not job["done"].is_set()
            ]
            active_workers = [
                worker_id
                for worker_id, proc in self._procs.items()
                if _proc_is_active(proc)
            ]
        return {
            "active_jobs": sorted(active_jobs),
            "active_workers": sorted(active_workers),
        }
