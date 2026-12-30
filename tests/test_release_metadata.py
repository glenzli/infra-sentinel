from __future__ import annotations

import json
from pathlib import Path
import tomllib
import unittest


PROJECT_ROOT = Path(__file__).resolve().parent.parent
PUBLISHED_VERSION = "2.5.0"
PUBLISHED_DATE = "2026-12-19"


class ReleaseMetadataTests(unittest.TestCase):
    def test_product_versions_are_aligned(self) -> None:
        pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        source_version = pyproject["project"]["version"]
        package = json.loads((PROJECT_ROOT / "ui/package.json").read_text(encoding="utf-8"))
        package_lock = json.loads((PROJECT_ROOT / "ui/package-lock.json").read_text(encoding="utf-8"))
        tauri = json.loads((PROJECT_ROOT / "ui/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
        cargo = tomllib.loads((PROJECT_ROOT / "ui/src-tauri/Cargo.toml").read_text(encoding="utf-8"))
        cargo_lock = tomllib.loads((PROJECT_ROOT / "ui/src-tauri/Cargo.lock").read_text(encoding="utf-8"))
        desktop_lock = next(
            item for item in cargo_lock["package"]
            if item["name"] == "infra-sentinel-desktop"
        )

        self.assertEqual(package["version"], source_version)
        self.assertEqual(package_lock["version"], source_version)
        self.assertEqual(package_lock["packages"][""]["version"], source_version)
        self.assertEqual(tauri["version"], source_version)
        self.assertEqual(cargo["package"]["version"], source_version)
        self.assertEqual(desktop_lock["version"], source_version)

        readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"当前源码版本为 **{source_version}**", readme)
        self.assertIn(f"The current source version is **{source_version}**", readme)

    def test_release_notes_and_changelog_name_the_release(self) -> None:
        changelog = (PROJECT_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        release_notes = PROJECT_ROOT / f"docs/releases/v{PUBLISHED_VERSION}.md"

        self.assertIn(f"## {PUBLISHED_VERSION} — {PUBLISHED_DATE}", changelog)
        self.assertTrue(release_notes.is_file())
        self.assertIn(
            f"# Infra Sentinel {PUBLISHED_VERSION}",
            release_notes.read_text(encoding="utf-8"),
        )


if __name__ == "__main__":
    unittest.main()
