import os
import tempfile
import unittest
from pathlib import Path

from snapshot import CHUNK_SIZE, Store, canonical


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        session = tempfile.TemporaryDirectory()
        self.addCleanup(session.cleanup)
        self.root = Path(session.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.store = Store(self.root / "store")

    def test_identical_capture_and_shared_chunks(self):
        for name in ("a", "b"):
            (self.source / name).write_bytes(b"x" * CHUNK_SIZE + name.encode())
        first = self.store.capture(self.source)
        self.assertEqual(first, self.store.capture(self.source))
        self.assertEqual(self.store.verify(first), {"trees": 1, "files": 2, "chunks": 3})
        self.assertEqual(list(self.store.diff(first, first)), [])

    def test_nested_diff_and_restore(self):
        folder = self.source / "folder"
        folder.mkdir()
        (self.source / "empty").mkdir()
        script = folder / "run"
        script.write_bytes(b"first")
        script.chmod(0o700)
        (self.source / "gone").write_bytes(b"")
        first = self.store.capture(self.source)
        (self.source / "gone").unlink()
        script.write_bytes(b"second")
        (folder / "new").write_bytes(b"added")
        second = self.store.capture(self.source)
        self.assertEqual(list(self.store.diff(first, second)), [("A", "folder/new"), ("M", "folder/run"), ("D", "gone")])
        target = self.root / "restored"
        self.store.restore(first, target)
        self.assertEqual((target / "folder/run").read_bytes(), b"first")
        self.assertTrue((target / "empty").is_dir())
        self.assertTrue(os.access(target / "folder/run", os.X_OK))
        with self.assertRaises(FileExistsError):
            self.store.restore(first, target)

    def test_corruption_detected_before_destination_creation(self):
        (self.source / "a").write_bytes(b"initial")
        root = self.store.capture(self.source)
        _, manifest_id = self.store.tree(root)["a"]
        chunk = self.store.file(manifest_id)["chunks"][0]
        self.store.object_path(chunk).write_bytes(b"corrupt")
        target = self.root / "restored"
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            self.store.restore(root, target)
        self.assertFalse(target.exists())

    def test_unsafe_tree_paths_are_rejected(self):
        invalid = self.store.put("tree", canonical([["../outside", "file", "a" * 64]]))
        with self.assertRaisesRegex(ValueError, "invalid tree entry"):
            self.store.verify(invalid)

    def test_refuses_embedded_store_and_symlinks(self):
        with self.assertRaisesRegex(ValueError, "outside"):
            Store(self.source / "objects").capture(self.source)
        (self.source / "link").symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, "unsupported filesystem entry"):
            self.store.capture(self.source)
