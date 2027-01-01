"""Runs gaps.py against a real NTFS volume.

Fills, fragments and rearranges the volume, so it only runs on a drive that is
named in GAPS_TEST_DRIVE and labelled GAPSTEST. Needs an elevated prompt. File
locations are checked with fsutil rather than with gaps.py itself.
"""

import csv
import ctypes
import hashlib
import io
import itertools
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import gaps as gaps_module

DRIVE = os.environ.get("GAPS_TEST_DRIVE", "")
SCRIPT = Path(__file__).resolve().parent.parent / "gaps.py"
CLUSTER = 4096

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or not DRIVE, reason="needs GAPS_TEST_DRIVE on Windows",
)


def run(*command):
    return subprocess.run(
        command, capture_output=True, check=False, encoding="utf-8", errors="replace",
    )


def gaps(*args):
    return run(sys.executable, str(SCRIPT), *map(str, args))


def sha256(path):
    """Files are compared by hash, as pytest is very slow to show how large ones differ."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fsutil_extents(path):
    """Return [(vcn, lcn, clusters), ...] according to Windows."""
    result = run("fsutil", "file", "queryextents", str(path))
    assert result.returncode == 0, result.stdout + result.stderr
    return [
        tuple(int(value, 16) for value in match)[0::2] + (int(match[1], 16),)
        for match in re.findall(
            r"VCN: 0x([0-9a-f]+)\s+Clusters: 0x([0-9a-f]+)\s+LCN: 0x([0-9a-f]+)",
            result.stdout, re.IGNORECASE,
        )
    ]


def assert_at(path, lcn, clusters):
    assert fsutil_extents(path) == [(0, lcn, clusters)]


def list_gaps():
    result = gaps(DRIVE, "--csv", "--sort", "location")
    assert result.returncode == 0, result.stderr
    assert "warning" not in result.stderr
    return list(csv.DictReader(io.StringIO(result.stdout)))


def gap_at(start):
    found = [gap for gap in list_gaps() if int(gap["start_cluster"]) == start]
    assert len(found) == 1, f"no gap listed at cluster {start}"
    return found[0]


def move(*args):
    result = gaps("move", *args)
    assert result.returncode == 0, result.stdout + result.stderr
    return result


def assert_refused(message, *args, command="move"):
    result = gaps(command, *args)
    assert result.returncode == 1, result.stdout + result.stderr
    assert message in result.stderr


class Workspace:
    """A folder on the test drive and the files that a test puts there."""

    def __init__(self, folder):
        self.dir = folder
        self.hashes = {}  # of the files whose contents must not change

    def write(self, name, clusters):
        path = self.dir / name
        data = os.urandom(clusters * CLUSTER)
        with path.open("wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        self.hashes[path] = hashlib.sha256(data).hexdigest()
        return path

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
                assert_at(path, lcn, size)
                lcn += size
        start = fsutil_extents(middle)[0][1]
        middle.unlink()
        del self.hashes[middle]
        # Freed clusters become available once the volume is flushed.
        run("fsutil", "volume", "flush", DRIVE)
        gap = gap_at(start)
        assert int(gap["clusters"]) == clusters
        assert int(gap["size_bytes"]) == clusters * CLUSTER
        assert gap["left_file"] == str(left)
        assert gap["right_file"] == str(right)
        return gap["id"], start, start + clusters

    def make_gaps(self, *sizes):
        """Make gaps of these sizes that are next to each other, with a file in between."""
        parts = [(self.write("before.bin", 5), 5)]
        doomed = []
        for i, clusters in enumerate(sizes):
            doomed.append(self.write(f"doomed {i}.bin", clusters))
            parts += [(doomed[-1], clusters), (self.write(f"between {i}.bin", 5), 5)]
        k32 = gaps_module.load_kernel32()
        with gaps_module.open_volume(k32, DRIVE) as volume:
            free, _ = gaps_module.scan_volume(k32, volume)
            lcn = max(free, key=lambda gap: gap[1])[0]
            for path, size in parts:
                gaps_module.place_new_file(k32, volume, path, size, lcn)
                assert_at(path, lcn, size)
                lcn += size
        starts = [fsutil_extents(path)[0][1] for path in doomed]
        for path in doomed:
            path.unlink()
            del self.hashes[path]
        run("fsutil", "volume", "flush", DRIVE)
        for start, clusters in zip(starts, sizes, strict=True):
            assert int(gap_at(start)["clusters"]) == clusters
        return starts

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
        assert len(fsutil_extents(path)) > 1, "file is not fragmented"
        return path

    def copy(self, *args):
        """Copy files or folders to this folder and return the output."""
        result = gaps("copy", *args, "--to", self.dir)
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stderr == ""
        return result.stdout

    def assert_copied(self, source):
        copy = self.dir / source.name
        assert sha256(copy) == sha256(source)
        assert copy.stat().st_mtime == source.stat().st_mtime
        return copy


@pytest.fixture(scope="module", autouse=True)
def check_label():
    if "GAPSTEST" not in run("cmd", "/c", "vol", DRIVE).stdout:
        raise RuntimeError(f"{DRIVE} is not labelled GAPSTEST, refusing to touch it")


@pytest.fixture
def work(request):
    """A folder named after the test, whose files are checked for damage at the end."""
    workspace = Workspace(Path(f"{DRIVE}\\{request.node.name}"))
    workspace.dir.mkdir()
    yield workspace
    for path, digest in workspace.hashes.items():
        if path.exists():
            assert sha256(path) == digest, path


@pytest.fixture
def make_sources(tmp_path):
    """Return a function that makes files of the given sizes in bytes on another drive."""
    assert str(tmp_path)[0].upper() != DRIVE[0].upper()

    def make(**sizes):
        paths = []
        for name, size in sizes.items():
            path = tmp_path / f"{name} \u0416.bin"
            path.write_bytes(os.urandom(size))
            os.utime(path, (1_600_000_000, 1_600_000_000))
            paths.append(path)
        return paths

    return make


@pytest.fixture
def make_source_folder(tmp_path):
    """Return a function that makes a folder on another drive.

    It contains files of the given sizes in bytes.
    """
    assert str(tmp_path)[0].upper() != DRIVE[0].upper()

    def make(sizes):
        folder = tmp_path / "folder \u0416"
        folder.mkdir()
        for name, size in sizes.items():
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(os.urandom(size))
            os.utime(path, (1_600_000_000, 1_600_000_000))
        return folder

    return make


@pytest.fixture
def run_in_process(capsys, monkeypatch):
    """Return a function that runs gaps.py where it can be patched.

    It returns (exit code, output, error output).
    """
    def run_main(*args, terminal):
        capsys.readouterr()  # drop earlier output
        monkeypatch.setattr(sys.stderr, "isatty", lambda: terminal)
        code = gaps_module.main([str(arg) for arg in args])
        return code, *capsys.readouterr()

    return run_main


def test_move_left(work):
    gap, start, _ = work.make_gap()
    first, second = work.write("first.bin", 30), work.make_fragmented("second.bin")
    before = fsutil_extents(first)
    summary = (f"to move: {first} (120.00 KiB)\nto move: {second} (200.00 KiB)\n"
               f"into gap {gap} (800.00 KiB), leaving 480.00 KiB of it free\n")
    result = move(gap, first, second, "--side", "left", "--dry-run")
    assert result.stdout.startswith(summary), result.stdout
    assert fsutil_extents(first) == before
    result = move(gap, first, second, "--side", "left")
    assert result.stdout.startswith(summary), result.stdout
    assert_at(first, start, 30)
    assert_at(second, start + 30, 50)


def test_move_right(work):
    gap, _, end = work.make_gap()
    first, second = work.write("first.bin", 30), work.make_fragmented("second.bin")
    move(gap, first, second, "--side", "right")
    assert_at(first, end - 30, 30)
    assert_at(second, end - 80, 50)


def test_move_file_that_is_open(work):
    gap, start, _ = work.make_gap()
    path = work.write("open.bin", 30)
    with path.open("r+b"):
        move(gap, path, "--side", "left")
    assert_at(path, start, 30)


def test_move_large_file(work):
    # More than one MOVE_CHUNK_CLUSTERS piece
    gap, start, _ = work.make_gap(20000)
    path = work.write("large.bin", 18000)
    move(gap, path, "--side", "left")
    assert_at(path, start, 18000)


@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize("clusters", [200, 50, 7, 1])
def test_slide(work, side, clusters):
    # The files next to the gap have 50 clusters, so they can be larger than it.
    gap, start, end = work.make_gap(clusters)
    left, right = work.dir / "left \u0416.bin", work.dir / "right.bin"
    moved, other = (left, right) if side == "right" else (right, left)
    before = [fsutil_extents(path) for path in (moved, other)]
    result = gaps("slide", gap, "--to", side, "--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "would move" in result.stdout
    assert [fsutil_extents(path) for path in (moved, other)] == before

    result = gaps("slide", gap, "--to", side)
    assert result.returncode == 0, result.stdout + result.stderr
    assert_at(moved, end - 50 if side == "right" else start, 50)
    assert fsutil_extents(other) == before[1]


def test_slide_large_file(work):
    # Both the file and the gap are larger than MOVE_CHUNK_CLUSTERS.
    gap, start, end = work.make_gap(20000)
    path = work.write("large.bin", 14000)
    move(gap, path, "--side", "left")
    for side, lcn in ("right", end - 14000), ("left", start):
        gap = gap_at(start + 14000 if side == "right" else start)
        assert int(gap["clusters"]) == 6000
        result = gaps("slide", gap["id"], "--to", side)
        assert result.returncode == 0, result.stdout + result.stderr
        assert_at(path, lcn, 14000)
        run("fsutil", "volume", "flush", DRIVE)


def test_slide_file_in_several_pieces(work):
    gap, start, end = work.make_gap()
    k32 = gaps_module.load_kernel32()

    def put_first_piece_left(path):
        with gaps_module.open_volume(k32, DRIVE) as volume, \
                gaps_module.open_file(k32, path) as handle:
            list(gaps_module.move_clusters(k32, volume, handle, 0, start, 10))
        extents = fsutil_extents(path)
        assert extents[0] == (0, start, 10)
        assert len(extents) > 1
        return gap_at(start + 10)["id"]

    path = work.make_fragmented("small.bin")
    result = gaps("slide", put_first_piece_left(path), "--to", "right")
    assert result.returncode == 0, result.stdout + result.stderr
    assert_at(path, end - 50, 50)
    run("fsutil", "volume", "flush", DRIVE)

    big = work.write("big.bin", 300)
    gap = put_first_piece_left(big)
    before = fsutil_extents(big)
    assert_refused("several pieces and larger", gap, "--to", "right", command="slide")
    assert fsutil_extents(big) == before


def test_slide_refusals(work):
    old, start, _ = work.make_gap()
    move(old, work.write("a.bin", 5), "--side", "right")
    assert_refused("has changed size", old, "--to", "right", command="slide")
    last = list_gaps()[-1]
    assert last["right_file"] == "(end of volume)"
    assert_refused("no file to move", last["id"], "--to", "left", command="slide")

    compressed = work.dir / "compressed.bin"
    compressed.write_bytes(os.urandom(CLUSTER * 16))
    move(gap_at(start)["id"], compressed, "--side", "left")
    assert run("compact", "/c", str(compressed)).returncode == 0
    run("fsutil", "volume", "flush", DRIVE)
    lcn = max(lcn + clusters for _, lcn, clusters in fsutil_extents(compressed))
    before = fsutil_extents(compressed)
    assert_refused("compressed or sparse", gap_at(lcn)["id"], "--to", "right", command="slide")
    assert fsutil_extents(compressed) == before


def test_move_folder(work):
    gap, start, _ = work.make_gap()
    folder = work.dir / "folder"
    folder.mkdir()
    for i in range(300):
        (folder / f"a rather long file name to grow the index {i}").touch()
    move(gap, folder, "--side", "left")
    table = gaps(DRIVE, "--csv", "--sort", "location").stdout
    assert str(folder) in table
    assert len(list(folder.iterdir())) == 300
    assert not [g for g in list_gaps() if int(g["start_cluster"]) == start]


def test_move_folder_with_files(work):
    gap, start, end = work.make_gap()
    outside = work.dir / "outside"
    outside.mkdir()
    untouched = work.write("outside/untouched.bin", 5)
    before = fsutil_extents(untouched)
    folder = work.dir / "folder"
    (folder / "a" / "deep").mkdir(parents=True)
    deep = work.write("folder/a/deep/er.bin", 7)
    one = work.write("folder/a/one.bin", 10)
    last = work.write("folder/z.bin", 20)
    first = work.make_fragmented("b.bin")
    first = first.rename(folder / "b.bin")
    work.hashes[first] = work.hashes.pop(work.dir / "b.bin")
    (folder / "tiny.txt").write_text("x")
    (folder / "a" / "hard link.bin").hardlink_to(last)
    link = folder / "link"
    assert run("cmd", "/c", "mklink", "/J", str(link), str(outside)).returncode == 0

    def check_layout(result, position):
        """Check the files and return the clusters taken by everything."""
        assert "skipping 1 files" in result.stdout
        assert re.search(r"skipping .*link, which is a link", result.stdout)
        used = 0
        # Files come before subfolders, each folder's index before its files.
        for path in (folder, first, last, folder / "a", one, folder / "a/deep", deep):
            size = sum(clusters for _, _, clusters in fsutil_extents(path))
            if size:
                assert_at(path, position(used, size), size)
            used += size
        assert used >= 87
        assert fsutil_extents(untouched) == before
        return used

    old = fsutil_extents(first)
    move(gap, folder, "--side", "left", "--dry-run")
    assert fsutil_extents(first) == old
    # The file is also in the folder, but is only moved once.
    result = move(gap, folder, deep, "--side", "left")
    used = check_layout(result, lambda done, size: start + done)

    # Again, from the left side of the gap to the right side of what is left
    gap = gap_at(start + used)["id"]
    result = move(gap, folder, "--side", "right")
    check_layout(result, lambda done, size: end - done - size)

    compressed = folder / "a" / "compressed.bin"
    compressed.write_bytes(b"abcd" * CLUSTER * 16)
    assert run("compact", "/c", str(compressed)).returncode == 0
    run("fsutil", "volume", "flush", DRIVE)
    old = fsutil_extents(first)
    listed = max(list_gaps(), key=lambda gap: int(gap["clusters"]))["id"]
    assert_refused("compressed.bin is compressed", listed, folder, "--side", "left")
    assert fsutil_extents(first) == old


def test_refusals(work):
    gap, _, _ = work.make_gap()
    assert_refused("has only", gap, work.write("big.bin", 201), "--side", "left")
    tiny = work.dir / "tiny.txt"
    tiny.write_text("x")
    assert_refused("no clusters", gap, tiny, "--side", "left")
    (work.dir / "small").mkdir()
    (work.dir / "small" / "tiny.txt").write_text("x")
    assert_refused("no clusters", gap, work.dir / "small", "--side", "left")
    assert_refused("whole drive", gap, f"{DRIVE}\\", "--side", "left")
    assert_refused("is not on", gap, SCRIPT, "--side", "left")
    assert_refused("cannot read", gap, work.dir / "missing", "--side", "left")
    assert_refused("no gap", f"{DRIVE[0]}-0-1", work.write("a.bin", 5), "--side", "left")

    compressed = work.dir / "compressed.bin"
    compressed.write_bytes(b"abcd" * CLUSTER * 16)
    assert run("compact", "/c", str(compressed)).returncode == 0
    assert_refused("compressed or sparse", gap, compressed, "--side", "left")
    sparse = work.write("sparse.bin", 64)
    assert run("fsutil", "sparse", "setflag", str(sparse)).returncode == 0
    assert_refused("compressed or sparse", gap, sparse, "--side", "left")


def test_refuses_gap_that_changed_size(work):
    old, start, end = work.make_gap()
    first, second = work.write("first.bin", 30), work.write("second.bin", 10)
    move(old, first, "--side", "right")
    before = fsutil_extents(second)
    # The gap still starts at the same cluster and the file would fit.
    for side in ("left", "right"):
        assert_refused("has changed size", old, second, "--side", side)
        assert_refused(
            "has changed size", old, SCRIPT, "--side", side, "--to", work.dir,
            command="copy",
        )
    assert fsutil_extents(second) == before
    assert not (work.dir / SCRIPT.name).exists()
    new = gap_at(start)
    assert int(new["clusters"]) == 170
    move(new["id"], second, "--side", "right")
    assert_at(second, end - 40, 10)


def test_copy_left(work, make_sources):
    gap, start, _ = work.make_gap()
    # Neither size is a multiple of the cluster size; the tiny file in
    # between takes no clusters and must not leave a hole.
    first, tiny, empty, second = make_sources(
        first=30 * CLUSTER - 7, tiny=20, empty=0, second=50 * CLUSTER + 1,
    )
    work.copy(gap, first, "--side", "left", "--dry-run")
    assert not (work.dir / first.name).exists()
    output = work.copy(gap, first, tiny, empty, second, "--side", "left", "--verify")
    for source in (first, tiny, empty, second):
        work.assert_copied(source)
        assert sha256(source) in output
    assert_at(work.dir / first.name, start, 30)
    assert_at(work.dir / second.name, start + 30, 51)


def test_copy_right(work, make_sources):
    gap, _, end = work.make_gap()
    first, second = make_sources(first=30 * CLUSTER, second=50 * CLUSTER)
    output = work.copy(gap, first, second, "--side", "right")
    assert "verified" not in output
    assert_at(work.assert_copied(first), end - 30, 30)
    assert_at(work.assert_copied(second), end - 80, 50)


def test_copy_within_the_same_drive(work):
    gap, start, end = work.make_gap()
    first, second = work.write("first.bin", 30), work.make_fragmented("second.bin")
    before = [fsutil_extents(path) for path in (first, second)]
    folder = work.dir / "copies"
    folder.mkdir()
    for side in ("left", "right"):
        # The original is in the same folder, so there is nowhere to copy to.
        assert_refused(
            "already exists", gap, first, "--side", side, "--to", work.dir,
            command="copy",
        )
    for path, side, lcn, size in (
        (second, "right", end - 50, 50), (first, "left", start, 30),
    ):
        result = gaps("copy", gap, path, "--side", side, "--to", folder, "--verify")
        assert result.returncode == 0, result.stdout + result.stderr
        assert work.hashes[path] in result.stdout
        assert sha256(folder / path.name) == sha256(path)
        assert_at(folder / path.name, lcn, size)
        if side == "right":
            gap = gap_at(start)["id"]  # the copy made it shorter
    # The originals stay where they are; the work fixture checks their contents.
    assert [fsutil_extents(path) for path in (first, second)] == before


def test_copy_fills_whole_gap(work, make_sources):
    # Larger than both COPY_CHUNK_BYTES and MOVE_CHUNK_CLUSTERS
    gap, start, _ = work.make_gap(17000)
    source, = make_sources(large=17000 * CLUSTER)
    work.copy(gap, source, "--side", "right", "--verify")
    assert_at(work.assert_copied(source), start, 17000)


def test_copy_folder(work, make_sources, make_source_folder):
    gap, start, _ = work.make_gap()
    source = make_source_folder({
        "a/deep/er.bin": 7 * CLUSTER,
        "a/one.bin": 10 * CLUSTER - 7,
        "a/two.bin": 20 * CLUSTER,
        "b.bin": 30 * CLUSTER + 1,
        "tiny.txt": 20,
        "z.bin": 5 * CLUSTER,
    })
    (source / "empty").mkdir()
    single, = make_sources(single=3 * CLUSTER)
    content = sorted(path.relative_to(source) for path in source.rglob("*"))
    for i, path in enumerate([source, *source.rglob("*")]):
        if path.is_dir():
            os.utime(path, (1_500_000_000 + i, 1_500_000_000 + i))

    work.copy(gap, source, single, "--side", "left", "--dry-run")
    copy = work.dir / source.name
    assert not copy.exists()
    output = work.copy(gap, source, single, "--side", "left", "--verify")
    # The folder's name has a character that the output may have to escape.
    assert re.search(
        r"^to copy: .*folder .* \(288\.01 KiB\)\nto copy: .*single .* \(12\.00 KiB\)\n"
        rf"into gap {gap} \(800\.00 KiB\), leaving 492\.00 KiB of it free\n", output,
    )
    assert output.count("verified") == 7
    assert sorted(path.relative_to(copy) for path in copy.rglob("*")) == content
    assert copy.stat().st_mtime == source.stat().st_mtime
    for name in content:
        assert (copy / name).stat().st_mtime == (source / name).stat().st_mtime, name
        if (source / name).is_file():
            assert sha256(copy / name) == sha256(source / name), name
        else:
            assert (copy / name).is_dir(), name
    # The files of each folder come before those in its subfolders.
    lcn = start
    for path, clusters in (
        (copy / "b.bin", 31), (copy / "z.bin", 5), (copy / "a/one.bin", 10),
        (copy / "a/two.bin", 20), (copy / "a/deep/er.bin", 7),
        (work.dir / single.name, 3),
    ):
        assert_at(path, lcn, clusters)
        lcn += clusters


def test_copy_folder_right_into_root(work, make_source_folder):
    gap, _, end = work.make_gap()
    source = make_source_folder({"a.bin": 10 * CLUSTER, "b/c.bin": 20 * CLUSTER})
    source = source.rename(source.with_name("copied into root"))
    result = gaps("copy", gap, source, "--to", f"{DRIVE}\\", "--side", "right")
    assert result.returncode == 0, result.stdout + result.stderr
    copy = Path(f"{DRIVE}\\") / source.name
    assert_at(copy / "a.bin", end - 10, 10)
    assert_at(copy / "b/c.bin", end - 30, 20)


def test_copy_folder_whose_index_lands_in_the_gap(
    work, make_source_folder, run_in_process, monkeypatch,
):
    # Windows can put the index of the new folder where the next file goes.
    gap, start, _ = work.make_gap()
    names = [f"a rather long file name to grow the index {i:03}" for i in range(100)]
    source = make_source_folder(dict.fromkeys(names, CLUSTER))
    copy = work.dir / source.name
    real = gaps_module.keep_folder_out_of_gap
    in_the_way = 0

    def put_index_in_gap_first(k32, volume, folder, gap):
        nonlocal in_the_way
        if folder == copy and (extents := fsutil_extents(folder)):
            size = sum(clusters for _, _, clusters in extents)
            gaps_module.place_new_file(k32, volume, folder, size, gap[0])
            assert fsutil_extents(folder)[0][1] == gap[0]
            in_the_way += 1
        real(k32, volume, folder, gap)

    monkeypatch.setattr(gaps_module, "keep_folder_out_of_gap", put_index_in_gap_first)
    code, _, errors = run_in_process(
        "copy", gap, source, "--to", work.dir, "--side", "left", terminal=False,
    )
    assert (code, errors) == (0, "")
    assert in_the_way > 50
    for i, name in enumerate(names):
        assert_at(copy / name, start + i, 1)
        assert sha256(copy / name) == sha256(source / name)


def test_failed_folder_copy(work, make_source_folder, run_in_process, monkeypatch):
    gap, _, _ = work.make_gap()
    source = make_source_folder({"a.bin": 5 * CLUSTER, "b/c/d.bin": 5 * CLUSTER})
    copy = work.dir / source.name
    real = gaps_module.hash_from_disk
    for bad in ("a.bin", "d.bin"):
        monkeypatch.setattr(
            gaps_module, "hash_from_disk",
            lambda k32, path, size, bad=bad: path.name != bad and real(k32, path, size),
        )
        code, _, errors = run_in_process(
            "copy", gap, source, "--to", work.dir, "--side", "left", "--verify",
            terminal=False,
        )
        assert code == 1
        assert "does not match" in errors
        assert "warning" not in errors
        if bad == "a.bin":
            assert not copy.exists()
            run("fsutil", "volume", "flush", DRIVE)  # frees the clusters
    # What was finished stays, but not the empty folders after it.
    assert list(copy.rglob("*")) == [copy / "a.bin"]
    assert sha256(copy / "a.bin") == sha256(source / "a.bin")


def test_copy_refusals(work, make_sources, make_source_folder):
    gap, _, _ = work.make_gap()
    big, small = make_sources(big=200 * CLUSTER + 1, small=5 * CLUSTER)

    def refused(message, *args, to=work.dir):
        assert_refused(
            message, gap, *args, "--side", "left", "--to", to, command="copy",
        )

    refused("has only", big)
    folder = make_source_folder({"a.bin": CLUSTER, "b/c.bin": 200 * CLUSTER})
    refused("has only", folder)
    refused("whole drive", f"{os.environ['SystemDrive']}\\")
    link = folder / "b" / "link"
    assert run("cmd", "/c", "mklink", "/J", str(link), str(folder)).returncode == 0
    refused("link is a link", folder)
    assert not (work.dir / folder.name).exists()
    (work.dir / folder.name).mkdir()
    refused("already exists", folder)
    refused("cannot read", small.parent / "missing")
    refused("is not on", small, to=small.parent)
    refused("cannot read", small, to=work.dir / "missing")
    existing = work.dir / small.name
    existing.write_text("precious")
    refused("already exists", small)
    assert existing.read_text() == "precious"
    compressed = work.dir / "compressed"
    compressed.mkdir()
    assert run("compact", "/c", str(compressed)).returncode == 0
    refused("compresses new files", small, to=compressed)


def count_filled(before, paths):
    """Check that each file is in one piece within one of the gaps that there were before.

    Return the number of gaps that are now full.
    """
    used = dict.fromkeys(before, 0)
    places = []
    for path in paths:
        (vcn, lcn, clusters), = fsutil_extents(path)
        assert vcn == 0
        start = max(start for start in before if start <= lcn)
        assert lcn + clusters <= start + before[start], path
        used[start] += clusters
        places.append((lcn, lcn + clusters))
    places.sort()
    assert all(a[1] <= b[0] for a, b in itertools.pairwise(places))
    return sum(used[start] == clusters for start, clusters in before.items())


def gap_sizes():
    return {int(gap["start_cluster"]): int(gap["clusters"]) for gap in list_gaps()}


def test_fill(work, make_sources, make_source_folder):
    # There are other gaps from earlier tests, which are just as good if they are as large.
    work.make_gaps(301, 407, 523, 611)
    source = make_source_folder({
        "a/deep/er.bin": 200 * CLUSTER,  # fills 301 together with b.bin
        "a/one.bin": 407 * CLUSTER - 7,
        "b.bin": 101 * CLUSTER - 4095,
        "tiny.txt": 20,
        "z.bin": 523 * CLUSTER,
        "empty.bin": 0,
    })
    (source / "empty").mkdir()
    single, = make_sources(single=600 * CLUSTER)
    for i, path in enumerate([source, *source.rglob("*")]):
        if path.is_dir():
            os.utime(path, (1_500_000_000 + i, 1_500_000_000 + i))
    before = gap_sizes()

    def fill(*args):
        result = gaps("fill", source, single, "--to", work.dir, *args)
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stderr == ""
        filled = re.search(
            rf"^into \d+ of the \d+ gaps on {DRIVE}, (\d+) of which (is|are) then full$",
            result.stdout, re.MULTILINE)
        assert filled, result.stdout
        return result.stdout, int(filled[1])

    output, expected = fill("--dry-run")
    assert output.count("would copy to") == 7
    assert output.count("would create folder") == 4
    assert expected >= 3
    copy = work.dir / source.name
    assert not copy.exists()
    assert gap_sizes() == before

    output, filled = fill("--verify")
    assert output.count("verified") == 7
    content = sorted(path.relative_to(source) for path in source.rglob("*"))
    assert sorted(path.relative_to(copy) for path in copy.rglob("*")) == content
    assert copy.stat().st_mtime == source.stat().st_mtime
    for name in content:
        assert (copy / name).stat().st_mtime == (source / name).stat().st_mtime, name
        if (source / name).is_file():
            assert sha256(copy / name) == sha256(source / name), name
    large = [copy / name for name in ("a/deep/er.bin", "a/one.bin", "b.bin", "z.bin")]
    assert count_filled(before, [*large, work.assert_copied(single)]) == filled == expected


def test_fill_with_many_files(work, make_source_folder):
    # The index of the folder and the MFT have to grow for these.
    work.make_gaps(*range(1, 40))
    sizes = {f"a rather long file name to grow the index {i:03}": (i % 7 + 1) * CLUSTER
             for i in range(400)}
    source = make_source_folder(sizes)
    before = gap_sizes()
    result = gaps("fill", source, "--to", work.dir)
    assert (result.returncode, result.stderr) == (0, ""), result.stdout + result.stderr
    copy = work.dir / source.name
    filled = re.search(r"into \d+ of the (\d+) gaps on .*, (\d+) of which", result.stdout)
    assert filled
    for name, size in sizes.items():
        assert sha256(copy / name) == sha256(source / name)
        assert fsutil_extents(copy / name)[0][2] == size // CLUSTER, "in several pieces"
    after = gap_sizes()
    print(f"{len(before)} gaps before, {filled[1]} when the files were created, {filled[2]} "
          f"to fill, {len(after)} after")
    assert int(filled[2]) >= 39
    # Something else can have made or used a few gaps in the meantime.
    assert abs(int(filled[1]) - int(filled[2]) - len(after)) <= 5


def test_fill_when_something_else_takes_the_gap(
    work, make_sources, run_in_process, monkeypatch,
):
    work.make_gaps(331, 347)
    first, second = make_sources(first=331 * CLUSTER, second=347 * CLUSTER)
    other = work.write("other.bin", 10)
    real = gaps_module.place_new_file
    taken = []

    def take_it_first(k32, volume, path, size, target):
        if not taken:
            taken.append(target)
            gaps_module.move_file(k32, volume, other, 10, target + 50)
        real(k32, volume, path, size, target)

    monkeypatch.setattr(gaps_module, "place_new_file", take_it_first)
    code, output, errors = run_in_process(
        "fill", first, second, "--to", work.dir, terminal=False,
    )
    assert (code, errors) == (0, ""), output + errors
    assert_at(other, taken[0] + 50, 10)
    for source, clusters in (first, 331), (second, 347):
        (_, lcn, length), = fsutil_extents(work.assert_copied(source))
        assert length == clusters
        assert lcn != taken[0]


def test_failed_fill(work, make_source_folder, run_in_process, monkeypatch):
    work.make_gaps(20)
    source = make_source_folder({
        "large.bin": 20 * CLUSTER, "a/bad.bin": 10 * CLUSTER, "a/b/small.bin": 5 * CLUSTER,
        "tiny.txt": 20,
    })
    real = gaps_module.hash_from_disk
    monkeypatch.setattr(
        gaps_module, "hash_from_disk",
        lambda k32, path, size: path.name != "bad.bin" and real(k32, path, size),
    )
    code, _, errors = run_in_process(
        "fill", source, "--to", work.dir, "--verify", terminal=False,
    )
    assert code == 1
    assert "VERIFICATION FAILED" in errors
    assert "warning" not in errors
    # What was finished stays, but neither the empty files nor the empty folders.
    copy = work.dir / source.name
    assert sorted(copy.rglob("*")) == [copy / "large.bin", copy / "tiny.txt"]
    assert sha256(copy / "large.bin") == sha256(source / "large.bin")


def test_fill_refusals(work, make_sources, tmp_path):
    small, = make_sources(small=5 * CLUSTER)

    def refused(message, *args, to=work.dir):
        assert_refused(message, *args, "--to", to, command="fill")

    huge = tmp_path / "huge.bin"
    huge.touch()
    assert run("fsutil", "sparse", "setflag", str(huge)).returncode == 0
    free = gap_sizes().values()
    assert max(free) + 1 < sum(free)
    for size, message in (max(free) + 1, "in one piece each"), (sum(free) + 1, "free"):
        os.truncate(huge, size * CLUSTER)
        refused(message, huge, small)
    assert not list(work.dir.iterdir())
    refused("cannot read", small.parent / "missing")
    refused("cannot read", small, to=work.dir / "missing")
    refused("not a folder", small, to=work.write("file.bin", 1))
    existing = work.dir / small.name
    existing.write_text("precious")
    refused("already exists", small)
    assert existing.read_text() == "precious"


def test_record_size():
    k32 = gaps_module.load_kernel32()
    with gaps_module.open_volume(k32, DRIVE) as volume:
        size = gaps_module.get_record_size(k32, volume)
    info = run("fsutil", "fsinfo", "ntfsinfo", DRIVE).stdout
    found = re.search(r"Bytes Per FileRecord Segment\s*:\s*(\d+)", info)
    assert found, info
    assert size == int(found[1])


def test_failed_verification_deletes_the_copy(work, make_sources, run_in_process, monkeypatch):
    gap, start, _ = work.make_gap()
    source, = make_sources(source=5 * CLUSTER)
    real = gaps_module.hash_from_disk

    def corrupt_then_hash(k32, path, size):
        with path.open("r+b") as file:
            byte = file.read(1)
            file.seek(0)
            file.write(bytes([byte[0] ^ 1]))
        return real(k32, path, size)

    monkeypatch.setattr(gaps_module, "hash_from_disk", corrupt_then_hash)
    code, _, errors = run_in_process(
        "copy", gap, source, "--to", work.dir, "--side", "left", "--verify",
        terminal=False,
    )
    assert code == 1
    destination = work.dir / source.name
    assert f"error: VERIFICATION FAILED for {source}\n" in errors
    assert f"read back from clusters {start}-{start + 4} does not match" in errors
    assert f"The bad copy {destination} was deleted.\n" in errors
    assert not destination.exists()


def test_failed_verification_when_the_copy_is_unreadable(
    work, make_sources, run_in_process, monkeypatch,
):
    gap, start, _ = work.make_gap()
    source, = make_sources(source=5 * CLUSTER)

    def fail_to_read(k32, path, size):
        raise ctypes.WinError(23)  # ERROR_CRC

    monkeypatch.setattr(gaps_module, "hash_from_disk", fail_to_read)
    code, _, errors = run_in_process(
        "copy", gap, source, "--to", work.dir, "--side", "left", "--verify",
        terminal=False,
    )
    assert code == 1
    assert f"error: VERIFICATION FAILED for {source}\n" in errors
    assert f"could not be read back from clusters {start}-{start + 4}: [WinError 23]" in errors
    assert not (work.dir / source.name).exists()


def test_failed_verification_when_the_copy_cannot_be_deleted(
    work, make_sources, run_in_process, monkeypatch,
):
    gap, _, _ = work.make_gap()
    source, = make_sources(source=5 * CLUSTER)
    destination = work.dir / source.name
    opened = []

    def keep_open(k32, path, size):
        opened.append(path.open("rb"))  # Windows does not delete it while it is open
        return "wrong"

    monkeypatch.setattr(gaps_module, "hash_from_disk", keep_open)
    try:
        code, _, errors = run_in_process(
            "copy", gap, source, "--to", work.dir, "--side", "left", "--verify",
            terminal=False,
        )
    finally:
        for file in opened:
            file.close()
    assert code == 1
    assert f"error: VERIFICATION FAILED for {source}\n" in errors
    assert f"DO NOT USE the bad copy {destination}, which could not be deleted" in errors
    assert "was deleted" not in errors
    assert "incomplete" not in errors
    assert destination.exists()


def test_copy_progress(work, make_sources, run_in_process, monkeypatch):
    gap, start, _ = work.make_gap(5000)
    source, = make_sources(source=5000 * CLUSTER)
    monkeypatch.setattr(gaps_module, "PROGRESS_INTERVAL", 0)
    code, output, errors = run_in_process(
        "copy", gap, source, "--to", work.dir, "--side", "left", "--verify",
        terminal=True,
    )
    assert code == 0, errors
    assert re.search(r"\rcopying  20%  4\.00 MiB of 19\.53 MiB  \S+ \S+/s  0:00:\d\d left", errors)
    assert "\rcopying 100%" in errors
    assert "\rwaiting for the disk" in errors
    assert "\rverifying 100%" in errors
    assert re.search(r"\r +\r$", errors)
    assert "%" not in output
    assert_at(work.assert_copied(source), start, 5000)


def test_fill_progress(work, make_source_folder, run_in_process, monkeypatch):
    work.make_gaps(5000)
    source = make_source_folder({
        "large.bin": 5000 * CLUSTER, "small.bin": 3 * CLUSTER, "tiny.txt": 20,
    })
    monkeypatch.setattr(gaps_module, "PROGRESS_INTERVAL", 0)
    code, output, errors = run_in_process(
        "fill", source, "--to", work.dir, "--verify", terminal=True,
    )
    assert code == 0, errors
    for text in "listing the files...", "planning where the files go...":
        assert f"\r{text}" in errors
    assert re.search(r"\rcreating files and folders \d of 4", errors)
    # About half of the work is to copy, and the other half to verify.
    for label, percent in ("copying", r"[45]\d"), ("verifying", r"9\d"):
        assert re.search(
            rf"\r{label} 100%  \S+ \S+/s  0:00:00 left  "
            rf"\(all files: {percent}%, 0:00:\d\d left\)", errors), errors
    assert re.search(r"\r +\r$", errors)
    # The tiny file is copied first, as it does not go into a gap, and then the largest one.
    copied = re.findall(r"^\[(\d of 3), \d+%.*\] copying .*?([^\\]+) \(", output, re.MULTILINE)
    assert copied == [("1 of 3", "tiny.txt"), ("2 of 3", "large.bin"), ("3 of 3", "small.bin")]
    assert gaps_module.Progress.overall is None


def test_move_progress(work, run_in_process, monkeypatch):
    gap, start, _ = work.make_gap(10000)
    path = work.write("large.bin", 10000)
    monkeypatch.setattr(gaps_module, "PROGRESS_INTERVAL", 0)
    code, output, errors = run_in_process(
        "move", gap, path, "--side", "left", terminal=True,
    )
    assert code == 0, errors
    assert re.search(r"\rmoving  40%  16\.00 MiB of 39\.06 MiB  \S+ \S+/s  0:00:\d\d left", errors)
    assert "\rmoving 100%" in errors
    assert re.search(r"\r +\r$", errors)
    assert "%" not in output
    assert_at(path, start, 10000)


@pytest.mark.parametrize("command", ["move", "copy"])
def test_progress_of_several_files(
    work, make_sources, run_in_process, monkeypatch, command,
):
    gap, start, _ = work.make_gap(600)
    if command == "move":
        files = [work.write("large.bin", 500), work.write("small.bin", 3)]
        args = files
    else:
        files = make_sources(large=500 * CLUSTER, small=3 * CLUSTER)
        args = [*files, "--to", work.dir]
    monkeypatch.setattr(gaps_module, "PROGRESS_INTERVAL", 0)
    code, output, errors = run_in_process(command, gap, *args, "--side", "left", terminal=True)
    assert code == 0, errors
    assert "\rlisting the files..." in errors
    if command == "move":
        assert "\rreading where the files are 0 of 1" in errors
    verb = {"move": "moving", "copy": "copying"}[command]
    assert re.search(
        rf"\r{verb} 100%  \S+ \S+/s  0:00:00 left  \(all files: 49%, 0:00:\d\d left\)",
        errors), errors
    assert re.search(r"\r +\r$", errors)
    assert f"[1 of 2, 0%] {verb} {files[0]} (" in output
    assert re.search(rf"^\[2 of 2, 74%, 0:00:\d\d left\] {verb} ", output, re.MULTILINE), output
    paths = files if command == "move" else [work.assert_copied(file) for file in files]
    assert_at(paths[0], start, 500)
    assert_at(paths[1], start + 500, 3)


def test_slide_progress(work, run_in_process, monkeypatch):
    gap, _, end = work.make_gap()
    monkeypatch.setattr(gaps_module, "PROGRESS_INTERVAL", 0)
    code, _, errors = run_in_process("slide", gap, "--to", "right", terminal=True)
    assert code == 0, errors
    assert "\rlooking up the file next to the gap..." in errors
    assert "\rmoving 100%" in errors
    assert "all files" not in errors
    assert re.search(r"\r +\r$", errors)
    assert_at(work.dir / "left \u0416.bin", end - 50, 50)


def test_list_progress(work, run_in_process, monkeypatch):
    gap, _, _ = work.make_gap()
    monkeypatch.setattr(gaps_module, "PROGRESS_INTERVAL", 0)
    monkeypatch.setattr(gaps_module, "LOOKUP_CLUSTERS_PER_CALL", 1)
    code, output, errors = run_in_process(DRIVE, "--min-size", "800K", terminal=True)
    assert code == 0, errors
    assert re.search(r"\rlooking up clusters 1 of \d+  \d+:\d\d:\d\d left", errors), errors
    assert re.search(r"\r +\r$", errors)
    # Looking up one cluster at a time still finds the files.
    assert gap in output
    assert str(work.dir / "right.bin") in output


def test_new_file_overlapping_its_target(work):
    # Windows may allocate a new file inside the gap but at the wrong spot.
    gap, start, _ = work.make_gap()
    path = work.write("new.bin", 100)
    move(gap, path, "--side", "left")
    k32 = gaps_module.load_kernel32()
    for target in (start + 7, start + 100, start + 60, start):
        with gaps_module.open_volume(k32, DRIVE) as volume:
            gaps_module.place_new_file(k32, volume, path, 100, target)
        assert_at(path, target, 100)


def test_new_file_when_there_is_hardly_any_free_space(work, monkeypatch):
    # The same, but with few other clusters to put the parts in that are in the way
    gap, start, _ = work.make_gap()
    path = work.write("new.bin", 100)
    move(gap, path, "--side", "left")
    k32 = gaps_module.load_kernel32()
    with gaps_module.open_volume(k32, DRIVE) as volume:
        # Swap its halves, so that no cluster is free where it should go.
        with gaps_module.open_file(k32, path) as handle:
            for vcn, lcn in (0, start + 150), (50, start), (0, start + 50):
                list(gaps_module.move_clusters(k32, volume, handle, vcn, lcn, 50))
        assert [extent[1] for extent in fsutil_extents(path)] == [start + 50, start]
        # Of the clusters that are free at the time, only show those in a small area.
        real = gaps_module.scan_volume

        def scan_small_area(k32, volume):
            free, total = real(k32, volume)
            parts = [(max(lcn, start), min(lcn + count, start + 120)) for lcn, count in free]
            return [(first, end - first) for first, end in parts if first < end], total

        monkeypatch.setattr(gaps_module, "scan_volume", scan_small_area)
        gaps_module.place_new_file(k32, volume, path, 100, start)
        assert_at(path, start, 100)
        gaps_module.place_new_file(k32, volume, path, 100, start + 7)
        assert_at(path, start + 7, 100)


def test_refuses_file_compressed_by_windows():
    # Windows does not offer this compression on the virtual disk, so use a
    # temporary file on the system drive and --dry-run to change nothing.
    system = os.environ["SystemDrive"]
    with tempfile.TemporaryDirectory(dir=f"{system}\\Windows\\Temp") as folder:
        packed = Path(folder) / "packed.exe"
        packed.write_bytes(b"abcd" * CLUSTER * 16)
        result = run("compact", "/c", "/exe:xpress4k", str(packed))
        assert result.returncode == 0, result.stdout + result.stderr
        # Last, because the system may change the gap at any time.
        listing = gaps(system, "--no-files", "--csv", "--top", 1)
        gap = next(csv.DictReader(io.StringIO(listing.stdout)))["id"]
        assert_refused(
            "compressed or sparse", gap, packed, "--side", "left", "--dry-run",
        )
