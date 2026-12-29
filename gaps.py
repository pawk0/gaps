#!/usr/bin/env python3
"""List the free-space gaps on a Windows volume and move files into them.

    gaps.py C:                                      list the gaps
    gaps.py move C-1A2B D.iso --side left           move a file into a gap

Uses the Windows defragmentation API: gaps come from the volume's cluster
allocation bitmap, and files are moved by the file system itself, which refuses
to overwrite clusters that are in use and keeps file contents intact throughout.
Requires Windows and an elevated (Administrator) prompt; needs nothing outside
the standard library.

Locations are cluster numbers (LCNs) within the volume, not within the physical
disk. On a volume that is in use, the list is a snapshot that may already be
slightly out of date when it is printed.
"""

import argparse
import csv
import ctypes
import errno
import os
import re
import stat
import struct
import sys
from contextlib import contextmanager
from ctypes import wintypes

GENERIC_READ = 0x80000000
FILE_READ_ATTRIBUTES = 0x80
SYNCHRONIZE = 0x100000
FILE_SHARE_ALL = 0x1 | 0x2 | 0x4  # read, write, delete
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000  # needed to open directories
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

FSCTL_GET_VOLUME_BITMAP = 0x0009006F
FSCTL_GET_RETRIEVAL_POINTERS = 0x00090073
FSCTL_MOVE_FILE = 0x00090074
FSCTL_LOOKUP_STREAM_FROM_CLUSTER = 0x000901FC

ERROR_ACCESS_DENIED = 5
ERROR_HANDLE_EOF = 38
ERROR_INSUFFICIENT_BUFFER = 122
ERROR_MORE_DATA = 234

# VOLUME_BITMAP_BUFFER header: LARGE_INTEGER StartingLcn, BitmapSize
BITMAP_HEADER = struct.Struct("<qq")
BITMAP_CHUNK_BYTES = 1024 * 1024

# RETRIEVAL_POINTERS_BUFFER header: DWORD ExtentCount, LARGE_INTEGER StartingVcn
# followed by extents: LARGE_INTEGER NextVcn, Lcn
EXTENTS_HEADER = struct.Struct("<I4xq")
EXTENT = struct.Struct("<qq")
EXTENTS_PER_CALL = 4096

# LOOKUP_STREAM_FROM_CLUSTER_OUTPUT: DWORD Offset, NumberOfMatches,
# BufferSizeRequired
LOOKUP_HEADER = struct.Struct("<III")
# LOOKUP_STREAM_FROM_CLUSTER_ENTRY: DWORD OffsetToNext, Flags, LARGE_INTEGER
# Reserved, Cluster, followed by the null-terminated UTF-16 name
LOOKUP_ENTRY = struct.Struct("<IIqq")
# Each lookup call is very expensive, so ask about many clusters at once.
LOOKUP_CLUSTERS_PER_CALL = 4096
LOOKUP_BUFFER_BYTES = 4 * 1024 * 1024  # too small means doing the work twice
LOOKUP_BUFFER_LIMIT = 512 * 1024 * 1024

# Files are moved in pieces so that Ctrl+C works during large moves.
MOVE_CHUNK_CLUSTERS = 16384

BASE36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

SIZE_UNITS = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]


class MoveFileData(ctypes.Structure):
    """MOVE_FILE_DATA"""

    _fields_ = [
        ("FileHandle", wintypes.HANDLE),
        ("StartingVcn", ctypes.c_longlong),
        ("StartingLcn", ctypes.c_longlong),
        ("ClusterCount", wintypes.DWORD),
    ]


class Failure(Exception):
    """An error to report to the user without a traceback."""


