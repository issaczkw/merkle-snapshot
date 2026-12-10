"""Capture, verify, diff, and restore content-addressed directory snapshots."""

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path

CHUNK_SIZE = 1024 * 1024
OBJECT_ID = re.compile(r"[0-9a-f]{64}")


def valid_id(value):
    return isinstance(value, str) and OBJECT_ID.fullmatch(value) is not None


def valid_name(name):
    return (
        isinstance(name, str)
        and name not in {"", ".", ".."}
        and not any(char in name for char in "/\\:\0")
    )


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()


class Store:
    def __init__(self, path):
        self.path = path.resolve()

    def object_path(self, object_id):
        if not valid_id(object_id):
            raise ValueError(f"invalid object ID: {object_id!r}")
        return self.path / "objects" / object_id[:2] / object_id[2:]

    def put(self, kind, payload):
        data = kind.encode() + b"\0" + payload
        object_id = hashlib.sha256(data).hexdigest()
        path = self.object_path(object_id)
        if path.exists():
            self.read(object_id, kind)
            return object_id
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(data)
                stream.close()
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        return object_id

    def read(self, object_id, expected):
        path = self.object_path(object_id)
        try:
            data = path.read_bytes()
        except FileNotFoundError as error:
            raise ValueError(f"missing object {object_id}") from error
        if hashlib.sha256(data).hexdigest() != object_id:
            raise ValueError(f"checksum mismatch for {object_id}")
        prefix, separator, payload = data.partition(b"\0")
        if not separator or prefix != expected.encode():
            raise ValueError(f"expected {expected} object at {object_id}")
        return payload

    def tree(self, object_id):
        rows = json.loads(self.read(object_id, "tree"))
        if not isinstance(rows, list):
            raise ValueError(f"invalid tree object {object_id}")
        entries = {}
        for row in rows:
            if not isinstance(row, list) or len(row) != 3:
                raise ValueError(f"invalid tree entry in {object_id}")
            name, kind, child = row
            if not valid_name(name) or name in entries or kind not in ("file", "tree") or not valid_id(child):
                raise ValueError(f"invalid tree entry in {object_id}")
            entries[name] = (kind, child)
        return entries

    def file(self, object_id):
        manifest = json.loads(self.read(object_id, "file"))
        if not isinstance(manifest, dict) or set(manifest) != {"chunks", "executable", "size"}:
            raise ValueError(f"invalid file object {object_id}")
        chunks, executable, size = manifest["chunks"], manifest["executable"], manifest["size"]
        if (
            type(size) is not int
            or size < 0
            or type(executable) is not bool
            or not isinstance(chunks, list)
            or len(chunks) != (size + CHUNK_SIZE - 1) // CHUNK_SIZE
            or not all(valid_id(chunk) for chunk in chunks)
        ):
            raise ValueError(f"invalid file object {object_id}")
        return manifest

    def capture(self, root):
        root = root.absolute()
        if root.is_symlink() or not root.is_dir():
            raise ValueError("source must be a directory")
        root = root.resolve()
        if self.path == root or root in self.path.parents:
            raise ValueError("store must be outside the source directory")
        return self.capture_tree(root)

    def capture_tree(self, directory):
        rows = []
        for child in sorted(directory.iterdir(), key=lambda path: path.name):
            if not valid_name(child.name):
                raise ValueError(f"unsupported filename: {child.name!r}")
            mode = child.lstat().st_mode
            if stat.S_ISDIR(mode):
                rows.append([child.name, "tree", self.capture_tree(child)])
            elif stat.S_ISREG(mode):
                rows.append([child.name, "file", self.capture_file(child)])
            else:
                raise ValueError(f"unsupported filesystem entry: {child}")
        return self.put("tree", canonical(rows))

    def capture_file(self, path):
        chunks = []
        size = 0
        with path.open("rb") as source:
            before = os.fstat(source.fileno())
            while data := source.read(CHUNK_SIZE):
                chunks.append(self.put("chunk", data))
                size += len(data)
            after = os.fstat(source.fileno())
        if size != before.st_size or before.st_mtime_ns != after.st_mtime_ns:
            raise ValueError(f"file changed during capture: {path}")
        return self.put("file", canonical({
            "size": size, "chunks": chunks, "executable": bool(before.st_mode & stat.S_IXUSR),
        }))

    def verify(self, root):
        tree_ids = set()
        file_ids = set()
        chunk_sizes = {}
        pending = [root]
        while pending:
            object_id = pending.pop()
            if object_id in tree_ids:
                continue
            tree_ids.add(object_id)
            for kind, child in self.tree(object_id).values():
                if kind == "tree":
                    pending.append(child)
                elif child not in file_ids:
                    file_ids.add(child)
                    manifest = self.file(child)
                    for index, chunk in enumerate(manifest["chunks"]):
                        if chunk not in chunk_sizes:
                            chunk_sizes[chunk] = len(self.read(chunk, "chunk"))
                        self.check_chunk_size(manifest, index, chunk_sizes[chunk])
        return {"trees": len(tree_ids), "files": len(file_ids), "chunks": len(chunk_sizes)}

    @staticmethod
    def check_chunk_size(manifest, index, actual_size):
        expected = min(CHUNK_SIZE, manifest["size"] - index * CHUNK_SIZE)
        if actual_size != expected:
            raise ValueError(f"wrong size for chunk {manifest['chunks'][index]}")

    def diff(self, left, right, prefix=""):
        if left == right:
            self.tree(left)
            return
        old, new = self.tree(left), self.tree(right)
        for name in sorted(old.keys() | new.keys()):
            path = prefix + name
            if name not in old:
                yield "A", path
            elif name not in new:
                yield "D", path
            elif old[name] != new[name]:
                old_kind, old_id = old[name]
                new_kind, new_id = new[name]
                if old_kind == new_kind == "tree":
                    yield from self.diff(old_id, new_id, path + "/")
                else:
                    yield "M", path

    def restore(self, root, target):
        self.verify(root)
        target.mkdir()
        try:
            self.restore_tree(root, target)
        except BaseException:
            shutil.rmtree(target)
            raise

    def restore_tree(self, root, directory):
        for name, (kind, object_id) in self.tree(root).items():
            target = directory / name
            if kind == "tree":
                target.mkdir()
                self.restore_tree(object_id, target)
            else:
                manifest = self.file(object_id)
                with target.open("xb") as output:
                    for index, chunk in enumerate(manifest["chunks"]):
                        data = self.read(chunk, "chunk")
                        self.check_chunk_size(manifest, index, len(data))
                        output.write(data)
                if manifest["executable"]:
                    target.chmod(target.stat().st_mode | stat.S_IXUSR)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", type=Path, required=True, help="Directory containing the object store")
    actions = parser.add_subparsers(dest="action", required=True)
    capture = actions.add_parser("capture")
    capture.add_argument("directory", type=Path)
    verify = actions.add_parser("verify")
    verify.add_argument("snapshot")
    diff = actions.add_parser("diff")
    diff.add_argument("old")
    diff.add_argument("new")
    restore = actions.add_parser("restore")
    restore.add_argument("snapshot")
    restore.add_argument("destination", type=Path)
    args = parser.parse_args()
    store = Store(args.store)
    try:
        if args.action == "capture":
            print(store.capture(args.directory))
        elif args.action == "verify":
            print(json.dumps(store.verify(args.snapshot)))
        elif args.action == "diff":
            for action, path in store.diff(args.old, args.new):
                print(action, json.dumps(path, ensure_ascii=False))
        elif args.action == "restore":
            store.restore(args.snapshot, args.destination)
    except (OSError, ValueError, RecursionError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
