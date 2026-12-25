#!/usr/bin/env python3
"""Cross-platform skill & public HTTP MCP sync from Antigravity to DeepSeek Harness.

Reads Antigravity plugin skill roots from ~/.gemini/config/plugins/*/skills,
validates dsh-skill-filesystem compatibility, and idempotently maintains a
managed block inside ~/.dsh/profiles/<profile>/cordis.patch.yml.

Standard library only (Python >= 3.10). Zero hardcoded user paths or private URLs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_dsh_bridge.discovery import resolve_dsh_home
from agy_dsh_bridge.presets import (
    PRESETS,
    format_presets_table,
    resolve_preset_filters,
)

START_MARKER = "# >>> ANTIGRAVITY SYNC START >>>"
END_MARKER = "# <<< ANTIGRAVITY SYNC END <<<"

DEFAULT_PLUGINS_DIR = Path.home() / ".gemini" / "config" / "plugins"
SKILL_NAME_RE = re.compile(r"^[a-z0-9-]+$")
FM_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL)

OAUTH_PLUGIN_HINTS = frozenset({"cloudflare", "linear", "notion", "mumo"})
CREDENTIAL_RESTORE_IDS = ("credentials", "authorization", "deepseek-account")
BOOTSTRAP_COPY_IDS = ("llm-pi-ai", "agent-default-model")


def parse_frontmatter(text: str) -> dict[str, str] | None:
    """Parse flat YAML frontmatter key/value pairs from Markdown text."""
    match = FM_RE.match(text)
    if not match:
        return None
    data: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" in line and not line.startswith((" ", "\t", "-")):
            key, val = line.split(":", 1)
            data[key.strip()] = val.strip().strip('"').strip("'")
    return data


def yaml_quote(value: str) -> str:
    """Single-quote a string safely for YAML (preserves Windows backslashes verbatim)."""
    return "'" + value.replace("'", "''") + "'"


def scan_plugins(
    plugins_dir: Path,
    include: set[str] | None = None,
    exclude: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[tuple[str, Path, str]], dict[str, list[str]]]:
    """Scan plugin skill roots and validate dsh-skill-filesystem compatibility."""
    plugin_infos: list[dict[str, Any]] = []
    depth0_skills: list[tuple[str, Path, str]] = []
    seen_names: dict[str, list[str]] = {}

    if not plugins_dir.is_dir():
        raise FileNotFoundError(f"Plugins directory not found: {plugins_dir}")

    for plugin_path in sorted(plugins_dir.iterdir()):
        if not plugin_path.is_dir():
            continue
        name = plugin_path.name
        if include and name not in include:
            continue
        if exclude and name in exclude:
            continue
        skills_dir = plugin_path / "skills"
        if not skills_dir.is_dir():
            continue

        valid_count = 0
        fm_chars = 0
        invalid: list[str] = []

        for skill_md in sorted(skills_dir.rglob("SKILL.md")):
            rel = skill_md.relative_to(skills_dir)
            depth = len(rel.parts) - 1
            raw = skill_md.read_text(encoding="utf-8", errors="replace")
            fm = parse_frontmatter(raw)
            if not fm or not fm.get("name") or not fm.get("description"):
                invalid.append(str(rel))
                continue
            skill_name = fm["name"]
            if not SKILL_NAME_RE.match(skill_name):
                invalid.append(f"{rel} (bad name: {skill_name})")
                continue

            if depth == 0:
                depth0_skills.append((name, skill_md.parent, skill_name))
                continue
            if depth != 1:
                invalid.append(f"{rel} (depth {depth} > 1)")
                continue

            valid_count += 1
            fm_match = FM_RE.match(raw)
            if fm_match:
                fm_chars += len(fm_match.group(1))
            seen_names.setdefault(skill_name, []).append(name)

        if valid_count > 0:
            plugin_infos.append(
                {
                    "plugin": name,
                    "skills_dir": skills_dir,
                    "count": valid_count,
                    "fm_chars": fm_chars,
                    "invalid": invalid,
                }
            )

    duplicates = {k: v for k, v in seen_names.items() if len(v) > 1}
    return plugin_infos, depth0_skills, duplicates


def scan_http_mcps(
    plugins_dir: Path,
    include_oauth: bool = False,
    include: set[str] | None = None,
    exclude: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Discover remote HTTP MCP server declarations from plugin mcp_config.json files."""
    found: list[dict[str, Any]] = []
    if not plugins_dir.is_dir():
        return found
    for mcp_file in sorted(plugins_dir.glob("*/mcp_config.json")):
        plugin = mcp_file.parent.name
        if include and plugin not in include:
            continue
        if exclude and plugin in exclude:
            continue
        try:
            cfg = json.loads(mcp_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        for srv_name, srv_cfg in (cfg.get("mcpServers") or {}).items():
            if not isinstance(srv_cfg, dict):
                continue
            url = srv_cfg.get("serverUrl") or srv_cfg.get("url")
            if not url:
                continue
            is_oauth = "oauth" in str(url).lower() or plugin in OAUTH_PLUGIN_HINTS
            if is_oauth and not include_oauth:
                continue
            found.append(
                {
                    "plugin": plugin,
                    "server_name": str(srv_name),
                    "url": str(url),
                    "oauth": is_oauth,
                }
            )
    return found


def build_patch_block(
    plugin_infos: list[dict[str, Any]],
    mcps: list[dict[str, Any]] | None = None,
    with_public_mcp: bool = False,
) -> str:
    """Build the managed Cordis patch YAML array fragment."""
    lines = [
        START_MARKER,
        "# Managed by agy-dsh-sync — re-run after installing/removing Antigravity plugins.",
        "- insert:",
        "    - id: antigravity-skills",
        "      name: '@deepseek-ai/dsh-skill-filesystem'",
        "      config:",
        "        providerName: antigravity-plugins",
        "        includeDefaultRoots: false",
        "        watch: true",
        "        customSkillDirs:",
    ]
    for info in plugin_infos:
        lines.append(f"          - {yaml_quote(str(info['skills_dir']))}")

    if with_public_mcp and mcps:
        for mcp in mcps:
            if mcp.get("oauth"):
                continue
            raw_name = str(mcp["server_name"])
            safe_id = re.sub(r"[^a-zA-Z0-9_-]", "-", f"antigravity-mcp-{raw_name}")
            safe_name = re.sub(r"[^a-zA-Z0-9_-]", "-", raw_name)[:32]
            lines.extend(
                [
                    f"    - id: {safe_id}",
                    "      name: '@deepseek-ai/dsh-mcp-client'",
                    "      config:",
                    f"        serverName: {safe_name}",
                    "        transport: streamable-http",
                    f"        url: {yaml_quote(str(mcp['url']))}",
                    "        toolLoading: on-demand",
                    "        failOnStartupError: false",
                ]
            )

    lines.append(END_MARKER)
    return "\n".join(lines) + "\n"


def _backup_file(path: Path) -> Path | None:
    if not path.is_file():
        return None
    backup = path.with_suffix(path.suffix + ".bak")
    shutil.copy2(path, backup)
    return backup


def update_cordis_patch(patch_path: Path, block: str, dry_run: bool = False) -> str:
    """Insert or replace the managed sync block inside cordis.patch.yml."""
    if dry_run:
        return block

    existing = patch_path.read_text(encoding="utf-8") if patch_path.is_file() else ""
    if existing.strip() == "[]":
        existing = ""

    if START_MARKER in existing and END_MARKER in existing:
        pattern = re.compile(
            re.escape(START_MARKER) + r".*?" + re.escape(END_MARKER) + r"\r?\n?",
            re.DOTALL,
        )
        updated = pattern.sub(lambda _: block, existing, count=1)
    else:
        if not existing:
            sep = ""
        elif existing.endswith("\n\n"):
            sep = ""
        elif existing.endswith("\n"):
            sep = "\n"
        else:
            sep = "\n\n"
        updated = existing + sep + block

    backup = _backup_file(patch_path)
    if backup:
        print(f"Backed up existing patch to: {backup}")
    patch_path.parent.mkdir(parents=True, exist_ok=True)
    patch_path.write_text(updated, encoding="utf-8")
    print(f"Updated: {patch_path}")
    return updated


def remove_managed_block(patch_path: Path, dry_run: bool = False) -> bool:
    """Remove the managed ANTIGRAVITY SYNC block from cordis.patch.yml if present."""
    if not patch_path.is_file():
        print(f"No patch file found at: {patch_path}")
        return False
    existing = patch_path.read_text(encoding="utf-8")
    if START_MARKER not in existing or END_MARKER not in existing:
        print(f"No managed sync block found in: {patch_path}")
        return False

    pattern = re.compile(
        r"\r?\n?" + re.escape(START_MARKER) + r".*?" + re.escape(END_MARKER) + r"\r?\n?",
        re.DOTALL,
    )
    updated = pattern.sub("\n", existing, count=1).strip()
    updated_text = (updated + "\n") if updated else "[]\n"

    if dry_run:
        print(f"[dry-run] Would remove managed sync block from: {patch_path}")
        return True

    backup = _backup_file(patch_path)
    if backup:
        print(f"Backed up existing patch to: {backup}")
    patch_path.write_text(updated_text, encoding="utf-8")
    print(f"Removed managed sync block from: {patch_path}")
    return True


def _extract_top_level_yaml_blocks(text: str) -> list[tuple[str | None, str]]:
    """Split a top-level YAML array of `- id: ...` entries into (id, block_text) tuples."""
    blocks: list[tuple[str | None, str]] = []
    lines = text.splitlines()
    current: list[str] = []
    in_entry = False

    def flush() -> None:
        if not current:
            return
        block = "\n".join(current).rstrip() + "\n"
        match = re.match(r"^- id:\s*['\"]?([^'\"\s]+)['\"]?", current[0])
        blocks.append((match.group(1) if match else None, block))

    for line in lines:
        if line.startswith(START_MARKER):
            if in_entry:
                flush()
                current = []
                in_entry = False
            break
        if re.match(r"^- ", line):
            if in_entry:
                flush()
                current = []
            in_entry = True
            current.append(line)
        elif in_entry:
            if line.startswith("#") and not current:
                continue
            current.append(line)

    if in_entry:
        flush()
    return blocks


def bootstrap_headless_patch(dsh_home: Path, dry_run: bool = False) -> bool:
    """Ensure headless/cordis.patch.yml restores saved credentials and mirrors desktop model config."""
    desktop_patch = dsh_home / "profiles" / "desktop" / "cordis.patch.yml"
    headless_patch = dsh_home / "profiles" / "headless" / "cordis.patch.yml"

    existing_headless = headless_patch.read_text(encoding="utf-8") if headless_patch.is_file() else ""
    if existing_headless.strip() == "[]":
        existing_headless = ""

    existing_ids = {
        m.group(1)
        for m in re.finditer(r"(?m)^- id:\s*['\"]?([^'\"\s]+)['\"]?", existing_headless)
    }

    additions: list[str] = []
    for cred_id in CREDENTIAL_RESTORE_IDS:
        if cred_id not in existing_ids:
            additions.append(f"- id: {cred_id}\n  disabled: false\n")

    if desktop_patch.is_file():
        desktop_text = desktop_patch.read_text(encoding="utf-8")
        for block_id, block_text in _extract_top_level_yaml_blocks(desktop_text):
            if block_id in BOOTSTRAP_COPY_IDS and block_id not in existing_ids:
                additions.append(block_text)

    if not additions:
        print(f"Headless profile already bootstrapped: {headless_patch}")
        return False

    addition_text = "\n".join(part.rstrip() for part in additions) + "\n"
    if START_MARKER in existing_headless and END_MARKER in existing_headless:
        idx = existing_headless.index(START_MARKER)
        prefix = existing_headless[:idx].rstrip()
        suffix = existing_headless[idx:]
        updated = (prefix + "\n\n" if prefix else "") + addition_text + "\n" + suffix
    else:
        prefix = existing_headless.rstrip()
        updated = (prefix + "\n\n" if prefix else "") + addition_text

    if dry_run:
        print(f"[dry-run] Would bootstrap headless profile at: {headless_patch}")
        print(addition_text)
        return True

    backup = _backup_file(headless_patch)
    if backup:
        print(f"Backed up existing headless patch to: {backup}")
    headless_patch.parent.mkdir(parents=True, exist_ok=True)
    headless_patch.write_text(updated, encoding="utf-8")
    print(f"Bootstrapped headless profile: {headless_patch}")
    return True


def copy_depth0_skills(
    depth0_skills: list[tuple[str, Path, str]],
    dsh_home: Path,
    dry_run: bool = False,
) -> None:
    """Mirror depth-0 skills (<plugin>/skills/SKILL.md) into <dsh_home>/skills/<name>/."""
    for plugin, src_dir, skill_name in depth0_skills:
        dest = dsh_home / "skills" / skill_name
        print(f"Depth-0 skill '{skill_name}' ({plugin}): {src_dir / 'SKILL.md'} -> {dest / 'SKILL.md'}")
        if dry_run:
            continue
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_dir / "SKILL.md", dest / "SKILL.md")
        refs = src_dir / "references"
        if refs.is_dir():
            dest_refs = dest / "references"
            if dest_refs.exists():
                shutil.rmtree(dest_refs)
            shutil.copytree(refs, dest_refs)