def load_kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    k32.DeviceIoControl.restype = wintypes.BOOL
    k32.GetDiskFreeSpaceW.argtypes = (
        [wintypes.LPCWSTR] + [ctypes.POINTER(wintypes.DWORD)] * 4
    )
    k32.GetDiskFreeSpaceW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def get_cluster_size(k32, drive):
    """Return the cluster size in bytes of a drive such as "C:"."""
    sectors, sector_size, free, total = (wintypes.DWORD() for _ in range(4))
    if not k32.GetDiskFreeSpaceW(
        drive + "\\", ctypes.byref(sectors), ctypes.byref(sector_size),
        ctypes.byref(free), ctypes.byref(total),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    return sectors.value * sector_size.value


@contextmanager
def open_handle(k32, path, access, flags=0):
    handle = k32.CreateFileW(
        path, access, FILE_SHARE_ALL, None, OPEN_EXISTING, flags, None,
    )
    if handle == INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle
    finally:
        k32.CloseHandle(handle)


def open_volume(k32, drive):
    return open_handle(k32, "\\\\.\\" + drive, GENERIC_READ)


def long_path(path):
    """Allow an absolute path to be longer than 260 characters."""
    return path if path.startswith("\\\\") else "\\\\?\\" + path


def open_file(k32, path):
    # Asking for attribute access only means files in use can be opened too.
    return open_handle(
        k32, long_path(path), FILE_READ_ATTRIBUTES | SYNCHRONIZE, FILE_FLAG_BACKUP_SEMANTICS,
    )


def device_control(k32, handle, code, data, out=None):
    """Call DeviceIoControl; return (error code or 0, bytes returned)."""
    returned = wintypes.DWORD()
    ok = k32.DeviceIoControl(
        handle, code, ctypes.byref(data), ctypes.sizeof(data),
        out, len(out) if out is not None else 0, ctypes.byref(returned), None,
    )
    return (0 if ok else ctypes.get_last_error()), returned.value


def read_bitmap(k32, volume):
    """Yield (first_lcn, cluster_count, bitmap) pieces covering the volume.

    Bits are least significant first; a set bit means the cluster is in use.
    """
    out = ctypes.create_string_buffer(BITMAP_HEADER.size + BITMAP_CHUNK_BYTES)
    lcn = 0
    while True:
        error, returned = device_control(
            k32, volume, FSCTL_GET_VOLUME_BITMAP, ctypes.c_longlong(lcn), out,
        )
        if error not in (0, ERROR_MORE_DATA):
            raise ctypes.WinError(error)

        # BitmapSize counts clusters from first_lcn to the end of the volume,
        # even if the buffer was too small to describe them all.
        first_lcn, remaining = BITMAP_HEADER.unpack_from(out)
        bitmap = out.raw[BITMAP_HEADER.size:returned]
        # The file system may round the requested start down, so drop whatever
        # was already covered by the previous piece.
        bitmap = bitmap[(lcn - first_lcn) // 8:]
        count = min(len(bitmap) * 8, first_lcn + remaining - lcn)
        if count > 0:
            yield lcn, count, bitmap
            lcn += count
        if not error:
            return
        if count <= 0:
            raise OSError("the volume bitmap could not be read completely")


def free_runs_in_byte(value):
    """Return [(bit_offset, length), ...] for the runs of zero bits in a byte."""
    bits = "".join("1" if value >> i & 1 else "0" for i in range(8))
    return [(m.start(), len(m.group())) for m in re.finditer("0+", bits)]


FREE_RUNS = [free_runs_in_byte(value) for value in range(256)]
# Handles fully free stretches in one step and skips fully used ones, which is
# what makes this fast enough for volumes with hundreds of millions of clusters.
NOT_FULL = re.compile(rb"\x00+|[^\x00\xff]")


def find_gaps(pieces):
    """Yield (first_lcn, cluster_count) for each gap, in on-disk order."""
    gap_start = gap_end = 0
    for first_lcn, count, bitmap in pieces:
        limit = first_lcn + count
        for match in NOT_FULL.finditer(bitmap):
            base = first_lcn + match.start() * 8
            value = bitmap[match.start()]
            if value == 0:
                runs = [(0, (match.end() - match.start()) * 8)]
            else:
                runs = FREE_RUNS[value]
            for offset, length in runs:
                start = base + offset
                # Padding bits after the last cluster are not free space.
                end = min(start + length, limit)
                if start >= end:
                    continue
                if start != gap_end:
                    if gap_end > gap_start:
                        yield gap_start, gap_end - gap_start
                    gap_start = start
                gap_end = end
    if gap_end > gap_start:
        yield gap_start, gap_end - gap_start


def scan_volume(k32, volume):
    """Return ([(first_lcn, cluster_count), ...], clusters on the volume)."""
    total = 0

    def pieces():
        nonlocal total
        for piece in read_bitmap(k32, volume):
            total = piece[0] + piece[1]
            yield piece

    gaps = list(find_gaps(pieces()))
    return gaps, total


def clean_stream_name(drive, name):
    """Turn a name such as "\\dir\\a.txt::$DATA" into "C:\\dir\\a.txt"."""
    # WofCompressedData holds the contents of files compressed by Windows itself.
    name = re.sub(
        r"(:(WofCompressedData)?:\$DATA|:\$I30:\$INDEX_ALLOCATION)$", "", name,
    )
    return drive + name if name.startswith("\\") else name


def lookup_files(k32, volume, drive, clusters):
    """Return {cluster: file name} for the clusters whose owner is known."""
    names = {}
    size = LOOKUP_BUFFER_BYTES
    for i in range(0, len(clusters), LOOKUP_CLUSTERS_PER_CALL):
        batch = clusters[i:i + LOOKUP_CLUSTERS_PER_CALL]
        # LOOKUP_STREAM_FROM_CLUSTER_INPUT: DWORD Flags, NumberOfClusters,
        # LARGE_INTEGER Cluster[]
        request = struct.pack(f"<II{len(batch)}q", 0, len(batch), *batch)
        data = (ctypes.c_char * len(request)).from_buffer_copy(request)
        while True:
            out = ctypes.create_string_buffer(size)
            error, _ = device_control(
                k32, volume, FSCTL_LOOKUP_STREAM_FROM_CLUSTER, data, out,
            )
            if error not in (0, ERROR_MORE_DATA, ERROR_INSUFFICIENT_BUFFER):
                raise ctypes.WinError(error)
            offset, matches, required = LOOKUP_HEADER.unpack_from(out)
            if not error and required <= size:
                break
            if size >= LOOKUP_BUFFER_LIMIT:
                raise OSError("the list of file names is too long")
            size = min(max(size * 2, required), LOOKUP_BUFFER_LIMIT)

        raw = out.raw
        for _ in range(matches):
            step, _, _, cluster = LOOKUP_ENTRY.unpack_from(raw, offset)
            name_start = offset + LOOKUP_ENTRY.size
            name_end = name_start
            while raw[name_end:name_end + 2] not in (b"\0\0", b""):
                name_end += 2
            name = raw[name_start:name_end].decode("utf-16-le", "surrogatepass")
            names.setdefault(cluster, clean_stream_name(drive, name))
            if step == 0:
                break
            offset += step
    return names


def find_neighbours(k32, volume, drive, gaps, total):
    """Return [(left_file, right_file), ...] for the given gaps."""
    wanted = {start - 1 for start, _ in gaps}
    wanted.update(start + count for start, count in gaps)
    names = lookup_files(
        k32, volume, drive, sorted(lcn for lcn in wanted if 0 <= lcn < total),
    )
    names[-1] = "(start of volume)"
    names[total] = "(end of volume)"
    return [
        (names.get(start - 1, "(unknown)"), names.get(start + count, "(unknown)"))
        for start, count in gaps
    ]


def read_extents(k32, handle):
    """Return [(vcn, lcn, cluster_count), ...] for an open file.

    A negative lcn marks a hole without clusters, as in sparse files. Files
    small enough to live inside the MFT have no extents at all.
    """
    out = ctypes.create_string_buffer(
        EXTENTS_HEADER.size + EXTENT.size * EXTENTS_PER_CALL
    )
    extents = []
    vcn = 0
    while True:
        error, _ = device_control(
            k32, handle, FSCTL_GET_RETRIEVAL_POINTERS, ctypes.c_longlong(vcn), out,
        )
        if error == ERROR_HANDLE_EOF:
            return extents
        if error not in (0, ERROR_MORE_DATA):
            raise ctypes.WinError(error)
        extent_count, vcn = EXTENTS_HEADER.unpack_from(out)
        for i in range(extent_count):
            next_vcn, lcn = EXTENT.unpack_from(out, EXTENTS_HEADER.size + i * EXTENT.size)
            extents.append((vcn, lcn, next_vcn - vcn))
            vcn = next_vcn
        if not error:
            return extents
        if extent_count == 0:
            raise OSError("the file's location could not be read completely")


def count_movable_clusters(k32, path):
    """Return the size of a file in clusters, or raise Failure if unsuitable."""
    attributes = os.stat(long_path(path)).st_file_attributes
    with open_file(k32, path) as handle:
        extents = read_extents(k32, handle)
    # These can only be moved in units of 16 clusters, holes included, so they
    # cannot be laid out freely. On a directory the attribute only sets the
    # default for new files.
    special = stat.FILE_ATTRIBUTE_COMPRESSED | stat.FILE_ATTRIBUTE_SPARSE_FILE
    if any(lcn < 0 for _, lcn, _ in extents) or (
        attributes & special and not attributes & stat.FILE_ATTRIBUTE_DIRECTORY
    ):
        raise Failure(f"{path} is compressed or sparse, which is not supported")
    if not extents:
        raise Failure(f"{path} has no clusters of its own to move "
                      "(it is empty or small enough to be stored in the MFT)")
    return sum(count for _, _, count in extents)


def plan_moves(gap, sizes, side):
    """Return the target cluster for each file.

    The first file touches the chosen side of the gap, the next one touches the
    first, and so on.
    """
    start, count = gap
    end = start + count
    targets = []
    for size in sizes:
        if side == "left":
            targets.append(start)
            start += size
        else:
            end -= size
            targets.append(end)
    return targets


def move_file(k32, volume, path, size, target):
    """Move a whole file to consecutive clusters starting at target."""
    with open_file(k32, path) as handle:
        extents = read_extents(k32, handle)
        if any(lcn < 0 for _, lcn, _ in extents) or sum(e[2] for e in extents) != size:
            raise OSError("the file changed in the meantime")
        lcn = target
        for vcn, _, count in extents:
            while count:
                piece = min(count, MOVE_CHUNK_CLUSTERS)
                data = MoveFileData(handle, vcn, lcn, piece)
                error, _ = device_control(k32, volume, FSCTL_MOVE_FILE, data)
                if error:
                    raise ctypes.WinError(error)
                vcn += piece
                lcn += piece
                count -= piece

        lcn = target
        for _, actual, count in read_extents(k32, handle):
            if actual != lcn:
                raise OSError("the file did not end up in one piece in the gap")
            lcn += count


def format_gap_id(drive, start):
    """Return an ID such as "C-1A2B": the drive and first cluster in base 36.

    It stays the same between runs for as long as the gap starts there.
    """
    digits = ""
    while True:
        start, digit = divmod(start, 36)
        digits = BASE36[digit] + digits
        if not start:
            return f"{drive[0]}-{digits}"


def format_size(size):
    value = float(size)
    for unit in SIZE_UNITS:
        if value < 1024 or unit == SIZE_UNITS[-1]:
            return f"{size} B" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024


def parse_drive(text):
    match = re.fullmatch(r"([A-Za-z])(?::[\\/]?)?", text)
    if not match:
        raise argparse.ArgumentTypeError(f"not a drive letter: {text!r}")
    return match.group(1).upper() + ":"


def parse_gap_id(text):
    match = re.fullmatch(r"([A-Za-z])-([0-9A-Za-z]{1,12})", text)
    if not match:
        raise argparse.ArgumentTypeError(f"not a gap ID: {text!r}")
    return match.group(1).upper() + ":", int(match.group(2), 36)


def parse_size(text):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMGT]?)(?:i?B)?", text, re.I | re.A)
    if not match:
        raise argparse.ArgumentTypeError(f"not a size: {text!r} (try 64K, 10M, 1G)")
    return int(float(match.group(1)) * 1024 ** " KMGT".index(match.group(2).upper() or " "))


