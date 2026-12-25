"""Unit tests for cross-platform Antigravity -> DSH skill/MCP sync."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agy_dsh_bridge import sync


class SyncTests(unittest.TestCase):
    def _write_skill(self, path: Path, name: str, description: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\nBody.\n",
            encoding="utf-8",
        )

    def test_frontmatter_and_yaml_quote(self) -> None:
        fm = sync.parse_frontmatter("---\nname: demo-skill\ndescription: Does demo\n---\nHello")
        self.assertEqual(fm, {"name": "demo-skill", "description": "Does demo"})
        self.assertIsNone(sync.parse_frontmatter("no frontmatter here"))
        self.assertEqual(sync.yaml_quote("a'b\\c"), "'a''b\\c'")

    def test_scan_plugins_duplicates_depth0_and_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugins_dir = Path(tmp) / "plugins"
            self._write_skill(plugins_dir / "p1" / "skills" / "alpha" / "SKILL.md", "alpha", "A")
            self._write_skill(plugins_dir / "p1" / "skills" / "shared" / "SKILL.md", "shared", "S1")
            self._write_skill(plugins_dir / "p2" / "skills" / "shared" / "SKILL.md", "shared", "S2")
            # Depth-0 skill directly inside skills/
            self._write_skill(plugins_dir / "p3" / "skills" / "SKILL.md", "root-skill", "Root")
            # Invalid skill name
            self._write_skill(plugins_dir / "p4" / "skills" / "bad" / "SKILL.md", "BAD NAME!", "Bad")

            infos, depth0, dups = sync.scan_plugins(plugins_dir)
            self.assertEqual(len(infos), 2)
            self.assertEqual(dups, {"shared": ["p1", "p2"]})
            self.assertEqual(len(depth0), 1)
            self.assertEqual(depth0[0][2], "root-skill")

            # Copy depth-0 skill
            dsh_home = Path(tmp) / ".dsh"
            sync.copy_depth0_skills(depth0, dsh_home, dry_run=False)
            self.assertTrue((dsh_home / "skills" / "root-skill" / "SKILL.md").is_file())

    def test_scan_http_mcps_skips_oauth_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugins_dir = Path(tmp) / "plugins"
            (plugins_dir / "pub").mkdir(parents=True)
            (plugins_dir / "pub" / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"docs": {"serverUrl": "https://example.com/mcp"}}}),
                encoding="utf-8",
            )
            (plugins_dir / "oauthp").mkdir(parents=True)
            (plugins_dir / "oauthp" / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"auth": {"url": "https://example.com/oauth"}}}),
                encoding="utf-8",
            )
            public_only = sync.scan_http_mcps(plugins_dir, include_oauth=False)
            self.assertEqual(len(public_only), 1)
            self.assertEqual(public_only[0]["server_name"], "docs")
            all_mcps = sync.scan_http_mcps(plugins_dir, include_oauth=True)
            self.assertEqual(len(all_mcps), 2)

    def test_scan_http_mcps_applies_include_exclude_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugins_dir = Path(tmp) / "plugins"
            for plugin, server in (("keep", "docs"), ("drop", "other")):
                (plugins_dir / plugin).mkdir(parents=True)
                (plugins_dir / plugin / "mcp_config.json").write_text(
                    json.dumps(
                        {"mcpServers": {server: {"serverUrl": "https://example.com/mcp"}}}
                    ),
                    encoding="utf-8",
                )
            self.assertEqual(
                [m["plugin"] for m in sync.scan_http_mcps(plugins_dir, exclude={"drop"})],
                ["keep"],
            )
            self.assertEqual(
                [m["plugin"] for m in sync.scan_http_mcps(plugins_dir, include={"drop"})],
                ["drop"],
            )

    def test_update_idempotent_backup_and_remove(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            patch_path = Path(tmp) / "cordis.patch.yml"
            patch_path.write_text("- id: keep-me\n  config:\n    a: 1\n", encoding="utf-8")
            block1 = sync.build_patch_block(
                [{"plugin": "p1", "skills_dir": Path("/tmp/p1/skills")}]
            )
            sync.update_cordis_patch(patch_path, block1, dry_run=False)
            self.assertTrue(patch_path.with_suffix(".yml.bak").is_file())
            text1 = patch_path.read_text(encoding="utf-8")
            self.assertIn("keep-me", text1)
            self.assertEqual(text1.count(sync.START_MARKER), 1)

            # Replacing again stays idempotent
            p2_dir = Path("/tmp/p2/skills")
            block2 = sync.build_patch_block(
                [{"plugin": "p2", "skills_dir": p2_dir}]
            )
            sync.update_cordis_patch(patch_path, block2, dry_run=False)
            text2 = patch_path.read_text(encoding="utf-8")
            self.assertEqual(text2.count(sync.START_MARKER), 1)
            self.assertNotIn(str(Path("/tmp/p1/skills")), text2)
            self.assertIn(str(p2_dir), text2)

            # Dry run does not modify
            sync.remove_managed_block(patch_path, dry_run=True)
            self.assertIn(sync.START_MARKER, patch_path.read_text(encoding="utf-8"))

            # Real remove keeps original entry
            removed = sync.remove_managed_block(patch_path, dry_run=False)
            self.assertTrue(removed)
            final_text = patch_path.read_text(encoding="utf-8")
            self.assertIn("keep-me", final_text)
            self.assertNotIn(sync.START_MARKER, final_text)

    def test_bootstrap_headless_mirrors_without_duplicating(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dsh_home = Path(tmp) / ".dsh"
            desktop = dsh_home / "profiles" / "desktop" / "cordis.patch.yml"
            headless = dsh_home / "profiles" / "headless" / "cordis.patch.yml"
            desktop.parent.mkdir(parents=True)
            desktop.write_text(
                "- id: ui-chat\n  config:\n    a: 1\n"
                "- id: llm-pi-ai\n  name: '@deepseek-ai/dsh-llm-pi-ai'\n  config:\n    providers: {}\n"
                "- id: agent-default-model\n  name: '@deepseek-ai/dsh-agent-default-model'\n  config:\n    model: demo-model\n",
                encoding="utf-8",
            )
            headless.parent.mkdir(parents=True)
            headless.write_text("[]\n", encoding="utf-8")

            changed = sync.bootstrap_headless_patch(dsh_home, dry_run=False)
            self.assertTrue(changed)
            content = headless.read_text(encoding="utf-8")
            for key in ("credentials", "authorization", "deepseek-account", "llm-pi-ai", "agent-default-model"):
                self.assertIn(f"- id: {key}", content)
            self.assertNotIn("ui-chat", content)

            # Second run is a no-op
            changed_again = sync.bootstrap_headless_patch(dsh_home, dry_run=False)
            self.assertFalse(changed_again)


if __name__ == "__main__":
    unittest.main()
