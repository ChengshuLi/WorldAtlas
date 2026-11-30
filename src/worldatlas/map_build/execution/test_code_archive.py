"""Source capture preserves bytes and can restore an installable project without Git."""

import base64
from pathlib import Path, PurePosixPath
import tempfile
import unittest
from unittest.mock import Mock, patch

from worldatlas.map_build.execution.code_archive import (
    capture_source,
    read_source,
    restore_source,
    source_files,
    write_source,
)


class SourceArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / "project"
        self.package = self.project / "src/worldatlas"
        self.package.mkdir(parents=True)
        (self.package / "__init__.py").write_bytes(b"# source\r\n")
        (self.package / "module.py").write_bytes(b"value = 42\r\n")
        for name in ("environment.yml", "pyproject.toml", "README.md"):
            (self.project / name).write_text("setup: " + name)
        (self.project / "database").mkdir()
        (self.project / "database/schema.sql").write_text("CREATE SCHEMA atlas;\n")
        (self.project / "database/schema").mkdir()
        (self.project / "database/schema/tables.sql").write_text("SELECT 1;\n")
        (self.project / "database/tests").mkdir()
        (self.project / "database/tests/tables.sql").write_text("SELECT 2;\n")

    def test_capture_and_restore_preserve_bytes_without_git(self):
        template = self.package / "templates" / "map.jinja"
        template.parent.mkdir()
        template.write_bytes(b"{{ map_name }}\r\n")
        captured = capture_source(self.package)
        self.assertIn("database/schema/tables.sql", captured["files"])
        self.assertNotIn("database/tests/tables.sql", captured["files"])
        (self.package / "module.py").write_text("changed after capture")
        archived = self.root / "source.json.gz"
        write_source(archived, captured)
        restore_source(source_files(read_source(archived)), self.root / "restored")
        self.assertEqual(
            (self.root / "restored/src/worldatlas/module.py").read_bytes(),
            b"value = 42\r\n",
        )
        self.assertEqual(
            (self.root / "restored/environment.yml").read_bytes(),
            (self.project / "environment.yml").read_bytes(),
        )
        self.assertEqual(
            (self.root / "restored/src/worldatlas/templates/map.jinja").read_bytes(),
            b"{{ map_name }}\r\n",
        )
        with self.assertRaises(FileExistsError):
            restore_source(source_files(captured), self.root / "restored")

    def test_installed_distribution_supplies_setup_files(self):
        package = self.root / "site-packages/worldatlas"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        files = [
            PurePosixPath("../../../share/worldatlas/" + name)
            for name in (
                "environment.yml",
                "pyproject.toml",
                "README.md",
                "database/schema.sql",
                "database/schema/tables.sql",
            )
        ]
        files += [
            PurePosixPath("../../../share/worldatlas/notes.txt"),
            PurePosixPath("../../../share/worldatlas/database/tests/tables.sql"),
            PurePosixPath("worldatlas.dist-info/METADATA"),
        ]
        installed = Mock(files=files)
        installed.locate_file.side_effect = lambda item: (
            self.project / item.as_posix().split("share/worldatlas/")[1]
        )
        with patch(
            "worldatlas.map_build.execution.code_archive.distribution",
            return_value=installed,
        ):
            result = capture_source(package)
            for name in ("database/schema.sql", "README.md"):
                with self.subTest(name=name):
                    item = PurePosixPath("../../../share/worldatlas/" + name)
                    files.remove(item)
                    with self.assertRaisesRegex(ValueError, f"missing required files: {name}"):
                        capture_source(package)
                    files.append(item)
        self.assertIn("environment.yml", result["files"])
        self.assertIn("src/worldatlas/__init__.py", result["files"])
        self.assertNotIn("notes.txt", result["files"])
        self.assertNotIn("worldatlas.dist-info/METADATA", result["files"])
        self.assertEqual(
            {name for name in result["files"] if name.startswith("database/")},
            {name for name in capture_source(self.package)["files"] if name.startswith("database/")},
        )

    def test_archive_format_requires_complete_current_setup(self):
        content = capture_source(self.package)
        with self.assertRaisesRegex(ValueError, "unsupported source archive"):
            source_files(dict(content, schema="old"))
        for name in ("pyproject.toml", "database/schema.sql", "src/worldatlas/__init__.py"):
            with self.subTest(name=name):
                files = content["files"].copy()
                del files[name]
                with self.assertRaisesRegex(ValueError, f"missing required files: {name}"):
                    source_files(dict(content, files=files))
        for name in ("README.md", "database/schema.sql"):
            with self.subTest(name=name):
                path = self.project / name
                data = path.read_bytes()
                path.unlink()
                with self.assertRaisesRegex(ValueError, f"missing required files: {name}"):
                    capture_source(self.package)
                path.write_bytes(data)

    def test_capture_skips_generated_and_hidden_entries_and_rejects_symlinks(self):
        cache = self.package / "__pycache__"
        cache.mkdir()
        (cache / "module.py").write_text("cached")
        (self.package / "module.pyc").write_bytes(b"bytecode")
        (self.package / ".env").write_text("local settings")
        hidden = self.package / ".cache"
        hidden.mkdir()
        (hidden / "module.py").write_text("cached")
        (self.package / "linked_directory").symlink_to(cache, target_is_directory=True)
        names = capture_source(self.package)["files"]
        for name in ("__pycache__", "module.pyc", ".env", ".cache", "linked_directory"):
            self.assertFalse(any(name in path for path in names))
        (self.package / "linked.py").symlink_to(self.package / "module.py")
        with self.assertRaisesRegex(ValueError, "symlink"):
            capture_source(self.package)

    def test_invalid_paths_and_bytes_fail_before_creating_output(self):
        for name, raw in [
            ("", "YQ=="),
            ("../escape.py", "YQ=="),
            ("/absolute.py", "YQ=="),
            ("a/../escape.py", "YQ=="),
            ("a//escape.py", "YQ=="),
            ("a\\escape.py", "YQ=="),
            ("bad.py", "not base64!"),
            (".", "YQ=="),
        ]:
            with self.subTest(name=name):
                content = capture_source(self.package)
                content["files"][name] = raw
                target = self.root / "invalid"
                with self.assertRaises(ValueError):
                    restore_source(source_files(content), target)
                self.assertFalse(target.exists())

    def test_file_directory_collisions_are_rejected(self):
        content = capture_source(self.package)
        content["files"]["src/worldatlas"] = base64.b64encode(b"file").decode()
        with self.assertRaisesRegex(ValueError, "file and a directory"):
            source_files(content)

    def test_archive_bytes_are_deterministic(self):
        content = capture_source(self.package)
        a, b = self.root / "a.gz", self.root / "b.gz"
        write_source(a, content)
        write_source(b, content)
        self.assertEqual(a.read_bytes(), b.read_bytes())
