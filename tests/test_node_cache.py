from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from geopilot.execution.cache import NodeCache, fingerprint_files, node_cache_key, sha256_file


class NodeCacheTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "input.gpkg"
        self.source.write_bytes(b"complete GeoPackage bytes")
        self.destination = self.root / "runs" / "v2.gpkg"
        self.cache = NodeCache(self.root / "cache")
        self.options = {
            "algorithm_version": "native:buffer@3.44.8",
            "registry_version": "1",
            "parameters": {"distance_m": 100, "dissolve": True},
            "inputs": {"input": sha256_file(self.source), "overlay": "a" * 64},
            "work_crs": "EPSG:32650",
            "environment": {"qgis": "3.44.8", "gdal": "3.10"},
        }
        self.key = node_cache_key("buffer", **self.options)

    def store(self):
        return self.cache.store(self.key, self.source, kind="polygon", run_id="r1", node_id="river_buffer")

    def test_key_is_independent_of_mapping_order_and_tracks_every_component(self):
        reversed_options = {
            key: dict(reversed(list(value.items()))) if isinstance(value, dict) else value
            for key, value in self.options.items()
        }
        self.assertEqual(self.key, node_cache_key("buffer", **reversed_options))
        changes = {
            "algorithm_version": "native:buffer@3.44.9",
            "registry_version": "2",
            "parameters": {"distance_m": 101, "dissolve": True},
            "inputs": {"input": "a" * 64, "overlay": sha256_file(self.source)},
            "work_crs": "EPSG:32651",
            "environment": {"qgis": "3.44.9", "gdal": "3.10"},
        }
        self.assertNotEqual(self.key, node_cache_key("clip", **self.options))
        for key, value in changes.items():
            with self.subTest(component=key):
                self.assertNotEqual(self.key, node_cache_key("buffer", **(self.options | {key: value})))
        with self.assertRaises(ValueError):
            node_cache_key("buffer", **(self.options | {"parameters": {"distance_m": float("nan")}}))

    def test_fingerprint_of_named_parts_detects_changed_added_and_missing_sidecars(self):
        attributes = self.root / "input.dbf"
        attributes.write_bytes(b"roads class A")
        parts = {"shp": self.source, "dbf": attributes}
        original = fingerprint_files(parts)
        self.assertEqual(original, fingerprint_files(dict(reversed(list(parts.items())))))
        self.assertNotEqual(original, fingerprint_files({"shp": self.source}))
        attributes.write_bytes(b"roads class B")
        self.assertNotEqual(original, fingerprint_files(parts))
        attributes.unlink()
        with self.assertRaises(FileNotFoundError):
            fingerprint_files(parts)

    def test_missing_caches_are_misses_and_good_hits_copy_with_provenance(self):
        self.assertIsNone(self.cache.restore(self.key, self.destination))
        self.assertFalse(self.destination.exists())
        cached = self.store()
        self.source.write_bytes(b"changed original")
        reopened = NodeCache(self.cache.root)
        restored = reopened.restore(self.key, self.destination)
        self.assertIsNotNone(restored)
        self.assertEqual(restored.path, self.destination)
        self.assertEqual((restored.run_id, restored.node_id, restored.kind), ("r1", "river_buffer", "polygon"))
        self.assertEqual(restored.sha256, cached.sha256)
        self.assertEqual(restored.size, len(self.destination.read_bytes()))
        self.destination.write_bytes(b"edited restored copy")
        self.assertEqual(sha256_file(cached.path), cached.sha256)
        with self.assertRaises(FileExistsError):
            reopened.restore(self.key, self.destination)
        self.assertEqual(self.destination.read_bytes(), b"edited restored copy")

    def test_corrupted_and_missing_bytes_and_manifest_are_cache_misses(self):
        cached = self.store()
        cached.path.write_bytes(b"replaced cache artifact")
        self.assertIsNone(self.cache.restore(self.key, self.destination))
        self.assertFalse(self.destination.exists())
        cached = self.store()
        cached.path.unlink()
        self.assertIsNone(self.cache.restore(self.key, self.destination))
        cached = self.store()
        (cached.path.parent / "entry.json").write_text("not json", encoding="utf-8")
        self.assertIsNone(self.cache.restore(self.key, self.destination))
        self.store()
        self.assertIsNotNone(self.cache.restore(self.key, self.destination))

    def test_expected_digest_is_checked_before_store_becomes_visible(self):
        with self.assertRaises(ValueError):
            self.cache.store(
                self.key, self.source, kind="polygon", run_id="r1", node_id="node", expected_sha256="b" * 64,
            )
        self.assertIsNone(self.cache.restore(self.key, self.destination))
        with self.assertRaises(ValueError):
            self.cache.restore("../runs", self.destination)

    def test_unexpected_artifact_type_is_a_miss_without_writing_destination(self):
        self.store()
        self.assertIsNone(self.cache.restore(self.key, self.destination, expected_kind="raster"))
        self.assertFalse(self.destination.exists())
        self.assertIsNotNone(self.cache.restore(self.key, self.destination, expected_kind="polygon"))
