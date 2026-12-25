#!/usr/bin/env python3
"""Cross-platform installer for the agy-dsh-bridge Antigravity plugin.

Supports installing as a native Antigravity plugin bundle (--target plugin) or
registering the MCP server globally (--target global-mcp), with optional skill
sync and headless profile bootstrapping.

Standard library only (Python >= 3.10). Zero hardcoded user paths.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_dsh_bridge.discovery import (
    resolve_bundled_python,
    resolve_dsh_home,
    resolve_dsh_invocation,
    resolve_headless_patch_path,
)
from agy_dsh_bridge.presets import PRESETS
from agy_dsh_bridge.sync import main as sync_main

BUNDLE_ITEMS = (
    "plugin.json",
    "mcp_config.json",
    "assets",
    "skills",
    "rules",
    "src",
    "bin",
    "LICENSE",
    "README.md",
)

IGNORE_PATTERNS = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "logs", "*.tmp", "*.bak")


def resolve_python_command(explicit: str | None = None) -> str:
    """Resolve the best Python executable path for mcp_config.json."""
    if explicit:
        return explicit
    bundled = resolve_bundled_python()
    if bundled:
        try:
            if Path(sys.executable).resolve() == Path(bundled).resolve():
                return bundled
        except Exception:
            pass
    if sys.executable and Path(sys.executable).is_file():
        return sys.executable
    for name in ("python3", "python"):
        found = shutil.which(name)
        if found:
            return found
    return "python"


def _copy_item(src: Path, dst: Path) -> None:
    if src.is_dir():
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst, ignore=IGNORE_PATTERNS)
    elif src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def install_plugin(
    repo_root: Path,
    plugins_dir: Path,
    python_cmd: str,
    explicit_python: bool = False,
    dry_run: bool = False,
) -> Path:
    """Copy the agy-dsh-bridge plugin bundle into <plugins_dir>/agy-dsh-bridge."""
    dest_root = plugins_dir / "agy-dsh-bridge"
    print(f"Plugin target directory: {dest_root}")

    if dry_run:
        for item in BUNDLE_ITEMS:
            src = repo_root / item
            if src.exists():
                print(f"[dry-run] Would copy {src} -> {dest_root / item}")
        return dest_root

    dest_root.mkdir(parents=True, exist_ok=True)
    for item in BUNDLE_ITEMS:
        src = repo_root / item
        if src.exists():
            _copy_item(src, dest_root / item)

    mcp_path = dest_root / "mcp_config.json"
    needs_python_rewrite = explicit_python or shutil.which("python") is None
    if mcp_path.is_file() and needs_python_rewrite:
        cfg = json.loads(mcp_path.read_text(encoding="utf-8"))
        servers = cfg.setdefault("mcpServers", {})
        entry = servers.setdefault("agy-dsh-bridge", {})
        entry["command"] = python_cmd
        entry.setdefault("args", ["src/agy_dsh_bridge/mcp_server.py"])
        mcp_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        print(f"Updated plugin mcp_config.json command -> {python_cmd}")

    print(f"Installed plugin bundle to: {dest_root}")
    return dest_root


def install_global_mcp(
    repo_root: Path,
    config_dir: Path,
    python_cmd: str,
    dry_run: bool = False,
) -> Path:
    """Merge agy-dsh-bridge into <config_dir>/mcp_config.json safely."""
    mcp_path = config_dir / "mcp_config.json"
    server_script = str((repo_root / "src" / "agy_dsh_bridge" / "mcp_server.py").resolve())

    existing: dict[str, Any] = {}
    raw = ""
    if mcp_path.is_file():
        raw = mcp_path.read_text(encoding="utf-8").strip()
        if raw:
            existing = json.loads(raw)

    servers = existing.setdefault("mcpServers", {})
    servers["agy-dsh-bridge"] = {
        "command": python_cmd,
        "args": [server_script],
    }

    if dry_run:
        print(f"[dry-run] Would update {mcp_path}:")
        print(json.dumps(existing, indent=2))
        return mcp_path

    if mcp_path.is_file() and raw:
        backup = mcp_path.with_suffix(".json.bak")
        shutil.copy2(mcp_path, backup)
        print(f"Backed up existing mcp_config.json to: {backup}")

    mcp_path.parent.mkdir(parents=True, exist_ok=True)
    mcp_path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    print(f"Registered global MCP server 'agy-dsh-bridge' in: {mcp_path}")
    return mcp_path


def print_readiness_summary(dsh_home: Path) -> None:
    _, _, target = resolve_dsh_invocation()
    patch_path = dsh_home / "profiles" / "headless" / "cordis.patch.yml"
    print("\n--- Readiness Check ---")
    print(f"DeepSeek Harness target : {target} (exists={Path(target).is_file()})")
    print(f"DSH home                : {dsh_home}")
    print(f"Headless profile patch  : {patch_path} (exists={patch_path.is_file()})")
    if not Path(target).is_file():
        print("Note: Install DeepSeek Harness or set DSH_CMD before calling /dsh.")
    if not patch_path.is_file():
        print("Note: Run with --bootstrap-headless (or `dsh --profile headless --help`) to initialize headless.")


def main(argv: list[str] | None = None) -> int:
    default_repo_root = Path(__file__).resolve().parents[2]
    default_config_dir = Path.home() / ".gemini" / "config"

    parser = argparse.ArgumentParser(
        prog="agy-dsh-install",
        description="Install agy-dsh-bridge into Google Antigravity.",
    )
    parser.add_argument(
        "--target",
        choices=["plugin", "global-mcp"],
        default="plugin",
        help="Install as a native plugin bundle or register in global mcp_config.json.",
    )
    parser.add_argument("--repo-root", type=Path, default=default_repo_root)
    parser.add_argument("--config-dir", type=Path, default=default_config_dir)
    parser.add_argument("--plugins-dir", type=Path, default=None)
    parser.add_argument("--dsh-home", type=Path, default=resolve_dsh_home())
    parser.add_argument("--python", default=None, help="Explicit Python executable path.")
    parser.add_argument(
        "--sync-skills",
        action="store_true",
        help="Sync Antigravity skills into DSH desktop and headless profiles.",
    )
    parser.add_argument(
        "--bootstrap-headless",
        action="store_true",
        help="Restore saved credentials and mirror desktop LLM config into headless profile.",
    )
    parser.add_argument(
        "--preset",
        choices=sorted(PRESETS.keys()),
        default="full",
        help="Plugin preset to pass through to agy-dsh-sync (default: full).",
    )
    parser.add_argument(
        "--with-public-mcp",
        action="store_true",
        help="Pass --with-public-mcp through to agy-dsh-sync.",
    )
    parser.add_argument(
        "--copy-depth0",
        action="store_true",
        help="Pass --copy-depth0 through to agy-dsh-sync.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying any files.",
    )
    args = parser.parse_args(argv)

    plugins_dir = args.plugins_dir or (args.config_dir / "plugins")
    python_cmd = resolve_python_command(args.python)

    if args.target == "plugin":
        install_plugin(
            repo_root=args.repo_root,
            plugins_dir=plugins_dir,
            python_cmd=python_cmd,
            explicit_python=bool(args.python),
            dry_run=args.dry_run,
        )
    else:
        install_global_mcp(
            repo_root=args.repo_root,
            config_dir=args.config_dir,
            python_cmd=python_cmd,
            dry_run=args.dry_run,
        )

    if args.sync_skills or args.bootstrap_headless:
        sync_argv: list[str] = [
            "--profile",
            "all" if args.sync_skills else "headless",
            "--plugins-dir",
            str(plugins_dir),
            "--dsh-home",
            str(args.dsh_home),
        ]
        if args.bootstrap_headless:
            sync_argv.append("--bootstrap-headless")
        if args.with_public_mcp:
            sync_argv.append("--with-public-mcp")
        if args.copy_depth0:
            sync_argv.append("--copy-depth0")
        if args.sync_skills:
            sync_argv += ["--preset", args.preset]
        if args.dry_run:
            sync_argv.append("--dry-run")
        print()
        sync_main(sync_argv)

    print_readiness_summary(args.dsh_home)
    return 0


if __name__ == "__main__":
    sys.exit(main())