def parse_count(text):
    if not re.fullmatch(r"\d+", text, re.A) or int(text) < 1:
        raise argparse.ArgumentTypeError(f"not a positive whole number: {text!r}")
    return int(text)


def parse_list_args(argv):
    parser = argparse.ArgumentParser(
        description="List the free-space gaps on a Windows volume, their sizes and "
                    "the files on both sides. Run from an elevated (Administrator) "
                    "prompt.",
        epilog="To move files into a gap, see: %(prog)s move --help",
    )
    parser.add_argument("drive", type=parse_drive, help="drive to inspect, e.g. C:")
    parser.add_argument(
        "-m", "--min-size", type=parse_size, default=0, metavar="SIZE",
        help="ignore gaps smaller than SIZE, e.g. 64K, 10M, 1G",
    )
    parser.add_argument(
        "-s", "--sort", choices=["size", "location"], default="size",
        help="order largest first (default) or by position on the volume",
    )
    parser.add_argument(
        "-n", "--top", type=parse_count, metavar="N",
        help="show only the first N gaps after sorting",
    )
    parser.add_argument(
        "--no-files", action="store_true",
        help="do not look up the files next to each gap, which can be slow",
    )
    parser.add_argument(
        "--csv", action="store_true", help="write CSV with sizes in bytes",
    )
    return parser.parse_args(argv)


