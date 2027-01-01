# defrag

Lists the free-space gaps on a Windows volume, with their sizes and the files on
both sides, and moves or copies files and whole folders into them. It can also copy a
folder so that its files fill as many gaps as possible.

Install [uv](https://docs.astral.sh/uv/), then run from an Administrator prompt:

```
uv run gaps.py C:
```

uv creates the environment on first use. See `uv run gaps.py --help` for options.

Each gap has an ID such as `C-1A2B-5K`, made of the drive, the first cluster and
the length. Use it to move files into the gap, against its left or right side:

```
uv run gaps.py move C-1A2B-5K C:\file.iso --side left --dry-run
uv run gaps.py move C-1A2B-5K C:\file.iso --side left
```

If the gap has moved, grown or shrunk since it was listed, its ID is refused; list
the gaps again to get the new one. Putting files into a gap changes it too, so
name all files in one command where possible.

Files to move must be on the same drive as the gap. Compressed and sparse files
are not supported.

Name a folder to move everything in it, including its subfolders and the folder
indexes, which are the lists of files that Windows keeps for each folder:

```
uv run gaps.py move C-1A2B-5K C:\music --side left
```

Only the location on the disk changes; the files keep their paths. Links inside
the folder are skipped, and so are files so small that Windows stores them in the
MFT. If the folder contains a compressed or sparse file, nothing is moved.

To move the file next to a gap to the other end of the gap, name the direction instead
of the file:

```
uv run gaps.py slide C-1A2B-5K --to right --dry-run
uv run gaps.py slide C-1A2B-5K --to right
```

With `--to right`, the file before the gap moves right until it touches the file after
the gap; with `--to left`, the file after the gap moves left until it touches the file
before it. The free space ends up on the other side of the file. The file can be larger
than the gap, unless it is in several pieces. A very large file next to a tiny gap takes
long, because it moves in steps the size of the gap.

To copy files from another drive into the gap, name the folder they should
appear in. `--verify` reads each copy back from the disk and compares its SHA-256
hash with the original:

```
uv run gaps.py copy C-1A2B-5K D:\file.iso --to C:\isos --side left --verify
```

If the hashes differ, or the copy cannot be read back, it stops with `VERIFICATION FAILED`
and deletes that copy.

Existing files are never overwritten, and incomplete copies are deleted.

Name a folder to copy it with all its files and subfolders. This creates
`C:\backup\music`:

```
uv run gaps.py copy C-1A2B-5K D:\music --to C:\backup --side left
```

The files end up one after another in the gap, those in a folder before those in
its subfolders. The folder must not exist in the new place yet, and folders that
contain symbolic links or junctions are refused. If copying fails halfway, the
files that were already finished are kept.

With several files, the first one touches the chosen side and each further one
touches the one before it. Progress is shown for large files, unless the error
output is redirected.

Before anything is moved or copied, also with `--dry-run`, a summary shows the size
of each file or folder you named and the size of the gap:

```
to copy: D:\music (1.20 GiB)
into gap C-1A2B-5K (2.00 GiB), leaving 818.50 MiB of it free
```

To spread files over the gaps of a drive instead of naming one gap, leave out the gap and
the side. This copies `D:\music` to `C:\backup\music`:

```
uv run gaps.py fill D:\music --to C:\backup --dry-run
uv run gaps.py fill D:\music --to C:\backup --verify
```

It looks for files that fill a gap exactly, one or several per gap, and fills as many gaps
completely as it can find files for. Each other file goes where it leaves the least space,
so that large gaps stay large. Before it starts, it shows how many gaps that will be:

```
to copy: D:\music (1.20 GiB)
into 312 of the 5480 gaps on C:, 309 of which are then full
```

Each copy is in one piece, and nothing is copied if there is no way to do that. Files in
the same folder can end up far from each other, in any gap of the drive. All files are
created first and are empty until it is their turn, the largest ones first. If copying
fails halfway, those that are still empty are deleted again. If something else uses a gap
in the meantime, the remaining files are planned again.

Each file is listed with its number, how much of all the work is done and about how long the
rest takes. For large files, the progress line shows this too:

```
[12 of 340, 34%, 0:12:20 left] copying D:\music\live.flac (812.40 MiB)...
copying  40%  101.20 MiB/s  0:00:04 left  (all files: 35%, 0:12:08 left)
```

The percentage is not that of the bytes alone: small files count for more than their size,
because creating them takes time too, and with `--verify`, reading the copies back is
included.

## Development

Check changes with [ruff](https://docs.astral.sh/ruff/) and
[pyrefly](https://pyrefly.org/):

```
uv run --group lint ruff check
uv run --group lint pyrefly check
```

Run the tests with [pytest](https://docs.pytest.org/):

```
uv run --group test pytest
```

Those in `tests/test_logic.py` run on any system. Those in `tests/test_windows.py` move
and copy real files, so they are skipped unless `GAPS_TEST_DRIVE` names a throwaway NTFS
volume labelled `GAPSTEST`, such as the virtual disk that the Windows workflow creates.