def _target_profiles(profile_arg: str) -> list[str]:
    if profile_arg == "all":
        return ["desktop", "headless"]
    return [profile_arg]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agy-dsh-sync",
        description="Sync Google Antigravity skills & public MCP servers into DeepSeek Harness.",
    )
    parser.add_argument(
        "--profile",
        choices=["desktop", "headless", "all"],
        default="desktop",
        help="Target DSH profile(s) (default: desktop).",
    )
    parser.add_argument("--plugins-dir", type=Path, default=DEFAULT_PLUGINS_DIR)
    parser.add_argument("--dsh-home", type=Path, default=resolve_dsh_home())
    parser.add_argument("--include", help="Comma-separated plugin folder names to include.")
    parser.add_argument("--exclude", help="Comma-separated plugin folder names to exclude.")
    parser.add_argument(
        "--preset",
        choices=sorted(PRESETS.keys()),
        default="full",
        help="Plugin preset to apply (default: full).",
    )
    parser.add_argument(
        "--list-presets",
        action="store_true",
        help="List available presets and exit.",
    )
    parser.add_argument(
        "--with-public-mcp",
        action="store_true",
        help="Also mount public OAuth-free HTTP MCP servers with toolLoading: on-demand.",
    )
    parser.add_argument(
        "--copy-depth0",
        action="store_true",
        help="Copy depth-0 skills (<plugin>/skills/SKILL.md) into <dsh-home>/skills/<name>/.",
    )
    parser.add_argument(
        "--bootstrap-headless",
        action="store_true",
        help="Restore saved credentials and mirror desktop LLM config into headless profile.",
    )
    parser.add_argument(
        "--remove",
        action="store_true",
        help="Remove the managed ANTIGRAVITY SYNC block from the target profile(s).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying any files.",
    )
    args = parser.parse_args(argv)

    if args.list_presets:
        print(format_presets_table())
        return 0

    profiles = _target_profiles(args.profile)

    if args.remove:
        for prof in profiles:
            patch_path = args.dsh_home / "profiles" / prof / "cordis.patch.yml"
            remove_managed_block(patch_path, dry_run=args.dry_run)
        return 0

    if args.bootstrap_headless:
        bootstrap_headless_patch(args.dsh_home, dry_run=args.dry_run)

    include = {x.strip() for x in args.include.split(",") if x.strip()} if args.include else None
    exclude = {x.strip() for x in args.exclude.split(",") if x.strip()} if args.exclude else None
    include, exclude = resolve_preset_filters(args.preset, include, exclude)

    plugin_infos, depth0_skills, duplicates = scan_plugins(args.plugins_dir, include, exclude)
    mcps = (
        scan_http_mcps(
            args.plugins_dir,
            include_oauth=False,
            include=include,
            exclude=exclude,
        )
        if args.with_public_mcp
        else []
    )
    total_skills = sum(i["count"] for i in plugin_infos)
    total_chars = sum(i["fm_chars"] for i in plugin_infos)

    print(
        f"Found {len(plugin_infos)} Antigravity plugin skill root(s) "
        f"({total_skills} skills, ~{total_chars // 4:,} est. catalog tokens)"
    )
    for info in plugin_infos:
        print(f"  - {info['plugin']:24s} {info['count']:2d} skills (~{info['fm_chars'] // 4:,} tok)")
    if duplicates:
        print(f"\nNote: {len(duplicates)} duplicate skill name(s) (DSH keeps first-seen):")
        for k, v in sorted(duplicates.items()):
            print(f"  - {k}: {', '.join(v)}")
    if depth0_skills:
        print(f"\nNote: {len(depth0_skills)} depth-0 skill(s) (use --copy-depth0 to mirror):")
        for plugin, src_dir, skill_name in depth0_skills:
            print(f"  - {skill_name} ({plugin}: {src_dir / 'SKILL.md'})")

    if args.copy_depth0 and depth0_skills:
        print()
        copy_depth0_skills(depth0_skills, args.dsh_home, dry_run=args.dry_run)

    block = build_patch_block(plugin_infos, mcps, with_public_mcp=args.with_public_mcp)
    if args.dry_run:
        print("\n--- GENERATED BLOCK (dry run, no files modified) ---")
        print(block)
        return 0

    for prof in profiles:
        patch_path = args.dsh_home / "profiles" / prof / "cordis.patch.yml"
        update_cordis_patch(patch_path, block, dry_run=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