def parse_move_args(argv):
    parser = argparse.ArgumentParser(
        prog=f"{os.path.basename(sys.argv[0])} move",
        description="Move files into a gap, against one of its sides. Each file ends "
                    "up in one piece. Only the location on the disk changes, not the "
                    "folder or the contents. Run from an elevated (Administrator) "
                    "prompt.",
    )
    parser.add_argument("gap", type=parse_gap_id, help="gap ID from the list, e.g. C-1A2B")
    parser.add_argument(
        "files", nargs="+", metavar="file",
        help="file or folder index to move; the first one touches the chosen side "
             "and each further one touches the one before it",
    )
    parser.add_argument(
        "-s", "--side", choices=["left", "right"], required=True,
        help="left: next to the file before the gap; right: next to the file after it",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="show what would be moved, but do not move it",
    )
    return parser.parse_args(argv)


def print_csv(drive, gaps, neighbours, cluster_size):
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(
        ["id", "start_cluster", "clusters", "size_bytes", "left_file", "right_file"]
    )
    for i, (start, count) in enumerate(gaps):
        left, right = neighbours[i] if neighbours else ("", "")
        writer.writerow([
            format_gap_id(drive, start), start, count, count * cluster_size, left, right,
        ])


def print_table(drive, gaps, neighbours, cluster_size):
    print(f"{'ID':<10}  {'Start cluster':>15}  {'Clusters':>15}  {'Size':>12}")
    for i, (start, count) in enumerate(gaps):
        print(f"{format_gap_id(drive, start):<10}  {start:>15}  {count:>15}  "
              f"{format_size(count * cluster_size):>12}")
        if neighbours:
            print(f"    left:  {neighbours[i][0]}")
            print(f"    right: {neighbours[i][1]}")


