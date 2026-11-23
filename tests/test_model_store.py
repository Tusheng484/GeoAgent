"""Verify only ciphertext persists; exercise the actual Windows user vault."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from geopilot.agent.model_store import ModelStore, ModelStoreError


@unittest.skipUnless(os.name == "nt", "requires Windows DPAPI")
class WindowsStoreTests(unittest.TestCase):
    def test_new_instance_loads_profile_without_plaintext_or_public_key(self):
        with TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve() / "profile"
            store = ModelStore(parent)
            key = "geopilot-test-key-does-not-leave-this-test"
            endpoint, model = "https://example.test/v1/chat/completions", "test-model"
            store.save(endpoint, model, key)
            raw = store.path.read_bytes()
            self.assertNotIn(key.encode(), raw)
            self.assertNotIn(endpoint.encode(), raw)
            self.assertEqual(list(parent.iterdir()), [store.path])
            restarted = ModelStore(parent)
            self.assertEqual(restarted.load(), dict(endpoint=endpoint, model=model, api_key=key))
            self.assertEqual(restarted.describe(), dict(endpoint=endpoint, model=model))
            restarted.clear()
            self.assertIsNone(ModelStore(parent).load())

    def test_invalid_profile_does_not_become_plaintext_fallback(self):
        with TemporaryDirectory() as tmp:
            store = ModelStore(Path(tmp).resolve())
            store.path.write_bytes(b"not ciphertext")
            with self.assertRaises(ModelStoreError):
                store.load()
            store.clear()

