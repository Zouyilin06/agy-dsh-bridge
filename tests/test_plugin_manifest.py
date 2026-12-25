"""Manifest validation and privacy hygiene tests for the public repository."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agy_dsh_bridge.sync import parse_frontmatter

ALLOWED_PLUGIN_KEYS = {
    "name",
    "displayName",
    "version",
    "description",
    "logo",
    "author",
    "homepage",
    "repository",
    "suggestedPrompts",
    "disabled",
}
ALLOWED_LOGO_EXTS = {".png", ".svg", ".jpg", ".jpeg", ".webp"}


class PluginManifestTests(unittest.TestCase):
    def test_plugin_json_schema(self) -> None:
        manifest_path = REPO_ROOT / "plugin.json"
        self.assertTrue(manifest_path.is_file())
        data = json.loads(manifest_path.read_text(encoding="utf-8"))

        extra_keys = set(data.keys()) - ALLOWED_PLUGIN_KEYS
        self.assertEqual(extra_keys, set(), f"Unsupported plugin.json keys: {extra_keys}")
        self.assertEqual(data.get("name"), "agy-dsh-bridge")
        self.assertTrue(data.get("description"))

        logo_rel = data.get("logo")
        if logo_rel:
            logo_path = REPO_ROOT / logo_rel
            self.assertTrue(logo_path.is_file(), f"Missing logo: {logo_path}")
            self.assertIn(logo_path.suffix.lower(), ALLOWED_LOGO_EXTS)

        prompts = data.get("suggestedPrompts", [])
        self.assertLessEqual(len(prompts), 3)
        for p in prompts:
            self.assertIsInstance(p, str)
            self.assertTrue(p.strip())

    def test_mcp_config_script_exists(self) -> None:
        mcp_path = REPO_ROOT / "mcp_config.json"
        self.assertTrue(mcp_path.is_file())
        cfg = json.loads(mcp_path.read_text(encoding="utf-8"))
        servers = cfg.get("mcpServers") or {}
        self.assertIn("agy-dsh-bridge", servers)
        args = servers["agy-dsh-bridge"]["args"]
        self.assertTrue(args)
        self.assertTrue((REPO_ROOT / args[0]).is_file(), f"Missing MCP script: {args[0]}")

    def test_skill_frontmatter(self) -> None:
        skill_path = REPO_ROOT / "skills" / "dsh" / "SKILL.md"
        self.assertTrue(skill_path.is_file())
        fm = parse_frontmatter(skill_path.read_text(encoding="utf-8"))
        self.assertIsNotNone(fm)
        self.assertEqual(fm.get("name"), "dsh")
        self.assertTrue(fm.get("description"))

    def test_no_personal_data_leaked(self) -> None:
        # Constructed dynamically so this test file itself never contains literals.
        forbidden = [
            "Users" + chr(92) + "User",
            "Users" + "/" + "User",
            "tju" + "sai",
            "kurs." + "api.id",
            "wilsondharma" + "zou",
        ]
        scan_targets: list[Path] = []
        for rel in (
            "plugin.json",
            "mcp_config.json",
            "pyproject.toml",
            "README.md",
            "CONTRIBUTING.md",
            "CHANGELOG.md",
        ):
            p = REPO_ROOT / rel
            if p.is_file():
                scan_targets.append(p)
        for subdir in ("src", "bin", "assets", "skills", "rules", ".github"):
            d = REPO_ROOT / subdir
            if d.is_dir():
                for p in d.rglob("*"):
                    if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc":
                        scan_targets.append(p)

        leaks: list[str] = []
        for path in scan_targets:
            text = path.read_text(encoding="utf-8", errors="replace")
            for pattern in forbidden:
                if pattern.lower() in text.lower():
                    leaks.append(f"{path.relative_to(REPO_ROOT)}: matched forbidden pattern")
        self.assertEqual(leaks, [], "\n".join(leaks))


if __name__ == "__main__":
    unittest.main()
