# Merkle Snapshot

A content-addressed snapshot tool for local directories. Capture a tree, compare two snapshots, check object integrity, and restore an earlier version to a fresh directory.

## Try it

Requires Python 3.10+ on macOS or Linux. No external packages.

```sh
demo=$(mktemp -d)
mkdir "$demo/source"
printf 'version one\n' > "$demo/source/note.txt"

first=$(python3 snapshot.py --store "$demo/store" capture "$demo/source")
printf 'version two\n' > "$demo/source/note.txt"
second=$(python3 snapshot.py --store "$demo/store" capture "$demo/source")

python3 snapshot.py --store "$demo/store" diff "$first" "$second"
# M "note.txt"

python3 snapshot.py --store "$demo/store" verify "$first"
# {"trees": 1, "files": 1, "chunks": 1}

python3 snapshot.py --store "$demo/store" restore "$first" "$demo/restored"
cat "$demo/restored/note.txt"
# version one

python3 -m unittest -v
```

## Object layout

```mermaid
flowchart TD
    Root["Snapshot ID (root tree hash)"] --> Tree["Directory entries"]
    Tree --> Manifest["File manifest"]
    Tree --> Subtree["Child tree"]
    Manifest --> First["Chunk hash A"]
    Manifest --> Second["Chunk hash B"]
```

Files are split into 1 MiB chunks, and SHA-256 identifies every typed object. Identical chunks and unchanged directory trees are shared across snapshots. Diff skips unchanged subtrees and reports added or removed directories once, at their root.

Verification walks all reachable objects and checks their hashes and chunk sizes. Restore verifies before writing and refuses an existing destination. The tool preserves regular files, empty directories, and the owner executable bit. It expects a stable source directory and rejects symbolic links and special files.
