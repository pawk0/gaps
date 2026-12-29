# Rules for agents

## Where to test

`gaps.py` only works on Windows, but not all of its code needs Windows to be tested.
Decide by what the code touches:

**Test on Linux**, in `tests/test_logic.py`, if it only computes, parses or prints:

- finding gaps in a bitmap: `find_gaps`, `free_runs_in_byte`
- placement: `take_space`, `is_at`, `check_fit`
- parsing and formatting: `parse_*` for single values, `format_*`, `clean_stream_name`
- output: `print_csv`, `print_table`, `Progress`

These tests must pass on any system, without `GAPS_TEST_DRIVE`.

**Always test on Windows**, in `tests/test_windows.py`, if it touches a volume, a file or
a Windows API:

- anything that takes `k32`, a volume or a file handle, and the structures and constants
  passed to `DeviceIoControl`
- moving and copying: `move_*`, `place_new_file`, `keep_folder_out_of_gap`, `copy_*`,
  `set_file_size`, `hash_from_disk`
- paths, links, attributes and dates: `long_path`, `walk`, `resolve_*`, `list_moves`,
  `list_copies`
- the commands as a whole: `run_list`, `run_move`, `run_copy`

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
