from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from scripts.package_qgis_plugin import BASE_FILES, PLUGIN_ID, package_plugin


class PluginPackageTests(unittest.TestCase):
    def test_repeatable_archive_excludes_artifacts_and_does_not_overwrite(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "src"
            source.mkdir()
            for name in BASE_FILES - {"metadata.txt"} | {"run_bridge.py"}:
                (source / name).write_bytes(b"pass\n")
            (source / "metadata.txt").write_bytes(
                b"[general]\nname=GeoPilot\nversion=0.1\nqgisMinimumVersion=3.44\n"
            )
            (source / "sample.gpkg").write_bytes(b"not to package")
            (source / "__pycache__").mkdir()
            (source / ".secret.py").write_bytes(b"not to package")
            a = package_plugin(source, root / "a.zip")
            b = package_plugin(source, root / "b.zip")
            self.assertEqual(a.read_bytes(), b.read_bytes())
            with ZipFile(a) as archive:
                self.assertEqual(set(archive.namelist()), {
                    f"{PLUGIN_ID}/{name}" for name in BASE_FILES | {"run_bridge.py"}
                })
            original = a.read_bytes()
            with self.assertRaises(FileExistsError):
                package_plugin(source, a)
            self.assertEqual(a.read_bytes(), original)

    def test_invalid_source_rejected_before_creating_archive(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "missing.zip"
            with self.assertRaisesRegex(ValueError, "Missing plugin files"):
                package_plugin(root, output)
            self.assertFalse(output.exists())