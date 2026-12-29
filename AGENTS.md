# Rules for agents

## Where to test

`gaps.py` only works on Windows, but not all of its code needs Windows to be tested.
Decide by what the code touches:

**Test on Linux**, in `tests/test_logic.py`, if it only computes, parses or prints:

- finding gaps in a volume bitmap that is already in memory
- working out where files go in a gap and whether they fit
- parsing arguments and formatting IDs, sizes and names
- the CSV, the table and the progress line

These tests must pass on any system, without `GAPS_TEST_DRIVE`.

**Always test on Windows**, in `tests/test_windows.py`, if it touches a volume, a file or
a Windows API:

- anything that calls Windows, and the structures and constants passed to it
- reading where files are, and moving, copying and verifying them
- paths, folders, links, attributes and dates
- listing, moving and copying as whole commands

Do not mock Windows calls to test these on Linux. That would test the mock, not where
files end up on the disk. If such a function contains logic worth testing on its own,
move the logic to a function that needs no Windows and test that on Linux as well.

## Before calling a change done

Run on any system:

```
uv run --locked --group test pytest tests/test_logic.py
uv run --locked --group lint ruff check
uv run --locked --group lint pyrefly check
```

Every change to `gaps.py` also needs a passing run of the Windows workflow, even if only
the Linux tests were changed with it. The workflow starts when `gaps.py` is pushed. On
Linux the Windows tests are skipped, and skipped is not passed: if they have not run on
Windows, say so.

The Windows tests fill and rearrange a whole volume. Only ever set `GAPS_TEST_DRIVE` to a
throwaway one, and do not weaken the check for the `GAPSTEST` label.
