# merge_takeout

Merge a folder of Google Takeout `.zip` archives into a single `Takeout/` folder, **one archive at a time**, to keep disk usage low.

For each zip (in sorted order):

1. Extract it into a hidden staging folder (`.takeout_staging`) on the same volume.
2. Merge staging into `Takeout/` using renames only — no second copy, instant on the same volume.
3. Delete the zip only after extraction and merge both succeeded.

## Requirements

Python 3.10+ — no third-party packages (standard library only), so there is no `requirements.txt` to install.

## Usage

```bash
python3 merge_takeout.py --dir /Volumes/mathis/GoogleTakeout
```

- `--dir` defaults to the folder containing the script.
- `--keep-zips` keeps the zips instead of deleting them after merge.

Progress shows overall + per-zip percentage, bytes done, speed, elapsed time and ETA (based on uncompressed sizes read from the zip indexes up front). Non-TTY output is one line every 15 s, suitable for a log file.

## Long-running / unattended run

`nohup` + `caffeinate` + auto-retry loop: keeps the Mac awake on AC power and resumes automatically after a NAS disconnect or sleep, until all zips are merged.

```bash
cd /Volumes/mathis/GoogleTakeout
nohup bash -c '
while true; do
  caffeinate -i python3 merge_takeout.py >> merge.log 2>&1
  rc=$?
  if [ $rc -eq 0 ] || [ $rc -eq 130 ]; then break; fi
  echo "exited with code $rc, retrying in 30s..." >> merge.log
  sleep 30
done
' >/dev/null 2>&1 &
tail -f merge.log
```

Exit codes: `0` = all done, `130` = Ctrl+C (loop stops), anything else = retry after 30 s.

## Behavior details

- **Idempotent / resumable.** Already-merged zips are deleted and therefore skipped on re-run. Leftover staging from an interrupted run is wiped and the zip is re-extracted. Files only enter `Takeout/` via atomic `os.rename` of a fully written staged file.
- **Duplicates.** If a path already exists in `Takeout/` with the same size, the staged copy is treated as a duplicate and dropped. If it exists with a different size, the new copy is kept as `name (1).ext`.
- **Space safety.** Before extracting, the script checks free space covers the zip's uncompressed size plus a 1 GB margin, and aborts otherwise.
- **Timestamps.** File modification times from the zip entries are preserved.
- **Safety on failure.** On error or Ctrl+C, staging is cleaned up and the current zip is **not** deleted. Unsafe zip member paths (absolute or containing `..`) are skipped.
- **No content verification.** Files are not checksum-verified after extraction/merge; correctness relies on successful write + close.

## Notes

- Google Takeout photos/videos are already compressed, so unzipped size is roughly equal to the zip size (e.g. ~1.3 TB of zips → ~1.3 TB unzipped).
- The merged `Takeout/` folder contains original media plus `.json` sidecars and is itself a usable backup. Tools like [GooglePhotosTakeoutHelper](https://github.com/TheLastGimbus/GooglePhotosTakeoutHelper) can be run on it later to build a chronological, album-aware library.
