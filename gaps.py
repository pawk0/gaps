#!/usr/bin/env python3
"""List the free-space gaps (runs of unallocated clusters) on a Windows volume.

Reads the volume's cluster allocation bitmap with FSCTL_GET_VOLUME_BITMAP. The
volume is only ever opened for reading. Requires Windows and an elevated
(Administrator) prompt; needs nothing outside the standard library.

Locations are cluster numbers (LCNs) within the volume, not within the physical
disk. On a volume that is in use, the result is a snapshot that may already be
slightly out of date when it is printed.
"""

import argparse
import csv
import ctypes
import errno
import os
import re
import struct
import sys
from ctypes import wintypes

GENERIC_READ = 0x80000000
FILE_SHARE_READ_WRITE = 0x1 | 0x2
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

FSCTL_GET_VOLUME_BITMAP = 0x0009006F
ERROR_ACCESS_DENIED = 5
ERROR_MORE_DATA = 234

# VOLUME_BITMAP_BUFFER header: LARGE_INTEGER StartingLcn, BitmapSize
BITMAP_HEADER = struct.Struct("<qq")
BITMAP_CHUNK_BYTES = 1024 * 1024

SIZE_UNITS = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]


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


def read_bitmap(k32, drive):
    """Yield (first_lcn, cluster_count, bitmap) pieces covering the volume.

    Bits are least significant first; a set bit means the cluster is in use.
    """
    handle = k32.CreateFileW(
        "\\\\.\\" + drive, GENERIC_READ, FILE_SHARE_READ_WRITE, None,
        OPEN_EXISTING, 0, None,
    )
    if handle == INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        out = ctypes.create_string_buffer(BITMAP_HEADER.size + BITMAP_CHUNK_BYTES)
        returned = wintypes.DWORD()
        lcn = 0
        while True:
            start = ctypes.c_longlong(lcn)
            ok = k32.DeviceIoControl(
                handle, FSCTL_GET_VOLUME_BITMAP,
                ctypes.byref(start), ctypes.sizeof(start),
                out, len(out), ctypes.byref(returned), None,
            )
            if not ok:
                error = ctypes.get_last_error()
                if error != ERROR_MORE_DATA:
                    raise ctypes.WinError(error)

            # BitmapSize counts clusters from first_lcn to the end of the
            # volume, even if the buffer was too small to describe them all.
            first_lcn, remaining = BITMAP_HEADER.unpack_from(out)
            bitmap = out.raw[BITMAP_HEADER.size:returned.value]
            # The file system may round the requested start down, so drop
            # whatever was already covered by the previous piece.
            bitmap = bitmap[(lcn - first_lcn) // 8:]
            count = min(len(bitmap) * 8, first_lcn + remaining - lcn)
            if count > 0:
                yield lcn, count, bitmap
                lcn += count
            if ok:
                return
            if count <= 0:
                raise OSError("the volume bitmap could not be read completely")
    finally:
        k32.CloseHandle(handle)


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


def parse_size(text):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMGT]?)(?:i?B)?", text, re.I | re.A)
    if not match:
        raise argparse.ArgumentTypeError(f"not a size: {text!r} (try 64K, 10M, 1G)")
    return int(float(match.group(1)) * 1024 ** " KMGT".index(match.group(2).upper() or " "))


def parse_count(text):
    if not re.fullmatch(r"\d+", text, re.A) or int(text) < 1:
        raise argparse.ArgumentTypeError(f"not a positive whole number: {text!r}")
    return int(text)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="List the free-space gaps on a Windows volume and their sizes. "
                    "Run from an elevated (Administrator) prompt.",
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
        "--csv", action="store_true", help="write CSV with sizes in bytes",
    )
    return parser.parse_args(argv)


def print_csv(gaps, cluster_size):
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["start_cluster", "clusters", "size_bytes"])
    for start, count in gaps:
        writer.writerow([start, count, count * cluster_size])


def print_table(gaps, cluster_size):
    print(f"{'Start cluster':>15}  {'Clusters':>15}  {'Size':>12}")
    for start, count in gaps:
        print(f"{start:>15}  {count:>15}  {format_size(count * cluster_size):>12}")


def print_report(gaps, cluster_size, args):
    shown = gaps[:args.top]
    if args.csv:
        print_csv(shown, cluster_size)
        return

    print_table(shown, cluster_size)
    total = sum(count for _, count in gaps) * cluster_size
    largest = max((count for _, count in gaps), default=0) * cluster_size
    print()
    print(f"{len(gaps)} gaps ({len(shown)} shown), {format_size(total)} in total, "
          f"largest {format_size(largest)}, cluster size {format_size(cluster_size)}")


def main(argv=None):
    args = parse_args(argv)
    if sys.platform != "win32":
        print("error: this script only works on Windows", file=sys.stderr)
        return 1

    try:
        k32 = load_kernel32()
        cluster_size = get_cluster_size(k32, args.drive)
        gaps = [
            gap for gap in find_gaps(read_bitmap(k32, args.drive))
            if gap[1] * cluster_size >= args.min_size
        ]
    except OSError as exc:
        print(f"error: cannot read {args.drive} {exc}", file=sys.stderr)
        if getattr(exc, "winerror", None) == ERROR_ACCESS_DENIED:
            print("Run this from an elevated (Administrator) prompt.", file=sys.stderr)
        return 1

    if args.sort == "size":
        gaps.sort(key=lambda gap: (-gap[1], gap[0]))

    try:
        print_report(gaps, cluster_size, args)
        sys.stdout.flush()
    except OSError as exc:
        # The reader went away, e.g. "more" was quit early. Windows reports
        # that as EINVAL instead of EPIPE in some cases.
        if exc.errno not in (errno.EPIPE, errno.EINVAL):
            raise
        # Send what is still buffered to nowhere, or Python would hit the same
        # error again when it flushes stdout on exit.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return 0


if __name__ == "__main__":
    sys.exit(main())