def drive_failure(drive, exc):
    message = f"cannot read {drive} {exc}"
    if getattr(exc, "winerror", None) == ERROR_ACCESS_DENIED:
        message += "\nRun this from an elevated (Administrator) prompt."
    return Failure(message)


def run_list(args):
    drive = args.drive
    neighbours = None
    try:
        k32 = load_kernel32()
        cluster_size = get_cluster_size(k32, drive)
        with open_volume(k32, drive) as volume:
            gaps, total_clusters = scan_volume(k32, volume)
            gaps = [gap for gap in gaps if gap[1] * cluster_size >= args.min_size]
            if args.sort == "size":
                gaps.sort(key=lambda gap: (-gap[1], gap[0]))
            shown = gaps[:args.top]
            if shown and not args.no_files:
                print(f"Looking up the files next to {len(shown)} gaps, this can take "
                      "a while (--no-files skips it)...", file=sys.stderr)
                try:
                    neighbours = find_neighbours(k32, volume, drive, shown, total_clusters)
                except OSError as exc:
                    print(f"warning: cannot look up file names: {exc}", file=sys.stderr)
    except OSError as exc:
        raise drive_failure(drive, exc) from exc

    if args.csv:
        print_csv(drive, shown, neighbours, cluster_size)
        return

    print_table(drive, shown, neighbours, cluster_size)
    total = sum(count for _, count in gaps) * cluster_size
    largest = max((count for _, count in gaps), default=0) * cluster_size
    print()
    print(f"{len(gaps)} gaps ({len(shown)} shown), {format_size(total)} in total, "
          f"largest {format_size(largest)}, cluster size {format_size(cluster_size)}")


