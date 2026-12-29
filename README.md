# defrag

Lists the free-space gaps on a Windows volume, with their sizes and the files on
both sides, and moves or copies files into them.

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

To copy files from another drive into the gap, name the folder they should
appear in. `--verify` reads each copy back from the disk and compares its SHA-256
hash with the original:

```
uv run gaps.py copy C-1A2B-5K D:\file.iso --to C:\isos --side left --verify
```

Existing files are never overwritten, and incomplete copies are deleted.

With several files, the first one touches the chosen side and each further one
touches the one before it. Progress is shown for large files, unless the error
output is redirected.

## Development

Check changes with [ruff](https://docs.astral.sh/ruff/) and
[pyrefly](https://pyrefly.org/):

```
uv run --group lint ruff check
uv run --group lint pyrefly check
```
