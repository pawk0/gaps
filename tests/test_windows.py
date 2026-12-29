"""Runs gaps.py against a real NTFS volume.

Fills, fragments and rearranges the volume, so it only runs on a drive that is
named in GAPS_TEST_DRIVE and labelled GAPSTEST. Needs an elevated prompt. File
locations are checked with fsutil rather than with gaps.py itself.
"""

import csv
import hashlib
import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

DRIVE = os.environ.get("GAPS_TEST_DRIVE", "")
SCRIPT = Path(__file__).resolve().parent.parent / "gaps.py"
CLUSTER = 4096


def run(*command):
    return subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace")


def gaps(*args):
    return run(sys.executable, str(SCRIPT), *map(str, args))


def fsutil_extents(path):
    """Return [(vcn, lcn, clusters), ...] according to Windows."""
    result = run("fsutil", "file", "queryextents", str(path))
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return [
        tuple(int(value, 16) for value in match)[0::2] + (int(match[1], 16),)
        for match in re.findall(
            r"VCN: 0x([0-9a-f]+)\s+Clusters: 0x([0-9a-f]+)\s+LCN: 0x([0-9a-f]+)",
            result.stdout, re.I,
        )
    ]


@unittest.skipUnless(sys.platform == "win32" and DRIVE, "needs GAPS_TEST_DRIVE on Windows")
class WindowsVolumeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if "GAPSTEST" not in run("cmd", "/c", "vol", DRIVE).stdout:
            raise RuntimeError(f"{DRIVE} is not labelled GAPSTEST, refusing to touch it")

    def setUp(self):
        self.dir = Path(f"{DRIVE}\\{self._testMethodName}")
        self.dir.mkdir()
        self.hashes = {}

    def tearDown(self):
        for path, digest in self.hashes.items():
            if path.exists():
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest, path)

    def write(self, name, clusters):
        path = self.dir / name
        data = os.urandom(clusters * CLUSTER)
        with open(path, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        self.hashes[path] = hashlib.sha256(data).hexdigest()
        return path

    def list_gaps(self):
        result = gaps(DRIVE, "--csv", "--sort", "location")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("warning", result.stderr)
        return list(csv.DictReader(io.StringIO(result.stdout)))

    def make_gap(self, clusters=200):
        """Return a listed gap that has a known file on both sides."""
        # Windows chooses where new files go, so retry until three of them are
        # next to each other. Failed attempts stay and fill up other gaps.
        for attempt in range(10):
            left = self.write(f"left \u0416 {attempt}.bin", 50)
            middle = self.write(f"middle {attempt}.bin", clusters)
            right = self.write(f"right {attempt}.bin", 50)
            extents = [fsutil_extents(path) for path in (left, middle, right)]
            start = extents[1][0][1]
            if extents == [
                [(0, start - 50, 50)], [(0, start, clusters)], [(0, start + clusters, 50)],
            ]:
                break
        else:
            self.fail("could not get three files next to each other")
        middle.unlink()
        del self.hashes[middle]
        # Freed clusters become available once the volume is flushed.
        run("fsutil", "volume", "flush", DRIVE)
        found = [gap for gap in self.list_gaps() if int(gap["start_cluster"]) == start]
        self.assertEqual(len(found), 1, f"no gap listed at cluster {start}")
        gap = found[0]
        self.assertEqual(int(gap["clusters"]), clusters)
        self.assertEqual(int(gap["size_bytes"]), clusters * CLUSTER)
        self.assertEqual(gap["left_file"], str(left))
        self.assertEqual(gap["right_file"], str(right))
        return gap["id"], start, start + clusters

    def make_fragmented(self, name, pieces=5, clusters=10):
        path, other = self.dir / name, self.dir / "spacer.bin"
        data = b""
        for _ in range(pieces):
            for target in (path, other):
                piece = os.urandom(clusters * CLUSTER)
                with open(target, "ab") as file:
                    file.write(piece)
                    file.flush()
                    os.fsync(file.fileno())
                if target == path:
                    data += piece
        self.hashes[path] = hashlib.sha256(data).hexdigest()
        self.assertGreater(len(fsutil_extents(path)), 1, "file is not fragmented")
        return path

    def assert_at(self, path, lcn, clusters):
        self.assertEqual(fsutil_extents(path), [(0, lcn, clusters)])

    def move(self, *args):
        result = gaps("move", *args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def assert_refused(self, message, *args):
        result = gaps("move", *args)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(message, result.stderr)

    def test_move_left(self):
        gap, start, _ = self.make_gap()
        first, second = self.write("first.bin", 30), self.make_fragmented("second.bin")
        before = fsutil_extents(first)
        self.move(gap, first, second, "--side", "left", "--dry-run")
        self.assertEqual(fsutil_extents(first), before)
        self.move(gap, first, second, "--side", "left")
        self.assert_at(first, start, 30)
        self.assert_at(second, start + 30, 50)

    def test_move_right(self):
        gap, _, end = self.make_gap()
        first, second = self.write("first.bin", 30), self.make_fragmented("second.bin")
        self.move(gap, first, second, "--side", "right")
        self.assert_at(first, end - 30, 30)
        self.assert_at(second, end - 80, 50)

    def test_move_file_that_is_open(self):
        gap, start, _ = self.make_gap()
        path = self.write("open.bin", 30)
        with open(path, "r+b"):
            self.move(gap, path, "--side", "left")
        self.assert_at(path, start, 30)

    def test_move_large_file(self):
        # More than one MOVE_CHUNK_CLUSTERS piece
        gap, start, _ = self.make_gap(20000)
        path = self.write("large.bin", 18000)
        self.move(gap, path, "--side", "left")
        self.assert_at(path, start, 18000)

    def test_move_folder(self):
        gap, start, _ = self.make_gap()
        folder = self.dir / "folder"
        folder.mkdir()
        for i in range(300):
            (folder / f"a rather long file name to grow the index {i}").touch()
        self.move(gap, folder, "--side", "left")
        table = gaps(DRIVE, "--csv", "--sort", "location").stdout
        self.assertIn(str(folder), table)
        self.assertEqual(len(list(folder.iterdir())), 300)
        self.assertFalse([g for g in self.list_gaps() if int(g["start_cluster"]) == start])

    def test_refusals(self):
        gap, _, _ = self.make_gap()
        self.assert_refused("has only", gap, self.write("big.bin", 201), "--side", "left")
        tiny = self.dir / "tiny.txt"
        tiny.write_text("x")
        self.assert_refused("no clusters", gap, tiny, "--side", "left")
        self.assert_refused("is not on", gap, SCRIPT, "--side", "left")
        self.assert_refused("cannot read", gap, self.dir / "missing", "--side", "left")
        self.assert_refused("no gap", f"{DRIVE[0]}-0", self.write("a.bin", 5), "--side", "left")

        compressed = self.dir / "compressed.bin"
        compressed.write_bytes(b"abcd" * CLUSTER * 16)
        self.assertEqual(run("compact", "/c", str(compressed)).returncode, 0)
        self.assert_refused("compressed or sparse", gap, compressed, "--side", "left")
        sparse = self.write("sparse.bin", 64)
        self.assertEqual(run("fsutil", "sparse", "setflag", str(sparse)).returncode, 0)
        self.assert_refused("compressed or sparse", gap, sparse, "--side", "left")

    def test_refuses_file_compressed_by_windows(self):
        # Windows does not offer this compression on the virtual disk, so use a
        # temporary file on the system drive and --dry-run to change nothing.
        system = os.environ["SystemDrive"]
        listing = gaps(system, "--no-files", "--csv", "--top", 1)
        gap = list(csv.DictReader(io.StringIO(listing.stdout)))[0]["id"]
        with tempfile.TemporaryDirectory(dir=f"{system}\\Windows\\Temp") as folder:
            packed = Path(folder) / "packed.exe"
            packed.write_bytes(b"abcd" * CLUSTER * 16)
            result = run("compact", "/c", "/exe:xpress4k", str(packed))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assert_refused(
                "compressed or sparse", gap, packed, "--side", "left", "--dry-run",
            )


if __name__ == "__main__":
    unittest.main()
