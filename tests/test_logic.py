"""Tests the parts of gaps.py that do not call Windows, so they run anywhere."""

import argparse
import csv
import io
import random
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import gaps


def bitmap(bits):
    """Turn a drawing such as "##..####" into a bitmap; # is a cluster in use."""
    bits = bits.ljust(-(-len(bits) // 8) * 8, ".")  # padding bits look free
    return bytes(
        sum(1 << i for i, bit in enumerate(bits[start:start + 8]) if bit == "#")
        for start in range(0, len(bits), 8)
    )


def find_gaps(*drawings):
    """Find the gaps in a volume whose bitmap is read in the given pieces."""
    pieces = []
    lcn = 0
    for drawing in drawings:
        pieces.append((lcn, len(drawing), bitmap(drawing)))
        lcn += len(drawing)
    return list(gaps.find_gaps(pieces))


@pytest.mark.parametrize(("drawings", "expected"), [
    ([], []),
    (["########"], []),
    (["........"], [(0, 8)]),
    # The first cluster is the least significant bit.
    ([".#######"], [(0, 1)]),
    (["#######."], [(7, 1)]),
    (["#.#..#.#"], [(1, 1), (3, 2), (6, 1)]),
    # Across bytes, with and without whole free bytes in between
    (["######..", "..######"], [(6, 4)]),
    (["######....######"], [(6, 4)]),
    (["#######.................#######"], [(7, 17)]),
    # Across pieces, and separate gaps on both sides of a border
    (["########........", "........########"], [(8, 16)]),
    (["#######.", "........", ".#######"], [(7, 10)]),
    (["......##", "##......"], [(0, 6), (10, 6)]),
    (["........", "########", "........"], [(0, 8), (16, 8)]),
    # The bits after the last cluster are not free space.
    (["###"], []),
    (["########", "#.."], [(9, 2)]),
    (["..........."], [(0, 11)]),
])
def test_find_gaps(drawings, expected):
    assert find_gaps(*drawings) == expected


def test_find_gaps_in_random_bitmaps():
    rng = random.Random(0)
    for _ in range(500):
        # Long runs, so that there are completely free and used bytes too
        drawing = "".join(
            rng.choice("#.") * rng.randint(1, 30) for _ in range(rng.randint(1, 20))
        )
        # Pieces start at whole bytes.
        cut = rng.randrange(0, len(drawing), 8)
        expected = [(m.start(), len(m.group())) for m in re.finditer(r"\.+", drawing)]
        assert find_gaps(drawing[:cut], drawing[cut:]) == expected, (drawing, cut)


def test_take_space():
    gap = (100, 50)
    target, rest = gaps.take_space(gap, 20, "left")
    assert (target, rest) == (100, (120, 30))
    assert gaps.take_space(rest, 30, "left") == (120, (150, 0))

    target, rest = gaps.take_space(gap, 20, "right")
    assert (target, rest) == (130, (100, 30))
    assert gaps.take_space(rest, 30, "right") == (100, (100, 0))


def test_is_at():
    assert gaps.is_at([(0, 500, 10)], 500)
    assert not gaps.is_at([(0, 500, 10)], 501)
    # Windows can list a file in several extents that follow each other.
    assert gaps.is_at([(0, 500, 10), (10, 510, 5)], 500)
    assert not gaps.is_at([(0, 500, 10), (10, 511, 5)], 500)


@pytest.mark.parametrize(("extents", "target", "expected"), [
    # No overlap, so the order does not matter
    ([(0, 500, 10)], 510, [(0, 10)]),
    ([(0, 500, 10)], 490, [(0, 10)]),
    ([(0, 500, 10), (10, 300, 5)], 600, [(0, 10), (10, 5)]),
    # To the right, from the end; to the left, from the start
    ([(0, 500, 10)], 504, [(8, 2), (4, 4), (0, 4)]),
    ([(0, 500, 10)], 496, [(0, 4), (4, 4), (8, 2)]),
    # In one piece, but listed as several extents
    ([(0, 500, 3), (3, 503, 7)], 505, [(5, 5), (0, 5)]),
    ([(0, 500, 10)], 500, []),
])
def test_order_moves(extents, target, expected):
    assert list(gaps.order_moves(extents, target)) == expected


@pytest.mark.parametrize("side", ["left", "right"])
def test_order_moves_only_uses_free_clusters(side):
    for size in range(1, 30):
        for count in range(1, 30):
            gap = (100, count)
            start = 100 - size if side == "right" else 100 + count
            extents = [(0, start, size)]
            target = gaps.slide_target(extents, gap, side)
            disk = {start + vcn: vcn for vcn in range(size)}
            for vcn, length in gaps.order_moves(extents, target):
                assert not any(target + vcn + i in disk for i in range(length))
                for i in range(length):
                    assert disk.pop(start + vcn + i) == vcn + i
                    disk[target + vcn + i] = vcn + i
            assert disk == {target + vcn: vcn for vcn in range(size)}


def test_slide_target():
    gap = (100, 50)
    # Smaller and larger than the gap
    assert gaps.slide_target([(0, 80, 20)], gap, "right") == 130
    assert gaps.slide_target([(0, 150, 20)], gap, "left") == 100
    assert gaps.slide_target([(0, 20, 80)], gap, "right") == 70
    assert gaps.slide_target([(0, 150, 80)], gap, "left") == 100
    # In several pieces, of which any can be next to the gap
    assert gaps.slide_target([(0, 90, 10), (10, 500, 40)], gap, "right") == 100
    with pytest.raises(gaps.Failure, match="several pieces and larger"):
        gaps.slide_target([(0, 90, 10), (10, 500, 41)], gap, "right")
    for side in ("left", "right"):
        with pytest.raises(gaps.Failure, match="has changed"):
            gaps.slide_target([(0, 500, 10)], gap, side)


def plan_fill(spaces, sizes):
    """Plan for gaps of these sizes, check the plan and return the sizes in each gap."""
    found = []
    start = 10
    for space in spaces:
        found.append((start, space))
        start += space + 1
    targets = gaps.plan_fill(found, sizes)
    if targets is None:
        return None
    contents = []
    placed = 0
    for start, space in found:
        files = sorted(
            (target, size) for target, size in zip(targets, sizes, strict=True)
            if target is not None and start <= target < start + space
        )
        # They follow each other without space in between, from the start of the gap.
        for target, size in files:
            assert target == start
            start += size
        contents.append([size for _, size in files])
        assert sum(contents[-1]) <= space
        placed += len(files)
    assert placed == sum(size > 0 for size in sizes)
    assert all((target is None) == (not size) for target, size in zip(targets, sizes, strict=True))
    used = [(sum(content), space) for content, space in zip(contents, spaces, strict=True)]
    assert gaps.count_filled(found, sizes, targets) == (
        sum(size > 0 for size, _ in used), sum(size == space for size, space in used))
    return contents


@pytest.mark.parametrize(("spaces", "sizes", "expected"), [
    ([], [], []),
    ([5], [], [[]]),
    ([5], [0, 0], [[]]),
    # One file for a gap, several files for a gap
    ([100, 7, 9], [9, 7], [[], [7], [9]]),
    ([100, 7, 9], [4, 9, 3], [[], [4, 3], [9]]),
    ([100, 10], [5, 2, 2, 1], [[], [5, 2, 2, 1]]),
    # Not the largest file that fits, if others fill the gap
    ([100, 10], [9, 6, 4], [[9], [6, 4]]),
    # As many gaps as possible, so the small ones
    ([12, 4, 4, 4], [4, 4, 4], [[], [4], [4], [4]]),
    # What fills no gap goes where it leaves the least space.
    ([100, 20, 12], [11], [[], [], [11]]),
    # Filling the gap of 100 with 70 + 30 would leave no space for the file of 90.
    ([100, 73], [90, 70, 30], None),
    ([100, 73, 31], [90, 70, 30], [[90], [70], [30]]),
    # Files that were listed together stay together.
    ([8, 8], [3, 5, 5, 3], [[3, 5], [5, 3]]),
    ([6], [1, 3, 2], [[1, 3, 2]]),
    # Does not fit in one piece, or not at all
    ([5, 5], [6], None),
    ([5, 5], [4, 4, 2], None),
    ([], [1], None),
])
def test_plan_fill(spaces, sizes, expected):
    assert plan_fill(spaces, sizes) == expected


def test_plan_fill_finds_what_is_possible():
    # The gaps are cut into files, so all of them can be filled.
    rng = random.Random(0)
    full = total = 0
    for _ in range(300):
        spaces = [rng.randint(1, 60) for _ in range(rng.randint(1, 30))]
        sizes = []
        for space in spaces:
            while space:
                sizes.append(rng.randint(1, space))
                space -= sizes[-1]
        rng.shuffle(sizes)
        contents = plan_fill(spaces, sizes)
        # It is not always found, as that could take forever.
        if contents:
            full += len(spaces)
        total += len(spaces)
    assert full > total * 0.9


def test_plan_fill_of_large_gaps():
    # Many files in one gap, more than Python could handle with a recursive function
    rng = random.Random(0)
    sizes = [rng.randint(1, 50) for _ in range(50_000)]
    contents = plan_fill([10_000_000, 1_000_000, *range(1, 500)], sizes)
    assert contents
    assert [sum(content) for content in contents[1:]] == [1_000_000, *range(1, 500)]


def test_find_exact_fill_gives_up():
    # There is no solution, and far too many combinations to try them all.
    sizes = list(range(2, 2000, 2))
    counts = dict.fromkeys(sizes, 3)
    assert gaps.find_exact_fill(100_001, sizes, counts, float("inf")) is None
    assert counts == dict.fromkeys(sizes, 3)


def test_join_runs():
    assert gaps.join_runs([]) == []
    assert gaps.join_runs([(20, 5), (0, 3), (3, 4), (25, 1)]) == [(0, 7), (20, 6)]


@pytest.mark.parametrize(("extents", "expected"), [
    ([], [(100, 10)]),
    ([(0, 50, 50), (50, 110, 5)], [(100, 10)]),
    ([(0, 95, 7), (7, 104, 2), (9, 108, 9)], [(102, 2), (106, 2)]),
    ([(0, 104, 2), (2, 100, 1)], [(101, 3), (106, 4)]),
    ([(0, 90, 30)], []),
    ([(0, 105, 5), (5, 100, 5)], []),
])
def test_free_parts(extents, expected):
    assert gaps.free_parts(100, 10, extents) == expected


def test_parse_fill_args(capsys):
    args = gaps.parse_fill_args(["a", "b", "--to", "c"])
    assert args.files == [Path("a"), Path("b")]
    assert (args.to, args.verify, args.dry_run) == (Path("c"), False, False)
    with pytest.raises(SystemExit):
        gaps.parse_fill_args(["a"])
    assert "--to" in capsys.readouterr().err


def test_parse_slide_args(capsys):
    args = gaps.parse_slide_args(["C-1A2B-5K", "--to", "left"])
    assert (args.gap, args.side, args.dry_run) == (("C:", (59699, 200)), "left", False)
    with pytest.raises(SystemExit):
        gaps.parse_slide_args(["C-1A2B-5K"])
    assert "--to" in capsys.readouterr().err


def test_check_fit():
    gaps.check_fit("C:", (100, 50), 50, 4096)
    with pytest.raises(gaps.Failure, match=r"need 204\.00 KiB, .* has only 200\.00 KiB"):
        gaps.check_fit("C:", (100, 50), 51, 4096)


@pytest.mark.parametrize(("name", "expected"), [
    (r"\dir\a.txt::$DATA", r"C:\dir\a.txt"),
    (r"\dir\a.txt:stream:$DATA", r"C:\dir\a.txt:stream:$DATA"),
    (r"\dir\a.exe:WofCompressedData:$DATA", r"C:\dir\a.exe"),
    (r"\dir:$I30:$INDEX_ALLOCATION", r"C:\dir"),
    ("no leading backslash", "no leading backslash"),
])
def test_clean_stream_name(name, expected):
    assert gaps.clean_stream_name("C:", name) == expected


@pytest.mark.parametrize(("gap", "text"), [
    ((0, 1), "C-0-1"),
    ((35, 36), "C-Z-10"),
    ((59699, 200), "C-1A2B-5K"),
    ((2**40, 2**32), "C-E13WU1OG-1Z141Z4"),
])
def test_gap_id(gap, text):
    assert gaps.format_gap_id("C:", gap) == text
    assert gaps.parse_gap_id(text) == ("C:", gap)
    assert gaps.parse_gap_id(text.lower()) == ("C:", gap)


@pytest.mark.parametrize("text", ["C", "C-1", "C-1-", "C:-1-2", "1-1-2", "C-1-2-3", "C-1_0-2"])
def test_invalid_gap_id(text):
    with pytest.raises(argparse.ArgumentTypeError, match="not a gap ID"):
        gaps.parse_gap_id(text)


@pytest.mark.parametrize("text", ["C", "c", "C:", "c:\\", "C:/"])
def test_parse_drive(text):
    assert gaps.parse_drive(text) == "C:"


@pytest.mark.parametrize("text", ["", "CC", "1:", "C:\\dir", "\\\\server\\share"])
def test_invalid_drive(text):
    with pytest.raises(argparse.ArgumentTypeError, match="not a drive letter"):
        gaps.parse_drive(text)


@pytest.mark.parametrize(("text", "expected"), [
    ("0", 0),
    ("512", 512),
    ("512B", 512),
    ("64K", 64 * 1024),
    ("64kb", 64 * 1024),
    ("1.5 MiB", 3 * 512 * 1024),
    ("1G", 1024**3),
    ("2T", 2 * 1024**4),
])
def test_parse_size(text, expected):
    assert gaps.parse_size(text) == expected


@pytest.mark.parametrize("text", ["", "K", "-1", "1X", "1KK", "1.", "\u0661"])
def test_invalid_size(text):
    with pytest.raises(argparse.ArgumentTypeError, match="not a size"):
        gaps.parse_size(text)


def test_parse_count():
    assert gaps.parse_count("10") == 10
    for text in ("", "0", "-1", "1.5", "\u0661"):
        with pytest.raises(argparse.ArgumentTypeError, match="not a positive whole number"):
            gaps.parse_count(text)


@pytest.mark.parametrize(("size", "expected"), [
    (0, "0 B"),
    (1023, "1023 B"),
    (1024, "1.00 KiB"),
    (1536, "1.50 KiB"),
    (1024**2, "1.00 MiB"),
    (1024**5, "1.00 PiB"),
    (1024**6, "1024.00 PiB"),  # there is no larger unit
])
def test_format_size(size, expected):
    assert gaps.format_size(size) == expected


GAPS = [(59699, 200), (0, 1)]
NEIGHBOURS = [(r'C:\a, "b".txt', "C:\\\u0416.txt"), ("(start of volume)", "(unknown)")]


def test_print_csv(capsys):
    gaps.print_csv("C:", GAPS, NEIGHBOURS, 4096)
    assert list(csv.reader(io.StringIO(capsys.readouterr().out))) == [
        ["id", "start_cluster", "clusters", "size_bytes", "left_file", "right_file"],
        ["C-1A2B-5K", "59699", "200", "819200", *NEIGHBOURS[0]],
        ["C-0-1", "0", "1", "4096", *NEIGHBOURS[1]],
    ]
    gaps.print_csv("C:", GAPS[:1], None, 4096)
    assert capsys.readouterr().out.endswith("\nC-1A2B-5K,59699,200,819200,,\n")


def test_print_table(capsys):
    gaps.print_table("C:", GAPS, NEIGHBOURS, 4096)
    lines = capsys.readouterr().out.splitlines()
    assert [line.split() for line in lines[1::3]] == [
        ["C-1A2B-5K", "59699", "200", "800.00", "KiB"], ["C-0-1", "0", "1", "4.00", "KiB"],
    ]
    assert len({len(line) for line in (lines[0], *lines[1::3])}) == 1, "not aligned"
    assert lines[2:4] == [f"    left:  {NEIGHBOURS[0][0]}", f"    right: {NEIGHBOURS[0][1]}"]
    gaps.print_table("C:", GAPS, None, 4096)
    assert len(capsys.readouterr().out.splitlines()) == 3


@pytest.fixture
def clock(monkeypatch):
    """A clock for gaps.py that only advances when a test changes its time."""
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(gaps, "time", SimpleNamespace(monotonic=lambda: clock.now))
    return clock


@pytest.fixture
def set_terminal(monkeypatch):
    """Return a function that sets the width of the terminal, or None for no terminal."""
    def set_width(columns):
        monkeypatch.setattr(sys.stderr, "isatty", lambda: columns is not None)
        if columns:
            monkeypatch.setenv("COLUMNS", str(columns))

    return set_width


def test_progress(capsys, clock, set_terminal):
    set_terminal(200)
    mib = 1024**2
    with gaps.Progress("copying", 7300 * mib) as progress:
        clock.now += gaps.PROGRESS_INTERVAL / 2
        progress.update(mib)
        assert capsys.readouterr().err == ""  # too early
        clock.now = 110
        progress.update(10 * mib)
        line = "\rcopying   0%  10.00 MiB of 7.13 GiB  1.00 MiB/s  2:01:30 left"
        assert capsys.readouterr().err == line
        progress.show("done")
        assert capsys.readouterr().err == "\rdone".ljust(len(line))
    assert capsys.readouterr().err == "\r" + " " * (len(line) - 1) + "\r"


def test_progress_does_not_wrap(capsys, clock, set_terminal):
    set_terminal(20)
    with gaps.Progress("copying", 100) as progress:
        clock.now += 1
        progress.update(50)
        assert capsys.readouterr().err == "\rcopying  50%  50 B "


def test_progress_can_be_hidden(capsys, clock, set_terminal):
    set_terminal(80)
    with gaps.Progress("creating files", 400) as progress:
        progress.count(1)
        progress.hide()
        assert capsys.readouterr().err == ""  # nothing to hide yet
        clock.now += 1
        progress.count(12)
        line = "\rcreating files 12 of 400"
        assert capsys.readouterr().err == line
        progress.hide()
        assert capsys.readouterr().err == "\r" + " " * (len(line) - 1) + "\r"
    assert capsys.readouterr().err == ""


def test_progress_with_estimate(capsys, clock, set_terminal):
    set_terminal(80)
    with gaps.Progress("looking up clusters", 400) as progress:
        clock.now += 30
        progress.count(100, estimate=True)
        assert capsys.readouterr().err == "\rlooking up clusters 100 of 400  0:01:30 left"


def test_status(capsys, set_terminal):
    set_terminal(80)
    with gaps.status("planning"):
        assert capsys.readouterr().err == "\rplanning..."
    assert capsys.readouterr().err == "\r           \r"


def test_overall_progress(capsys, clock, set_terminal, monkeypatch):
    set_terminal(80)
    mib = 1024**2
    monkeypatch.setattr(gaps, "WORK_PER_FILE", mib)
    # Each is gone through twice, so this is 2 * 49 + 1 and 2 * 0 + 1 MiB of work.
    with gaps.overall_progress([49 * mib, 0], 2):
        overall = gaps.Progress.overall
        assert overall
        clock.now += 1000  # what happens before the first file does not count
        assert gaps.start_file() == "[1 of 2, 0%] "
        with gaps.Progress("reserving space", 49 * mib) as progress:
            clock.now += 1
            progress.update(49 * mib)
        assert "(all files: 0%)" in capsys.readouterr().err
        with gaps.Progress("copying", 49 * mib, counted=True) as progress:
            clock.now += 4
            progress.update(20 * mib)
            assert capsys.readouterr().err == (
                "\rcopying  40%  5.00 MiB/s  0:00:05 left  (all files: 20%, 0:00:20 left)")
        with gaps.Progress("verifying", 49 * mib, counted=True) as progress:
            clock.now += 5
            progress.update(mib)
        assert "verifying   2%" in (line := capsys.readouterr().err)
        assert "(all files: 50%, 0:00:10 left)" in line
        clock.now += 89
        gaps.finish_file(49 * mib)
        clock.now += 1000  # nor what happens between files
        assert gaps.start_file() == "[2 of 2, 99%, 0:00:01 left] "
        gaps.finish_file(0)
        assert overall.describe() == "100%, 0:00:00 left"
    assert gaps.Progress.overall is None


def test_no_overall_progress_for_a_single_file(capsys, clock, set_terminal):
    set_terminal(80)
    with gaps.overall_progress([100], 1):
        assert gaps.start_file() == ""
        with gaps.Progress("copying", 100, counted=True) as progress:
            clock.now += 1
            progress.update(50)
        assert "50 B of 100 B" in (line := capsys.readouterr().err)
        assert "all files" not in line
        gaps.finish_file(100)


def test_overall_progress_when_a_file_grows(clock):
    overall = gaps.Overall([10], 1)
    overall.start_file()
    clock.now += 1
    assert overall.describe(10**9) == "100%, 0:00:00 left"


@pytest.mark.parametrize(("seconds", "expected"), [
    (0, "0:00:00"), (59.9, "0:00:59"), (3661, "1:01:01"), (360_000, "100:00:00"),
])
def test_format_duration(seconds, expected):
    assert gaps.format_duration(seconds) == expected


@pytest.mark.parametrize("columns", [None, 80])
def test_progress_shows_nothing(capsys, clock, set_terminal, columns):
    """Without a terminal, or if the work is done right away."""
    set_terminal(columns)
    with gaps.Progress("copying", 100) as progress:
        if columns is None:
            clock.now += 1
        progress.update(50)
    assert capsys.readouterr().err == ""


def test_describe_failed_verification():
    error = gaps.VerificationError("What was read back does not match.")
    assert gaps.describe_failed_verification("D:\\a", "C:\\b\\a", error) == (
        "VERIFICATION FAILED for D:\\a\n"
        "What was read back does not match.\n"
        "The bad copy C:\\b\\a was deleted.\n"
        "Files after it were not copied.")
    error.delete_error = OSError("in use")
    text = gaps.describe_failed_verification("D:\\a", "C:\\b\\a", error)
    assert "DO NOT USE the bad copy C:\\b\\a, which could not be deleted: in use\n" in text
    assert "was deleted" not in text


def test_refuses_other_systems(capsys, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert gaps.main(["C:"]) == 1
    assert "only works on Windows" in capsys.readouterr().err
