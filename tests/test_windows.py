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
from unittest import mock

DRIVE = os.environ.get("GAPS_TEST_DRIVE", "")
SCRIPT = Path(__file__).resolve().parent.parent / "gaps.py"
CLUSTER = 4096

sys.path.insert(0, str(SCRIPT.parent))
import gaps as gaps_module


def run(*command):
    return subprocess.run(
        command, capture_output=True, check=False, encoding="utf-8", errors="replace",
    )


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
            result.stdout, re.IGNORECASE,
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
        with path.open("wb") as file:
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

    def gap_at(self, start):
        found = [gap for gap in self.list_gaps() if int(gap["start_cluster"]) == start]
        self.assertEqual(len(found), 1, f"no gap listed at cluster {start}")
        return found[0]

    def make_gap(self, clusters=200):
        """Return a listed gap that has a known file on both sides."""
        left = self.write("left \u0416.bin", 50)
        middle = self.write("middle.bin", clusters)
        right = self.write("right.bin", 50)
        # Windows chooses where new files go, so put them next to each other.
        k32 = gaps_module.load_kernel32()
        with gaps_module.open_volume(k32, DRIVE) as volume:
            free, _ = gaps_module.scan_volume(k32, volume)
            lcn = max(free, key=lambda gap: gap[1])[0]
            for path, size in (left, 50), (middle, clusters), (right, 50):
                gaps_module.place_new_file(k32, volume, path, size, lcn)
                self.assert_at(path, lcn, size)
                lcn += size
        start = fsutil_extents(middle)[0][1]
        middle.unlink()
        del self.hashes[middle]
        # Freed clusters become available once the volume is flushed.
        run("fsutil", "volume", "flush", DRIVE)
        gap = self.gap_at(start)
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
                with target.open("ab") as file:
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

    def assert_refused(self, message, *args, command="move"):
        result = gaps(command, *args)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(message, result.stderr)

    def test_move_left(self):
        gap, start, _ = self.make_gap()
        first, second = self.write("first.bin", 30), self.make_fragmented("second.bin")
        before = fsutil_extents(first)
        summary = (f"to move: {first} (120.00 KiB)\nto move: {second} (200.00 KiB)\n"
                   f"into gap {gap} (800.00 KiB), leaving 480.00 KiB of it free\n")
        result = self.move(gap, first, second, "--side", "left", "--dry-run")
        self.assertTrue(result.stdout.startswith(summary), result.stdout)
        self.assertEqual(fsutil_extents(first), before)
        result = self.move(gap, first, second, "--side", "left")
        self.assertTrue(result.stdout.startswith(summary), result.stdout)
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
        with path.open("r+b"):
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

    def test_move_folder_with_files(self):
        gap, start, end = self.make_gap()
        outside = self.dir / "outside"
        outside.mkdir()
        untouched = self.write("outside/untouched.bin", 5)
        before = fsutil_extents(untouched)
        folder = self.dir / "folder"
        (folder / "a" / "deep").mkdir(parents=True)
        deep = self.write("folder/a/deep/er.bin", 7)
        one = self.write("folder/a/one.bin", 10)
        last = self.write("folder/z.bin", 20)
        first = self.make_fragmented("b.bin")
        first = first.rename(folder / "b.bin")
        self.hashes[first] = self.hashes.pop(self.dir / "b.bin")
        (folder / "tiny.txt").write_text("x")
        (folder / "a" / "hard link.bin").hardlink_to(last)
        link = folder / "link"
        self.assertEqual(run("cmd", "/c", "mklink", "/J", str(link), str(outside)).returncode, 0)

        def check_layout(result, position):
            """Check the files and return the clusters taken by everything."""
            self.assertIn("skipping 1 files", result.stdout)
            self.assertRegex(result.stdout, r"skipping .*link, which is a link")
            used = 0
            # Files come before subfolders, each folder's index before its files.
            for path in (folder, first, last, folder / "a", one, folder / "a/deep", deep):
                size = sum(clusters for _, _, clusters in fsutil_extents(path))
                if size:
                    self.assert_at(path, position(used, size), size)
                used += size
            self.assertGreaterEqual(used, 87)
            self.assertEqual(fsutil_extents(untouched), before)
            return used

        old = fsutil_extents(first)
        self.move(gap, folder, "--side", "left", "--dry-run")
        self.assertEqual(fsutil_extents(first), old)
        # The file is also in the folder, but is only moved once.
        result = self.move(gap, folder, deep, "--side", "left")
        used = check_layout(result, lambda done, size: start + done)

        # Again, from the left side of the gap to the right side of what is left
        gap = self.gap_at(start + used)["id"]
        result = self.move(gap, folder, "--side", "right")
        check_layout(result, lambda done, size: end - done - size)

        compressed = folder / "a" / "compressed.bin"
        compressed.write_bytes(b"abcd" * CLUSTER * 16)
        self.assertEqual(run("compact", "/c", str(compressed)).returncode, 0)
        run("fsutil", "volume", "flush", DRIVE)
        old = fsutil_extents(first)
        listed = max(self.list_gaps(), key=lambda gap: int(gap["clusters"]))["id"]
        self.assert_refused("compressed.bin is compressed", listed, folder, "--side", "left")
        self.assertEqual(fsutil_extents(first), old)

    def test_refusals(self):
        gap, _, _ = self.make_gap()
        self.assert_refused("has only", gap, self.write("big.bin", 201), "--side", "left")
        tiny = self.dir / "tiny.txt"
        tiny.write_text("x")
        self.assert_refused("no clusters", gap, tiny, "--side", "left")
        (self.dir / "small").mkdir()
        (self.dir / "small" / "tiny.txt").write_text("x")
        self.assert_refused("no clusters", gap, self.dir / "small", "--side", "left")
        self.assert_refused("whole drive", gap, f"{DRIVE}\\", "--side", "left")
        self.assert_refused("is not on", gap, SCRIPT, "--side", "left")
        self.assert_refused("cannot read", gap, self.dir / "missing", "--side", "left")
        self.assert_refused("no gap", f"{DRIVE[0]}-0-1", self.write("a.bin", 5), "--side", "left")

        compressed = self.dir / "compressed.bin"
        compressed.write_bytes(b"abcd" * CLUSTER * 16)
        self.assertEqual(run("compact", "/c", str(compressed)).returncode, 0)
        self.assert_refused("compressed or sparse", gap, compressed, "--side", "left")
        sparse = self.write("sparse.bin", 64)
        self.assertEqual(run("fsutil", "sparse", "setflag", str(sparse)).returncode, 0)
        self.assert_refused("compressed or sparse", gap, sparse, "--side", "left")

    def test_refuses_gap_that_changed_size(self):
        old, start, end = self.make_gap()
        first, second = self.write("first.bin", 30), self.write("second.bin", 10)
        self.move(old, first, "--side", "right")
        before = fsutil_extents(second)
        # The gap still starts at the same cluster and the file would fit.
        for side in ("left", "right"):
            self.assert_refused("has changed size", old, second, "--side", side)
            self.assert_refused(
                "has changed size", old, SCRIPT, "--side", side, "--to", self.dir,
                command="copy",
            )
        self.assertEqual(fsutil_extents(second), before)
        self.assertFalse((self.dir / SCRIPT.name).exists())
        new = self.gap_at(start)
        self.assertEqual(int(new["clusters"]), 170)
        self.move(new["id"], second, "--side", "right")
        self.assert_at(second, end - 40, 10)

    def make_sources(self, **sizes):
        """Return files of the given sizes in bytes on another drive."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.assertNotEqual(folder.name[0].upper(), DRIVE[0].upper())
        paths = []
        for name, size in sizes.items():
            path = Path(folder.name) / f"{name} \u0416.bin"
            path.write_bytes(os.urandom(size))
            os.utime(path, (1_600_000_000, 1_600_000_000))
            paths.append(path)
        return paths

    def copy(self, *args):
        result = gaps("copy", *args, "--to", self.dir)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def assert_copied(self, source):
        copy = self.dir / source.name
        self.assertEqual(copy.read_bytes(), source.read_bytes())
        self.assertEqual(copy.stat().st_mtime, source.stat().st_mtime)
        return copy

    def test_copy_left(self):
        gap, start, _ = self.make_gap()
        # Neither size is a multiple of the cluster size; the tiny file in
        # between takes no clusters and must not leave a hole.
        first, tiny, empty, second = self.make_sources(
            first=30 * CLUSTER - 7, tiny=20, empty=0, second=50 * CLUSTER + 1,
        )
        self.copy(gap, first, "--side", "left", "--dry-run")
        self.assertFalse((self.dir / first.name).exists())
        output = self.copy(gap, first, tiny, empty, second, "--side", "left", "--verify")
        for source in (first, tiny, empty, second):
            self.assert_copied(source)
            self.assertIn(hashlib.sha256(source.read_bytes()).hexdigest(), output)
        self.assert_at(self.dir / first.name, start, 30)
        self.assert_at(self.dir / second.name, start + 30, 51)

    def test_copy_right(self):
        gap, _, end = self.make_gap()
        first, second = self.make_sources(first=30 * CLUSTER, second=50 * CLUSTER)
        output = self.copy(gap, first, second, "--side", "right")
        self.assertNotIn("verified", output)
        self.assert_at(self.assert_copied(first), end - 30, 30)
        self.assert_at(self.assert_copied(second), end - 80, 50)

    def test_copy_within_the_same_drive(self):
        gap, start, end = self.make_gap()
        first, second = self.write("first.bin", 30), self.make_fragmented("second.bin")
        before = [fsutil_extents(path) for path in (first, second)]
        folder = self.dir / "copies"
        folder.mkdir()
        for side in ("left", "right"):
            # The original is in the same folder, so there is nowhere to copy to.
            self.assert_refused(
                "already exists", gap, first, "--side", side, "--to", self.dir,
                command="copy",
            )
        for path, side, lcn, size in (
            (second, "right", end - 50, 50), (first, "left", start, 30),
        ):
            result = gaps("copy", gap, path, "--side", side, "--to", folder, "--verify")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(self.hashes[path], result.stdout)
            self.assertEqual((folder / path.name).read_bytes(), path.read_bytes())
            self.assert_at(folder / path.name, lcn, size)
            if side == "right":
                gap = self.gap_at(start)["id"]  # the copy made it shorter
        # The originals stay where they are; tearDown checks their contents.
        self.assertEqual([fsutil_extents(path) for path in (first, second)], before)

    def test_copy_fills_whole_gap(self):
        # Larger than both COPY_CHUNK_BYTES and MOVE_CHUNK_CLUSTERS
        gap, start, _ = self.make_gap(17000)
        source, = self.make_sources(large=17000 * CLUSTER)
        self.copy(gap, source, "--side", "right", "--verify")
        self.assert_at(self.assert_copied(source), start, 17000)

    def make_source_folder(self, sizes):
        """Return a folder on another drive with files of the given sizes in bytes."""
        parent = tempfile.TemporaryDirectory()
        self.addCleanup(parent.cleanup)
        self.assertNotEqual(parent.name[0].upper(), DRIVE[0].upper())
        folder = Path(parent.name) / "folder \u0416"
        folder.mkdir()
        for name, size in sizes.items():
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(os.urandom(size))
            os.utime(path, (1_600_000_000, 1_600_000_000))
        return folder

    def test_copy_folder(self):
        gap, start, _ = self.make_gap()
        source = self.make_source_folder({
            "a/deep/er.bin": 7 * CLUSTER,
            "a/one.bin": 10 * CLUSTER - 7,
            "a/two.bin": 20 * CLUSTER,
            "b.bin": 30 * CLUSTER + 1,
            "tiny.txt": 20,
            "z.bin": 5 * CLUSTER,
        })
        (source / "empty").mkdir()
        single, = self.make_sources(single=3 * CLUSTER)
        content = sorted(path.relative_to(source) for path in source.rglob("*"))
        for i, path in enumerate([source, *source.rglob("*")]):
            if path.is_dir():
                os.utime(path, (1_500_000_000 + i, 1_500_000_000 + i))

        self.copy(gap, source, single, "--side", "left", "--dry-run")
        copy = self.dir / source.name
        self.assertFalse(copy.exists())
        output = self.copy(gap, source, single, "--side", "left", "--verify")
        # The folder's name has a character that the output may have to escape.
        self.assertRegex(
            output, r"^to copy: .*folder .* \(288\.01 KiB\)\nto copy: .*single .* \(12\.00 KiB\)\n"
                    rf"into gap {gap} \(800\.00 KiB\), leaving 492\.00 KiB of it free\n",
        )
        self.assertEqual(output.count("verified"), 7)
        self.assertEqual(sorted(path.relative_to(copy) for path in copy.rglob("*")), content)
        self.assertEqual(copy.stat().st_mtime, source.stat().st_mtime)
        for name in content:
            self.assertEqual((copy / name).stat().st_mtime, (source / name).stat().st_mtime, name)
            if (source / name).is_file():
                self.assertEqual((copy / name).read_bytes(), (source / name).read_bytes(), name)
            else:
                self.assertTrue((copy / name).is_dir(), name)
        # The files of each folder come before those in its subfolders.
        lcn = start
        for path, clusters in (
            (copy / "b.bin", 31), (copy / "z.bin", 5), (copy / "a/one.bin", 10),
            (copy / "a/two.bin", 20), (copy / "a/deep/er.bin", 7),
            (self.dir / single.name, 3),
        ):
            self.assert_at(path, lcn, clusters)
            lcn += clusters

    def test_copy_folder_right_into_root(self):
        gap, _, end = self.make_gap()
        source = self.make_source_folder({"a.bin": 10 * CLUSTER, "b/c.bin": 20 * CLUSTER})
        source = source.rename(source.with_name("copied into root"))
        result = gaps("copy", gap, source, "--to", f"{DRIVE}\\", "--side", "right")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        copy = Path(f"{DRIVE}\\") / source.name
        self.assert_at(copy / "a.bin", end - 10, 10)
        self.assert_at(copy / "b/c.bin", end - 30, 20)

    def test_copy_folder_whose_index_lands_in_the_gap(self):
        # Windows can put the index of the new folder where the next file goes.
        gap, start, _ = self.make_gap()
        names = [f"a rather long file name to grow the index {i:03}" for i in range(100)]
        source = self.make_source_folder(dict.fromkeys(names, CLUSTER))
        copy = self.dir / source.name
        real = gaps_module.keep_folder_out_of_gap
        in_the_way = 0

        def put_index_in_gap_first(k32, volume, folder, gap):
            nonlocal in_the_way
            if folder == copy and (extents := fsutil_extents(folder)):
                size = sum(clusters for _, _, clusters in extents)
                gaps_module.place_new_file(k32, volume, folder, size, gap[0])
                self.assertEqual(fsutil_extents(folder)[0][1], gap[0])
                in_the_way += 1
            real(k32, volume, folder, gap)

        with mock.patch.object(gaps_module, "keep_folder_out_of_gap", put_index_in_gap_first):
            code, _, errors = self.run_in_process(
                "copy", gap, source, "--to", self.dir, "--side", "left", terminal=False,
            )
        self.assertEqual((code, errors), (0, ""))
        self.assertGreater(in_the_way, 50)
        for i, name in enumerate(names):
            self.assert_at(copy / name, start + i, 1)
            self.assertEqual((copy / name).read_bytes(), (source / name).read_bytes())

    def test_failed_folder_copy(self):
        gap, _, _ = self.make_gap()
        source = self.make_source_folder({"a.bin": 5 * CLUSTER, "b/c/d.bin": 5 * CLUSTER})
        copy = self.dir / source.name
        real = gaps_module.hash_from_disk
        for bad in ("a.bin", "d.bin"):
            with mock.patch.object(
                gaps_module, "hash_from_disk",
                lambda k32, path, size, bad=bad: path.name != bad and real(k32, path, size),
            ):
                code, _, errors = self.run_in_process(
                    "copy", gap, source, "--to", self.dir, "--side", "left", "--verify",
                    terminal=False,
                )
            self.assertEqual(code, 1)
            self.assertIn("does not match", errors)
            self.assertNotIn("warning", errors)
            if bad == "a.bin":
                self.assertFalse(copy.exists())
                run("fsutil", "volume", "flush", DRIVE)  # frees the clusters
        # What was finished stays, but not the empty folders after it.
        self.assertEqual(list(copy.rglob("*")), [copy / "a.bin"])
        self.assertEqual((copy / "a.bin").read_bytes(), (source / "a.bin").read_bytes())

    def test_copy_refusals(self):
        gap, _, _ = self.make_gap()
        big, small = self.make_sources(big=200 * CLUSTER + 1, small=5 * CLUSTER)

        def refused(message, *args, to=self.dir):
            self.assert_refused(
                message, gap, *args, "--side", "left", "--to", to, command="copy",
            )

        refused("has only", big)
        folder = self.make_source_folder({"a.bin": CLUSTER, "b/c.bin": 200 * CLUSTER})
        refused("has only", folder)
        refused("whole drive", f"{os.environ['SystemDrive']}\\")
        link = folder / "b" / "link"
        self.assertEqual(run("cmd", "/c", "mklink", "/J", str(link), str(folder)).returncode, 0)
        refused("link is a link", folder)
        self.assertFalse((self.dir / folder.name).exists())
        (self.dir / folder.name).mkdir()
        refused("already exists", folder)
        refused("cannot read", small.parent / "missing")
        refused("is not on", small, to=small.parent)
        refused("cannot read", small, to=self.dir / "missing")
        existing = self.dir / small.name
        existing.write_text("precious")
        refused("already exists", small)
        self.assertEqual(existing.read_text(), "precious")
        compressed = self.dir / "compressed"
        compressed.mkdir()
        self.assertEqual(run("compact", "/c", str(compressed)).returncode, 0)
        refused("compresses new files", small, to=compressed)

    def run_in_process(self, *args, terminal):
        """Return (exit code, output, error output)."""
        output, errors = (
            io.TextIOWrapper(io.BytesIO(), encoding="utf-8", newline="") for _ in range(2)
        )
        errors.isatty = lambda: terminal
        with mock.patch("sys.stderr", errors), mock.patch("sys.stdout", output):
            code = gaps_module.main([str(arg) for arg in args])
        texts = []
        for stream in (output, errors):
            stream.flush()
            texts.append(stream.buffer.getvalue().decode())
        return code, *texts

    def test_failed_verification_deletes_the_copy(self):
        gap, _, _ = self.make_gap()
        source, = self.make_sources(source=5 * CLUSTER)
        real = gaps_module.hash_from_disk

        def corrupt_then_hash(k32, path, size):
            with path.open("r+b") as file:
                byte = file.read(1)
                file.seek(0)
                file.write(bytes([byte[0] ^ 1]))
            return real(k32, path, size)

        with mock.patch.object(gaps_module, "hash_from_disk", corrupt_then_hash):
            code, _, errors = self.run_in_process(
                "copy", gap, source, "--to", self.dir, "--side", "left", "--verify",
                terminal=False,
            )
        self.assertEqual(code, 1)
        self.assertIn("does not match", errors)
        self.assertFalse((self.dir / source.name).exists())

    def test_copy_progress(self):
        gap, start, _ = self.make_gap(5000)
        source, = self.make_sources(source=5000 * CLUSTER)
        with mock.patch.object(gaps_module, "PROGRESS_INTERVAL", 0):
            code, output, errors = self.run_in_process(
                "copy", gap, source, "--to", self.dir, "--side", "left", "--verify",
                terminal=True,
            )
        self.assertEqual(code, 0, errors)
        self.assertRegex(errors, r"\rcopying  20%  4\.00 MiB of 19\.53 MiB  \S+ \S+/s  0:00:\d\d left")
        self.assertIn("\rcopying 100%", errors)
        self.assertIn("\rwaiting for the disk", errors)
        self.assertIn("\rverifying 100%", errors)
        self.assertRegex(errors, r"\r +\r$")
        self.assertNotIn("%", output)
        self.assert_at(self.assert_copied(source), start, 5000)

    def test_move_progress(self):
        gap, start, _ = self.make_gap(10000)
        path = self.write("large.bin", 10000)
        with mock.patch.object(gaps_module, "PROGRESS_INTERVAL", 0):
            code, output, errors = self.run_in_process(
                "move", gap, path, "--side", "left", terminal=True,
            )
        self.assertEqual(code, 0, errors)
        self.assertRegex(errors, r"\rmoving  40%  16\.00 MiB of 39\.06 MiB  \S+ \S+/s  0:00:\d\d left")
        self.assertIn("\rmoving 100%", errors)
        self.assertRegex(errors, r"\r +\r$")
        self.assertNotIn("%", output)
        self.assert_at(path, start, 10000)

    def test_new_file_overlapping_its_target(self):
        # Windows may allocate a new file inside the gap but at the wrong spot.
        gap, start, _ = self.make_gap()
        path = self.write("new.bin", 100)
        self.move(gap, path, "--side", "left")
        k32 = gaps_module.load_kernel32()
        for target in (start + 7, start + 100, start + 60, start):
            with gaps_module.open_volume(k32, DRIVE) as volume:
                gaps_module.place_new_file(k32, volume, path, 100, target)
            self.assert_at(path, target, 100)

    def test_refuses_file_compressed_by_windows(self):
        # Windows does not offer this compression on the virtual disk, so use a
        # temporary file on the system drive and --dry-run to change nothing.
        system = os.environ["SystemDrive"]
        with tempfile.TemporaryDirectory(dir=f"{system}\\Windows\\Temp") as folder:
            packed = Path(folder) / "packed.exe"
            packed.write_bytes(b"abcd" * CLUSTER * 16)
            result = run("compact", "/c", "/exe:xpress4k", str(packed))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            # Last, because the system may change the gap at any time.
            listing = gaps(system, "--no-files", "--csv", "--top", 1)
            gap = next(csv.DictReader(io.StringIO(listing.stdout)))["id"]
            self.assert_refused(
                "compressed or sparse", gap, packed, "--side", "left", "--dry-run",
            )


if __name__ == "__main__":
    unittest.main()
