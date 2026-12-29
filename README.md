# defrag

Lists the free-space gaps on a Windows volume, with their sizes and the files on
both sides, and moves files into them.

Install [uv](https://docs.astral.sh/uv/), then run from an Administrator prompt:

```
uv run gaps.py C:
```

uv creates the environment on first use. See `uv run gaps.py --help` for options.

Each gap has an ID such as `C-1A2B`, which stays the same for as long as the gap
starts at the same cluster. Use it to move files into the gap, against its left
or right side:

```
uv run gaps.py move C-1A2B C:\file.iso --side left --dry-run
uv run gaps.py move C-1A2B C:\file.iso --side left
```

With several files, the first one touches the chosen side and each further one
touches the one before it. Files must be on the same drive as the gap.
Compressed and sparse files are not supported.