def run_move(args):
    drive, gap_start = args.gap
    gap_id = format_gap_id(drive, gap_start)

    paths = [os.path.realpath(path) for path in args.files]
    if len({os.path.normcase(path) for path in paths}) < len(paths):
        raise Failure("the same file is listed more than once")
    for path in paths:
        if os.path.splitdrive(path)[0].upper() != drive:
            raise Failure(f"{path} is not on {drive}, where gap {gap_id} is")

    try:
        k32 = load_kernel32()
        cluster_size = get_cluster_size(k32, drive)
        with open_volume(k32, drive) as volume:
            gaps, _ = scan_volume(k32, volume)
    except OSError as exc:
        raise drive_failure(drive, exc) from exc
    gap = next((gap for gap in gaps if gap[0] == gap_start), None)
    if gap is None:
        raise Failure(f"there is no gap {gap_id} (any more); list the gaps again")

    sizes = []
    for path in paths:
        try:
            sizes.append(count_movable_clusters(k32, path))
        except OSError as exc:
            raise Failure(f"cannot read {path}: {exc}") from exc
    if sum(sizes) > gap[1]:
        raise Failure(f"the files need {format_size(sum(sizes) * cluster_size)}, but gap "
                      f"{gap_id} has only {format_size(gap[1] * cluster_size)}")

    for path, size, target in zip(paths, sizes, plan_moves(gap, sizes, args.side)):
        if not args.dry_run:
            try:
                with open_volume(k32, drive) as volume:
                    move_file(k32, volume, path, size, target)
            except OSError as exc:
                raise Failure(f"cannot move {path}: {exc}\nIts contents are intact, but it "
                              "may have been moved partly. Files after it were not "
                              "moved.") from exc
        print(f"{'would move' if args.dry_run else 'moved'} {path} "
              f"({format_size(size * cluster_size)}) to clusters "
              f"{target}-{target + size - 1}", flush=True)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["move"]:
        run, args = run_move, parse_move_args(argv[1:])
    else:
        run, args = run_list, parse_list_args(argv)
    if sys.platform != "win32":
        print("error: this script only works on Windows", file=sys.stderr)
        return 1

    # File names can contain characters that the output encoding lacks.
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.stderr.reconfigure(errors="backslashreplace")
    if getattr(args, "csv", False):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")

    try:
        run(args)
        sys.stdout.flush()
    except Failure as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        if run is run_move:
            print("The file being moved is intact, but may have been moved partly.",
                  file=sys.stderr)
        return 130
    except OSError as exc:
        # The reader went away, e.g. "more" was quit early. Windows reports
        # that as EINVAL instead of EPIPE in some cases.
        if exc.errno not in (errno.EPIPE, errno.EINVAL):
            raise
        # Send what is still buffered to nowhere, or Python would hit the same
        # error again when it flushes stdout on exit.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        # Harmless for a list, but a move may have files left to do.
        return 1 if run is run_move else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
