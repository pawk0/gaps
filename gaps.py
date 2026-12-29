#!/usr/bin/env python3
"""List the free-space gaps on a Windows volume and move or copy files into them.

    gaps.py C:                                          list the gaps
    gaps.py move C-1A2B-5K C:\\a.iso --side left        move a file into a gap
    gaps.py copy C-1A2B-5K D:\\b.iso --to C:\\isos --side left --verify
                                                        copy a file into a gap
    gaps.py copy C-1A2B-5K D:\\music --to C:\\ --side left
                                                        copy a folder into a gap
    gaps.py slide C-1A2B-5K --to right                  move the file on the left of
                                                        a gap to its right end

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
import hashlib
import mmap
import os
import re
import shutil
import stat
import struct
import sys
import time
from contextlib import contextmanager, suppress
from ctypes import wintypes
from pathlib import Path

GENERIC_READ = 0x80000000
FILE_READ_ATTRIBUTES = 0x80
SYNCHRONIZE = 0x100000
FILE_SHARE_ALL = 0x1 | 0x2 | 0x4  # read, write, delete
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000  # needed to open directories
FILE_FLAG_NO_BUFFERING = 0x20000000
FILE_END_OF_FILE_INFO = 6
REPARSE_TAG_NAME_SURROGATE = 0x20000000  # set for symbolic links and junctions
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

# Files are moved in pieces, for progress and so that Ctrl+C works.
MOVE_CHUNK_CLUSTERS = 4096
COPY_CHUNK_BYTES = 4 * 1024 * 1024
PROGRESS_INTERVAL = 0.25  # seconds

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


class VerificationError(Exception):
    """A finished copy could not be read back as it was written."""

    delete_error = None  # why the bad copy is still there, if it is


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
    k32.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
    ]
    k32.SetFileInformationByHandle.restype = wintypes.BOOL
    k32.ReadFile.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ]
    k32.ReadFile.restype = wintypes.BOOL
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
    text = str(path)
    return path if text.startswith("\\\\") else Path("\\\\?\\" + text)


def open_file(k32, path):
    # Asking for attribute access only means files in use can be opened too.
    return open_handle(
        k32, str(long_path(path)), FILE_READ_ATTRIBUTES | SYNCHRONIZE, FILE_FLAG_BACKUP_SEMANTICS,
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
    """Return the size of a file in clusters, or raise Failure if unsuitable.

    It is 0 if the file is empty or small enough to be stored in the MFT.
    """
    attributes = long_path(path).stat().st_file_attributes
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
    return sum(count for _, _, count in extents)


def take_space(gap, size, side):
    """Return (target cluster, remaining gap) for a file put against one side.

    Calling this again with the remaining gap puts the next file against the
    previous one.
    """
    start, count = gap
    if side == "left":
        return start, (start + size, count - size)
    return start + count - size, (start, count - size)


class Progress:
    """A progress line on stderr that is updated in place and finally removed.

    Shows nothing if stderr is not a terminal or the work is done right away.
    """

    def __init__(self, label, total):
        self.label = label
        self.total = total
        self.enabled = sys.stderr.isatty()
        self.started = self.shown = time.monotonic()
        self.width = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.show("")
        if self.width:
            print("\r", end="", file=sys.stderr, flush=True)

    def show(self, text):
        if self.enabled and (text or self.width):
            # A line that wraps could not be overwritten.
            text = text[:shutil.get_terminal_size().columns - 1]
            print("\r" + text.ljust(self.width), end="", file=sys.stderr, flush=True)
            self.width = max(self.width, len(text))

    def update(self, done):
        now = time.monotonic()
        if now - self.shown < PROGRESS_INTERVAL:
            return
        self.shown = now
        speed = done / max(now - self.started, 0.001)
        seconds = int((self.total - done) / max(speed, 1))
        self.show(f"{self.label} {done * 100 // max(self.total, 1):3}%  {format_size(done)} of "
                  f"{format_size(self.total)}  {format_size(int(speed))}/s  "
                  f"{seconds // 3600}:{seconds // 60 % 60:02}:{seconds % 60:02} left")


def move_clusters(k32, volume, handle, vcn, lcn, count):
    """Move part of an open file to free clusters starting at lcn.

    Yields the size of each piece in clusters after moving it.
    """
    while count:
        piece = min(count, MOVE_CHUNK_CLUSTERS)
        data = MoveFileData(handle, vcn, lcn, piece)
        error, _ = device_control(k32, volume, FSCTL_MOVE_FILE, data)
        if error:
            raise ctypes.WinError(error)
        vcn += piece
        lcn += piece
        count -= piece
        yield piece


def is_at(extents, target):
    """Tell whether a file occupies consecutive clusters starting at target."""
    return all(lcn == target + vcn for vcn, lcn, _ in extents)


def order_moves(extents, target):
    """Yield (vcn, cluster_count) for the parts of a file in the order to move them.

    A file that is in one piece can overlap the clusters it is moved to. It is then
    split so that each part only needs clusters that are free by the time it is moved.
    """
    size = sum(count for _, _, count in extents)
    start = extents[0][1]
    distance = abs(target - start)
    if not is_at(extents, start) or distance >= size:
        for vcn, _, count in extents:
            yield vcn, count
    elif distance:
        parts = range(0, size, distance)
        for vcn in parts if target < start else reversed(parts):
            yield vcn, min(distance, size - vcn)


def slide_target(extents, gap, side):
    """Return where a file next to a gap goes to touch the opposite end of the gap.

    side is the end of the gap that it goes to, so the file is on the other side.
    """
    start, count = gap
    neighbour = start - 1 if side == "right" else start + count
    if not any(lcn <= neighbour < lcn + length for _, lcn, length in extents):
        raise Failure("the file next to the gap has changed; list the gaps again")
    size = sum(length for _, _, length in extents)
    if size > count and not is_at(extents, extents[0][1]):
        raise Failure("the file is in several pieces and larger than the gap; "
                      "move it into a larger gap first")
    return start + count - size if side == "right" else start


def move_file(k32, volume, path, size, target, label="moving"):
    """Move a whole file to consecutive clusters starting at target."""
    cluster_size = get_cluster_size(k32, path.drive)
    done = 0
    with open_file(k32, path) as handle, \
            Progress(label, size * cluster_size) as progress:
        extents = read_extents(k32, handle)
        if any(lcn < 0 for _, lcn, _ in extents) or sum(e[2] for e in extents) != size:
            raise OSError("the file changed in the meantime")
        for vcn, count in order_moves(extents, target):
            for piece in move_clusters(k32, volume, handle, vcn, target + vcn, count):
                done += piece
                progress.update(done * cluster_size)
        if not is_at(read_extents(k32, handle), target):
            raise OSError("the file did not end up in one piece in the gap")


def move_out_of_the_way(k32, volume, handle, extents, start, end):
    """Move the parts of a file that lie in clusters start to end elsewhere."""
    if not any(lcn < end and lcn + count > start for _, lcn, count in extents):
        return
    free = []
    for lcn, count in scan_volume(k32, volume)[0]:
        for first, last in (lcn, min(lcn + count, start)), (max(lcn, end), lcn + count):
            if first < last:
                free.append((last - first, first))
    free.sort()
    for vcn, lcn, count in extents:
        first, last = max(lcn, start), min(lcn + count, end)
        while first < last:
            if not free:
                raise OSError("there is not enough free space outside the gap to "
                              "arrange the file")
            space, target = free.pop()
            piece = min(space, last - first)
            for _ in move_clusters(k32, volume, handle, vcn + first - lcn, target, piece):
                pass
            if space > piece:
                free.append((space - piece, target + piece))
            first += piece


def place_new_file(k32, volume, path, size, target):
    """Like move_file, for a file that may itself occupy part of the target.

    Windows chooses where a new file goes, which can be inside the gap.
    """
    with open_file(k32, path) as handle:
        extents = read_extents(k32, handle)
        if is_at(extents, target):
            return
        move_out_of_the_way(k32, volume, handle, extents, target, target + size)
    move_file(k32, volume, path, size, target, label="reserving space")


def keep_folder_out_of_gap(k32, volume, folder, gap):
    """Move the index of a folder elsewhere if Windows put it into the gap.

    To be called when something was added to the folder, which can make its index
    grow. It would be in the way of the files that are still to be copied.
    """
    start, count = gap
    with open_file(k32, folder) as handle:
        move_out_of_the_way(
            k32, volume, handle, read_extents(k32, handle), start, start + count,
        )


def set_file_size(k32, file, size):
    """Extend an open file, which allocates its clusters without writing them."""
    import msvcrt  # only exists on Windows

    data = ctypes.c_longlong(size)
    if not k32.SetFileInformationByHandle(
        msvcrt.get_osfhandle(file.fileno()), FILE_END_OF_FILE_INFO,
        ctypes.byref(data), ctypes.sizeof(data),
    ):
        raise ctypes.WinError(ctypes.get_last_error())


def hash_from_disk(k32, path, size):
    """Return the SHA-256 of a file, read from the disk and not from the cache."""
    digest = hashlib.sha256()
    # Unbuffered reads need memory that is aligned to the sector size.
    memory = mmap.mmap(-1, COPY_CHUNK_BYTES)
    buffer = (ctypes.c_char * COPY_CHUNK_BYTES).from_buffer(memory)
    returned = wintypes.DWORD()
    done = 0
    with open_handle(
        k32, str(long_path(path)), GENERIC_READ, FILE_FLAG_NO_BUFFERING,
    ) as handle, Progress("verifying", size) as progress:
        while True:
            if not k32.ReadFile(
                handle, buffer, COPY_CHUNK_BYTES, ctypes.byref(returned), None,
            ):
                error = ctypes.get_last_error()
                if error == ERROR_HANDLE_EOF:
                    break
                raise ctypes.WinError(error)
            digest.update(memoryview(buffer)[:returned.value])
            done += returned.value
            progress.update(done)
            if returned.value < COPY_CHUNK_BYTES:
                break
    return digest.hexdigest()


def verify_copy(k32, destination, size, expected, where):
    try:
        actual = hash_from_disk(k32, destination, size)
    except OSError as exc:
        raise VerificationError(f"The copy could not be read back from {where}: {exc}") from exc
    if actual != expected:
        raise VerificationError(
            f"What was read back from {where} does not match what was copied.\n"
            "The disk, its cable or the memory may be faulty.")


def describe_failed_verification(source, destination, error):
    if error.delete_error:
        outcome = (f"DO NOT USE the bad copy {destination}, which could not be deleted: "
                   f"{error.delete_error}")
    else:
        outcome = f"The bad copy {destination} was deleted."
    return (f"VERIFICATION FAILED for {source}\n{error}\n{outcome}\n"
            "Files after it were not copied.")


def copy_dates(source, destination):
    try:
        shutil.copystat(long_path(source), long_path(destination))
    except OSError as exc:
        print(f"warning: cannot copy the dates of {source}: {exc}", file=sys.stderr)


def copy_file(k32, volume, source, destination, gap, side, verify):
    """Copy a file into a gap. Return (target or None, clusters, hash or None).

    The clusters are allocated and moved into the gap before anything is
    written, so the contents are only written once. The target is None if the
    file is so small that Windows stores it in the MFT.
    """
    digest = hashlib.sha256() if verify else None
    with long_path(source).open("rb") as reader:
        size = os.fstat(reader.fileno()).st_size
        with long_path(destination).open("xb") as writer:
            try:
                keep_folder_out_of_gap(k32, volume, destination.parent, gap)
                set_file_size(k32, writer, size)
                with open_file(k32, destination) as handle:
                    clusters = sum(count for _, _, count in read_extents(k32, handle))
                target = None
                if clusters:
                    if clusters > gap[1]:
                        raise OSError("the file does not fit in the gap")
                    target, _ = take_space(gap, clusters, side)
                    place_new_file(k32, volume, destination, clusters, target)

                copied = 0
                with Progress("copying", size) as progress:
                    while chunk := reader.read(COPY_CHUNK_BYTES):
                        copied += len(chunk)
                        if copied > size:
                            break
                        writer.write(chunk)
                        if digest:
                            digest.update(chunk)
                        progress.update(copied)
                    if copied != size:
                        raise OSError("the file changed while it was being copied")
                    # Much of the file may only be in memory so far.
                    progress.show("waiting for the disk to finish writing...")
                    writer.flush()
                    os.fsync(writer.fileno())

                if digest:
                    where = "the MFT" if target is None else (
                        f"clusters {target}-{target + clusters - 1}")
                    verify_copy(k32, destination, size, digest.hexdigest(), where)
                with open_file(k32, destination) as handle:
                    if target is not None and not is_at(read_extents(k32, handle), target):
                        raise OSError("the copy did not stay in the gap")
            except BaseException as error:
                try:
                    writer.close()
                    long_path(destination).unlink()
                except OSError as exc:
                    if isinstance(error, VerificationError):
                        error.delete_error = exc
                    else:
                        print(f"warning: cannot delete the incomplete copy {destination}: "
                              f"{exc}", file=sys.stderr)
                raise
    copy_dates(source, destination)  # last, because it can make the copy read-only
    return target, clusters, digest.hexdigest() if digest else None


def format_base36(number):
    digits = ""
    while True:
        number, digit = divmod(number, 36)
        digits = BASE36[digit] + digits
        if not number:
            return digits


def format_gap_id(drive, gap):
    """Return an ID such as "C-1A2B-5K": drive, first cluster and length in base 36.

    It stays the same between runs for as long as the gap starts and ends there.
    """
    start, count = gap
    return f"{drive[0]}-{format_base36(start)}-{format_base36(count)}"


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
    """Return (drive, (start, count))."""
    match = re.fullmatch(r"([A-Za-z])-([0-9A-Za-z]{1,12})-([0-9A-Za-z]{1,12})", text)
    if not match:
        raise argparse.ArgumentTypeError(f"not a gap ID: {text!r}")
    return match.group(1).upper() + ":", (int(match.group(2), 36), int(match.group(3), 36))


def parse_size(text):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMGT]?)(?:i?B)?", text, re.IGNORECASE | re.ASCII)
    if not match:
        raise argparse.ArgumentTypeError(f"not a size: {text!r} (try 64K, 10M, 1G)")
    return int(float(match.group(1)) * 1024 ** " KMGT".index(match.group(2).upper() or " "))


def parse_count(text):
    if not re.fullmatch(r"\d+", text, re.ASCII) or int(text) < 1:
        raise argparse.ArgumentTypeError(f"not a positive whole number: {text!r}")
    return int(text)


def parse_list_args(argv):
    parser = argparse.ArgumentParser(
        description="List the free-space gaps on a Windows volume, their sizes and "
                    "the files on both sides. Run from an elevated (Administrator) "
                    "prompt.",
        epilog="To put files into a gap, see: %(prog)s move --help (files on the same "
               "drive) and %(prog)s copy --help (files from anywhere). To move the "
               "file next to a gap to its other end, see: %(prog)s slide --help",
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


def add_gap_arguments(parser, verb, file_help):
    parser.add_argument("gap", type=parse_gap_id, help="gap ID from the list, e.g. C-1A2B-5K")
    parser.add_argument(
        "files", nargs="+", type=Path, metavar="file",
        help=f"{file_help}; the first one touches the chosen side and each further "
             "one touches the one before it",
    )
    parser.add_argument(
        "-s", "--side", choices=["left", "right"], required=True,
        help="left: next to the file before the gap; right: next to the file after it",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help=f"show what would be done, but do not {verb} anything",
    )


def parse_move_args(argv):
    parser = argparse.ArgumentParser(
        prog=f"{Path(sys.argv[0]).name} move",
        description="Move files, or folders with everything in them, into a gap, "
                    "against one of its sides. Each file ends up in one piece. Only "
                    "the location on the disk changes, not the path or the contents. "
                    "Links inside folders are skipped. Run from an elevated "
                    "(Administrator) prompt.",
    )
    add_gap_arguments(parser, "move", "file or folder to move")
    return parser.parse_args(argv)


def parse_copy_args(argv):
    parser = argparse.ArgumentParser(
        prog=f"{Path(sys.argv[0]).name} copy",
        description="Copy files, or folders with everything in them, into a gap, "
                    "against one of its sides. They usually come from another drive. "
                    "Each copy ends up in one piece. Existing files are never "
                    "overwritten and incomplete copies are deleted. Dates are copied; "
                    "permissions, alternate data streams and attributes such as hidden "
                    "are not. Run from an elevated (Administrator) prompt.",
    )
    add_gap_arguments(parser, "copy", "file or folder to copy")
    parser.add_argument(
        "-t", "--to", required=True, type=Path, metavar="FOLDER",
        help="existing folder for the copies, on the same drive as the gap",
    )
    parser.add_argument(
        "--verify", action="store_true",
        help="read each copy back from the disk and compare its SHA-256 hash with "
             "that of the original",
    )
    return parser.parse_args(argv)


def parse_slide_args(argv):
    parser = argparse.ArgumentParser(
        prog=f"{Path(sys.argv[0]).name} slide",
        description="Move the file on one side of a gap to the other end of the gap, "
                    "so that it touches the file there and the free space ends up on "
                    "its other side. The file can be larger than the gap if it is in "
                    "one piece. Only the location on the disk changes, not the path "
                    "or the contents. Run from an elevated (Administrator) prompt.",
    )
    parser.add_argument("gap", type=parse_gap_id, help="gap ID from the list, e.g. C-1A2B-5K")
    parser.add_argument(
        "-t", "--to", dest="side", choices=["left", "right"], required=True,
        help="direction to move in; left: the file after the gap moves to its left "
             "end; right: the file before the gap moves to its right end",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="show what would be done, but do not move anything",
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
            format_gap_id(drive, (start, count)), start, count, count * cluster_size,
            left, right,
        ])


def print_table(drive, gaps, neighbours, cluster_size):
    print(f"{'ID':<16}  {'Start cluster':>15}  {'Clusters':>15}  {'Size':>12}")
    for i, (start, count) in enumerate(gaps):
        print(f"{format_gap_id(drive, (start, count)):<16}  {start:>15}  {count:>15}  "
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


def resolve_path(path):
    try:
        return path.resolve()
    except RuntimeError as exc:  # a loop of links, before Python 3.13
        raise Failure(f"cannot read {path}: {exc}") from exc


def resolve_files(files):
    paths = [resolve_path(path) for path in files]
    if len(set(paths)) < len(paths):
        raise Failure("the same file is listed more than once")
    return paths


def find_gap(drive, gap):
    """Check that a gap is still the same.

    Return (kernel32, cluster size, clusters on the volume).
    """
    try:
        k32 = load_kernel32()
        cluster_size = get_cluster_size(k32, drive)
        with open_volume(k32, drive) as volume:
            gaps, total = scan_volume(k32, volume)
    except OSError as exc:
        raise drive_failure(drive, exc) from exc
    count = dict(gaps).get(gap[0])
    if count is None:
        raise Failure(f"there is no gap {format_gap_id(drive, gap)} (any more); "
                      "list the gaps again")
    if count != gap[1]:
        raise Failure(f"gap {format_gap_id(drive, gap)} has changed size from "
                      f"{gap[1]} to {count} clusters; list the gaps again")
    return k32, cluster_size, total


def check_fit(drive, gap, needed, cluster_size):
    if needed > gap[1]:
        raise Failure(f"the files need {format_size(needed * cluster_size)}, but gap "
                      f"{format_gap_id(drive, gap)} has only "
                      f"{format_size(gap[1] * cluster_size)}")


def print_summary(verb, sources, sizes, drive, gap, needed, cluster_size):
    """Print the size of each named file or folder and of the gap they go into.

    sizes is [(path, bytes), ...] for everything that was found in the sources.
    """
    for source in sources:
        own = [size for path, size in sizes if path.is_relative_to(source)]
        if own:  # not if it is only another hard link to a file listed before
            print(f"to {verb}: {source} ({format_size(sum(own))})")
    print(f"into gap {format_gap_id(drive, gap)} ({format_size(gap[1] * cluster_size)}), "
          f"leaving {format_size((gap[1] - needed) * cluster_size)} of it free", flush=True)


def is_link(info):
    return bool(info.st_reparse_tag & REPARSE_TAG_NAME_SURROGATE)


def walk(path):
    """Return [(path, lstat result), ...] for a file or a whole folder.

    Folders come before their contents. The files in a folder come before its
    subfolders, so that they end up next to each other. Links are not followed.
    """
    try:
        info = long_path(path).lstat()
        if is_link(info) or stat.S_ISREG(info.st_mode):
            return [(path, info)]
        if not stat.S_ISDIR(info.st_mode):
            raise Failure(f"{path} is not a file or folder")
        names = sorted(entry.name for entry in long_path(path).iterdir())
    except OSError as exc:
        raise Failure(f"cannot read {path}: {exc}") from exc
    trees = [walk(path / name) for name in names]
    trees.sort(key=lambda tree: stat.S_ISDIR(tree[0][1].st_mode))
    return [(path, info), *(entry for tree in trees for entry in tree)]


def refuse_whole_drive(path):
    if not path.name:
        raise Failure(f"{path} is a whole drive; name the folders and files in it instead")


def list_moves(k32, paths):
    """Return [(path, description, clusters), ...] for files and whole folders."""
    moves = []
    seen = set()
    small = 0
    for path in paths:
        refuse_whole_drive(path)
        movable = False
        for entry, info in walk(path):
            if is_link(info):
                print(f"skipping {entry}, which is a link to another place")
                continue
            # The same file can be found twice, through hard links or because both
            # it and its folder were named. The ID is 0 if it could not be read.
            key = info.st_ino or entry
            if key in seen:
                movable = True
                continue
            seen.add(key)
            try:
                clusters = count_movable_clusters(k32, entry)
            except OSError as exc:
                raise Failure(f"cannot read {entry}: {exc}") from exc
            is_folder = stat.S_ISDIR(info.st_mode)
            if clusters:
                moves.append((entry, f"the index of {entry}" if is_folder else entry, clusters))
                movable = True
            elif not is_folder:
                small += 1
        if not movable:
            raise Failure(f"{path} has no clusters of its own to move "
                          "(it is empty or small enough to be stored in the MFT)")
    if small:
        print(f"skipping {small} files without clusters of their own (empty or small "
              "enough to be stored in the MFT)", flush=True)
    return moves


def run_move(args):
    drive, gap = args.gap
    paths = resolve_files(args.files)
    for path in paths:
        if path.drive.upper() != drive:
            raise Failure(f"{path} is not on {drive}, where gap "
                          f"{format_gap_id(drive, gap)} is")
    k32, cluster_size, _ = find_gap(drive, gap)

    moves = list_moves(k32, paths)
    needed = sum(clusters for _, _, clusters in moves)
    check_fit(drive, gap, needed, cluster_size)
    sizes = [(path, clusters * cluster_size) for path, _, clusters in moves]
    print_summary("move", paths, sizes, drive, gap, needed, cluster_size)

    for path, description, size in moves:
        target, gap = take_space(gap, size, args.side)
        if not args.dry_run:
            print(f"moving {description} ({format_size(size * cluster_size)})...", flush=True)
            try:
                with open_volume(k32, drive) as volume:
                    move_file(k32, volume, path, size, target)
            except OSError as exc:
                raise Failure(f"cannot move {description}: {exc}\nIts contents are intact, "
                              "but it may have been moved partly. Files after it were "
                              "not moved.") from exc
        print(f"{'would move' if args.dry_run else 'moved'} {description} to clusters "
              f"{target}-{target + size - 1}", flush=True)


def run_slide(args):
    drive, gap = args.gap
    k32, cluster_size, total = find_gap(drive, gap)
    try:
        with open_volume(k32, drive) as volume:
            names = find_neighbours(k32, volume, drive, [gap], total)[0]
    except OSError as exc:
        raise Failure(f"cannot look up the file next to the gap: {exc}") from exc
    origin, name = ("left", names[0]) if args.side == "right" else ("right", names[1])
    if not name.startswith(drive + "\\"):
        raise Failure(f"there is no file to move on the {origin} of gap "
                      f"{format_gap_id(drive, gap)}: {name}")

    path = Path(name)
    try:
        size = count_movable_clusters(k32, path)
        with open_file(k32, path) as handle:
            target = slide_target(read_extents(k32, handle), gap, args.side)
        description = f"the index of {path}" if long_path(path).is_dir() else path
    except OSError as exc:
        raise Failure(f"cannot read {path}: {exc}") from exc
    except Failure as exc:
        raise Failure(f"cannot move {path}: {exc}") from exc

    print(f"to move: {description} ({format_size(size * cluster_size)})\n"
          f"from the {origin} of gap {format_gap_id(drive, gap)} "
          f"({format_size(gap[1] * cluster_size)}) to its {args.side} end", flush=True)
    if not args.dry_run:
        try:
            with open_volume(k32, drive) as volume:
                move_file(k32, volume, path, size, target)
        except OSError as exc:
            raise Failure(f"cannot move {description}: {exc}\nIts contents are intact, "
                          "but it may have been moved partly.") from exc
    print(f"{'would move' if args.dry_run else 'moved'} {description} to clusters "
          f"{target}-{target + size - 1}", flush=True)


def list_copies(sources, folder):
    """Return [(source, destination, size), ...] for files and whole folders.

    Folders have None as their size.
    """
    entries = []
    seen = set()
    for source in sources:
        refuse_whole_drive(source)
        # Path.exists(follow_symlinks=False) needs Python 3.12.
        if os.path.lexists(long_path(folder / source.name)):
            raise Failure(f"{folder / source.name} already exists")
        for path, info in walk(source):
            if is_link(info):
                raise Failure(f"{path} is a link to another place, which is not supported")
            destination = folder / path.relative_to(source.parent)
            if destination in seen:
                raise Failure(f"several of the files have the same name, {destination}")
            seen.add(destination)
            size = None if stat.S_ISDIR(info.st_mode) else info.st_size
            entries.append((path, destination, size))
    return entries


def copy_entries(args, k32, cluster_size, entries, created):
    """Copy what list_copies returned, adding each new folder to created."""
    drive, gap = args.gap
    for source, destination, size in entries:
        if size is None:
            if not args.dry_run:
                try:
                    long_path(destination).mkdir()
                    created.append((source, destination))
                    with open_volume(k32, drive) as volume:
                        keep_folder_out_of_gap(k32, volume, destination.parent, gap)
                except OSError as exc:
                    raise Failure(f"cannot create {destination}: {exc}\nFiles after it "
                                  "were not copied.") from exc
            print(f"{'would create' if args.dry_run else 'created'} folder {destination}",
                  flush=True)
            continue

        digest = None
        if args.dry_run:
            clusters = -(-size // cluster_size)
            target, _ = take_space(gap, clusters, args.side)
        else:
            print(f"copying {source} ({format_size(size)})...", flush=True)
            try:
                with open_volume(k32, drive) as volume:
                    target, clusters, digest = copy_file(
                        k32, volume, source, destination, gap, args.side, args.verify,
                    )
            except VerificationError as exc:
                raise Failure(describe_failed_verification(source, destination, exc)) from exc
            except OSError as exc:
                raise Failure(f"cannot copy {source}: {exc}\nFiles after it were not "
                              "copied.") from exc
        if clusters and target is not None:
            where = f"clusters {target}-{target + clusters - 1}"
        else:
            where = "no clusters, because it is empty or small enough for the MFT"
        print(f"{'would copy' if args.dry_run else 'copied'} to {destination}, {where}",
              flush=True)
        if digest:
            print(f"verified, SHA-256 {digest}", flush=True)
        _, gap = take_space(gap, clusters, args.side)


def run_copy(args):
    drive, gap = args.gap
    sources = resolve_files(args.files)
    folder = resolve_path(args.to)
    if folder.drive.upper() != drive:
        raise Failure(f"{folder} is not on {drive}, where gap "
                      f"{format_gap_id(drive, gap)} is")
    try:
        attributes = long_path(folder).stat().st_file_attributes
    except OSError as exc:
        raise Failure(f"cannot read {folder}: {exc}") from exc
    if not attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
        raise Failure(f"{folder} is not a folder")
    if attributes & stat.FILE_ATTRIBUTE_COMPRESSED:
        raise Failure(f"{folder} compresses new files, which is not supported")

    entries = list_copies(sources, folder)
    k32, cluster_size, _ = find_gap(drive, gap)
    needed = sum(-(-size // cluster_size) for _, _, size in entries if size is not None)
    check_fit(drive, gap, needed, cluster_size)
    sizes = [(path, size or 0) for path, _, size in entries]
    print_summary("copy", sources, sizes, drive, gap, needed, cluster_size)

    created = []
    try:
        copy_entries(args, k32, cluster_size, entries, created)
    except BaseException:
        # Folders that are still empty would only be in the way of another attempt.
        for _, destination in reversed(created):
            with suppress(OSError):
                long_path(destination).rmdir()
        raise
    # Last, because adding files to a folder changes its date.
    for source, destination in reversed(created):
        copy_dates(source, destination)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["move"]:
        run, args = run_move, parse_move_args(argv[1:])
    elif argv[:1] == ["copy"]:
        run, args = run_copy, parse_copy_args(argv[1:])
    elif argv[:1] == ["slide"]:
        run, args = run_slide, parse_slide_args(argv[1:])
    else:
        run, args = run_list, parse_list_args(argv)
    if sys.platform != "win32":
        print("error: this script only works on Windows", file=sys.stderr)
        return 1

    # File names can contain characters that the output encoding lacks.
    sys.stdout.reconfigure(errors="backslashreplace")  # pyrefly: ignore[missing-attribute]
    sys.stderr.reconfigure(errors="backslashreplace")  # pyrefly: ignore[missing-attribute]
    if getattr(args, "csv", False):
        # pyrefly: ignore[missing-attribute]
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")

    try:
        run(args)
        sys.stdout.flush()
    except Failure as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        if run in (run_move, run_slide):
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
        # Harmless for a list, but the others may have files left to do.
        return 0 if run is run_list else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
