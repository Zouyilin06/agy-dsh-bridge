"""Discovery helpers for locating DeepSeek Harness and its runtime resources.

Only the Python standard library is used. All user-specific locations are
derived from environment variables or the current user's home directory.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

DEFAULT_PROFILE = "headless"
DSH_EXE_NAME = "DeepSeek Harness.exe"
DSH_APP_NAME = "DeepSeek Harness"
DSH_CLI_REL = (
    Path("resources")
    / "app.asar"
    / "dsh"
    / "node_modules"
    / "@deepseek-ai"
    / "dsh-desktop-host"
    / "lib"
    / "cli.js"
)
DSH_CMD_REL = Path("resources") / "runtime" / "cli" / "bin" / "dsh.cmd"
DSH_BUNDLED_PYTHON_REL = (
    Path("resources")
    / "runtime"
    / "primary-runtime"
    / "dependencies"
    / "python"
    / "python.exe"
)


def resolve_dsh_home() -> Path:
    """Return DSH_HOME or ~/.dsh."""
    env_home = os.environ.get("DSH_HOME")
    if env_home:
        return Path(env_home)
    return Path.home() / ".dsh"


def resolve_logs_dir() -> Path:
    """Return DSH_BRIDGE_LOGS_DIR or <dsh-home>/bridge-logs."""
    env_logs = os.environ.get("DSH_BRIDGE_LOGS_DIR")
    if env_logs:
        return Path(env_logs)
    return resolve_dsh_home() / "bridge-logs"


def resolve_profile() -> str:
    """Return DSH_PROFILE or the default headless profile."""
    return os.environ.get("DSH_PROFILE") or DEFAULT_PROFILE


def resolve_headless_patch_path() -> Path:
    """Return <dsh-home>/profiles/<profile>/cordis.patch.yml."""
    return resolve_dsh_home() / "profiles" / resolve_profile() / "cordis.patch.yml"


def resolve_bundled_python() -> str | None:
    """Return the bundled Windows Python executable if present."""
    if os.name != "nt":
        return None
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return None
    python_exe = Path(local_app_data) / "Programs" / DSH_APP_NAME / DSH_BUNDLED_PYTHON_REL
    if python_exe.is_file():
        return str(python_exe)
    return None


def resolve_dsh_invocation() -> tuple[list[str], dict[str, str], str]:
    """Return (argv_prefix, env_overrides, display_target)."""
    env_override = os.environ.get("DSH_CMD")
    if env_override:
        path = Path(env_override)
        if env_override.lower().endswith(".py"):
            return ([sys.executable, env_override], {}, str(path))
        return ([env_override], {}, str(path))

    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            root = Path(local_app_data) / "Programs" / DSH_APP_NAME
            exe = root / DSH_EXE_NAME
            cli_js = root / DSH_CLI_REL
            if exe.is_file() and cli_js.is_file():
                return (
                    [str(exe), "--expose-internals", str(cli_js)],
                    {"ELECTRON_RUN_AS_NODE": "1"},
                    str(exe),
                )
            cmd_path = root / DSH_CMD_REL
            if cmd_path.is_file():
                return ([str(cmd_path)], {}, str(cmd_path))
    elif sys.platform == "darwin":
        contents = Path("/Applications") / f"{DSH_APP_NAME}.app" / "Contents"
        exe = contents / "MacOS" / DSH_APP_NAME
        cli_js = contents / DSH_CLI_REL
        if exe.is_file() and cli_js.is_file():
            return (
                [str(exe), "--expose-internals", str(cli_js)],
                {"ELECTRON_RUN_AS_NODE": "1"},
                str(exe),
            )

    found = shutil.which("dsh")
    fallback_path = Path(found) if found else (Path.home() / ".local" / "bin" / "dsh")
    return ([str(fallback_path)], {}, str(fallback_path))


def is_pid_alive(pid: int | None) -> bool:
    """Return True if the given PID refers to a live process."""
    if pid is None:
        return False
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False

    if os.name == "nt":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.GetExitCodeProcess.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_ulong),
            ]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_int)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return exit_code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False

    try:
        os.kill(pid_int, 0)
        return True
    except PermissionError:
        return True
    except (ProcessLookupError, OSError):
        return False


def kill_process_tree(proc: subprocess.Popen) -> None:
    """Best-effort termination of a process and its children. Never raises."""
    try:
        pid = proc.pid
    except Exception:
        pid = None

    if os.name == "nt":
        if pid is not None:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True,
                    timeout=10,
                )
            except Exception:
                pass
        try:
            proc.kill()
        except Exception:
            pass
        return

    if pid is not None:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass
