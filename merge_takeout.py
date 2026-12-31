#!/usr/bin/env python3
"""
Merge Google Takeout zip archives into a single "Takeout" folder,
one archive at a time, to keep disk usage low.

For each zip (in natural order):
  1. Extract it into a temporary staging folder on the same volume.
  2. Merge its contents into the final "Takeout" folder (renames on the
     same volume are instant, so no extra copy is made).
  3. Delete the zip file to free space (disable with --keep-zips).

Shows live progress (overall + current zip) and an ETA based on bytes/sec.

Usage:
    python3 merge_takeout.py                 # uses the folder containing this script
    python3 merge_takeout.py --dir /Volumes/mathis/GoogleTakeout
    python3 merge_takeout.py --keep-zips     # do not delete the zips

Safe to interrupt (Ctrl+C) and re-run: the current zip is only deleted
after it has been fully extracted and merged, and duplicates already in
the destination are skipped.
"""

import argparse
import os
import shutil
import sys
import time
import zipfile
from pathlib import Path

CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB read/write chunks
STAGING_NAME = ".takeout_staging"
FREE_SPACE_MARGIN = 1 * 1000**3  # keep at least 1 GB free
UPDATE_INTERVAL = 0.2  # seconds between redraws on a TTY
NOTTY_INTERVAL = 15.0  # seconds between lines when not a TTY


def human_bytes(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n:.0f} B"
        n /= 1000
    return f"{n:.1f} TB"


def human_time(seconds: float) -> str:
    if seconds != seconds or seconds < 0 or seconds == float("inf"):
        return "--:--:--"
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m {s:02d}s"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


class Progress:
    """Tracks overall bytes processed and renders progress + ETA."""

    def __init__(self, total_bytes, total_zips, total_zip_bytes, stream=sys.stdout):
        self.total_bytes = max(total_bytes, 1)
        self.total_zips = total_zips
        self.total_zip_bytes = max(total_zip_bytes, 1)
        self.done = 0
        self.start = time.monotonic()
        self.stream = stream
        self.is_tty = stream.isatty()
        self.last_render = 0.0
        self.zip_index = 0
        self.zip_name = ""
        self.zip_bytes_done = 0
        self.zip_bytes_total = 0
        self.phase = "scan"
        self.current_file = ""
        self._line_len = 0

    def start_zip(self, index, name, zip_bytes_total):
        self.zip_index = index
        self.zip_name = name
        self.zip_bytes_done = 0
        self.zip_bytes_total = max(zip_bytes_total, 1)
        self.phase = "extracting"
        self.current_file = ""

    def set_phase(self, phase):
        self.phase = phase
        self.render(force=True)

    def add(self, nbytes):
        self.done += nbytes
        self.zip_bytes_done += nbytes
        self.render()

    def render(self, force=False):
        now = time.monotonic()
        interval = UPDATE_INTERVAL if self.is_tty else NOTTY_INTERVAL
        if not force and now - self.last_render < interval:
            return
        self.last_render = now

        elapsed = max(now - self.start, 1e-6)
        speed = self.done / elapsed if self.done else 0.0
        remaining = max(self.total_bytes - self.done, 0)
        eta = remaining / speed if speed > 0 else float("inf")
        pct = 100.0 * self.done / self.total_bytes
        zip_pct = 100.0 * self.zip_bytes_done / self.zip_bytes_total

        line = (
            f"[{self.zip_index}/{self.total_zips}] {pct:5.1f}% "
            f"| {human_bytes(self.done)}/{human_bytes(self.total_bytes)} "
            f"| {human_bytes(speed)}/s "
            f"| elapsed {human_time(elapsed)} "
            f"| ETA {human_time(eta)} "
            f"| {self.phase} {self.zip_name} {zip_pct:3.0f}%"
        )
        if self.phase == "extracting" and self.current_file:
            line += f" | {self.current_file}"

        if self.is_tty:
            width = shutil.get_terminal_size(fallback=(120, 24)).columns
            if len(line) > width - 1:
                line = line[: width - 4] + "..."
            pad = max(self._line_len - len(line), 0)
            self.stream.write("\r" + line + " " * pad)
            self._line_len = len(line)
        else:
            self.stream.write(line + "\n")
        self.stream.flush()

    def finish_line(self):
        if self.is_tty and self._line_len:
            self.stream.write("\n")
            self.stream.flush()
            self._line_len = 0
        elif not self.is_tty:
            self.render(force=True)


def safe_target(root: Path, name: str) -> Path | None:
    """Return the extraction path for a zip member, or None if unsafe."""
    name = name.replace("\\", "/")
    if name.startswith("/") or (len(name) > 1 and name[1] == ":"):
        return None
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        return None
    return root.joinpath(*parts)


def extract_zip(zip_path: Path, staging: Path, progress: Progress):
    """Extract all members of zip_path into staging, updating progress."""
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            target = safe_target(staging, info.filename)
            if target is None:
                print(f"\nSkipping unsafe path in zip: {info.filename!r}", file=sys.stderr)
                continue
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            progress.current_file = info.filename
            with zf.open(info) as src, open(target, "wb") as dst:
                while True:
                    buf = src.read(CHUNK_SIZE)
                    if not buf:
                        break
                    dst.write(buf)
                    progress.add(len(buf))
            try:
                ts = time.mktime(info.date_time + (0, 0, -1))
                os.utime(target, (ts, ts))
            except (OSError, OverflowError, ValueError):
                pass


def unique_path(path: Path) -> Path:
    """Return a non-existing path like 'name (1).ext' next to path."""
    stem, suffix = path.stem, path.suffix
    i = 1
    while True:
        candidate = path.with_name(f"{stem} ({i}){suffix}")
        if not candidate.exists():
            return candidate
        i += 1


def merge_tree(src_dir: Path, dst_dir: Path, stats: dict):
    """Merge src_dir into dst_dir using renames (no data copy on same volume).

    - Sub-trees that do not exist in dst are renamed in one step.
    - Files that already exist in dst with the same size are treated as
      duplicates and the staged copy is dropped.
    - Files that exist with a different size are kept as 'name (1).ext'.
    """
    dst_dir.mkdir(parents=True, exist_ok=True)
    with os.scandir(src_dir) as it:
        entries = list(it)

    for entry in entries:
        src = Path(entry.path)
        dst = dst_dir / entry.name

        if entry.is_dir(follow_symlinks=False):
            if not dst.exists():
                os.rename(src, dst)
                stats["dirs_moved"] += 1
            elif dst.is_dir():
                merge_tree(src, dst, stats)
                src.rmdir()
            else:
                os.rename(src, unique_path(dst))
                stats["renamed"] += 1
        else:
            if not dst.exists():
                os.rename(src, dst)
                stats["files_moved"] += 1
            elif dst.is_file() and dst.stat().st_size == entry.stat().st_size:
                os.remove(src)
                stats["dups_skipped"] += 1
            else:
                os.rename(src, unique_path(dst))
                stats["renamed"] += 1


def scan_zips(zip_paths):
    """Read zip central directories to get uncompressed sizes for ETA."""
    per_zip = {}
    total_uncompressed = 0
    total_compressed = 0
    for z in zip_paths:
        with zipfile.ZipFile(z) as zf:
            infos = zf.infolist()
            uncompressed = sum(i.file_size for i in infos if not i.is_dir())
            compressed = sum(i.compress_size for i in infos)
        per_zip[z] = {"entries": len(infos), "uncompressed": uncompressed, "compressed": compressed}
        total_uncompressed += uncompressed
        total_compressed += compressed
    return per_zip, total_uncompressed, total_compressed


def main():
    script_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="Merge Google Takeout zips into one Takeout folder, one zip at a time.")
    parser.add_argument("--dir", default=str(script_dir), help="Folder containing the takeout-*.zip files (default: script's folder)")
    parser.add_argument("--keep-zips", action="store_true", help="Do not delete each zip after it has been merged")
    args = parser.parse_args()

    base = Path(args.dir).expanduser().resolve()
    if not base.is_dir():
        sys.exit(f"Directory not found: {base}")

    zips = sorted(p for p in base.iterdir() if p.is_file() and p.suffix.lower() == ".zip" and p.name.lower().startswith("takeout"))
    if not zips:
        sys.exit(f"No takeout-*.zip files found in {base}")

    staging = base / STAGING_NAME
    final_root = base  # staging contains "Takeout/..." and is merged into base

    print(f"Source folder : {base}")
    print(f"Destination   : {base / 'Takeout'}")
    print(f"Zips to merge : {len(zips)}")
    print("Scanning zip contents for size estimate (reads only zip indexes)...")
    try:
        per_zip, total_uncompressed, total_compressed = scan_zips(zips)
    except zipfile.BadZipFile as e:
        sys.exit(f"Bad zip file: {e}")

    free = shutil.disk_usage(base).free
    print(
        f"Total to extract: {human_bytes(total_uncompressed)} "
        f"(zips: {human_bytes(total_compressed)}), free space: {human_bytes(free)}"
    )
    if not args.keep_zips:
        print("Each zip will be deleted after it has been successfully merged.")
    print("Press Ctrl+C to stop safely (the current zip will not be deleted).\n", flush=True)

    # Clean up leftovers from a previous interrupted run.
    if staging.exists():
        print("Removing leftover staging folder from a previous run...", flush=True)
        shutil.rmtree(staging)

    progress = Progress(total_uncompressed, len(zips), total_compressed)
    grand_moved = grand_dups = grand_renamed = 0
    run_start = time.monotonic()

    try:
        for idx, zip_path in enumerate(zips, start=1):
            info = per_zip[zip_path]
            zip_bytes = info["uncompressed"]

            free = shutil.disk_usage(base).free
            if free < zip_bytes + FREE_SPACE_MARGIN:
                sys.exit(
                    f"\nNot enough free space for {zip_path.name}: need ~{human_bytes(zip_bytes)} "
                    f"(+{human_bytes(FREE_SPACE_MARGIN)} margin), only {human_bytes(free)} free."
                )

            progress.start_zip(idx, zip_path.name, zip_bytes)
            progress.render(force=True)
            zip_start = time.monotonic()

            # 1. Extract into staging
            staging.mkdir(parents=True, exist_ok=True)
            extract_zip(zip_path, staging, progress)

            # 2. Merge staging into final Takeout folder
            progress.set_phase("merging")
            stats = {"files_moved": 0, "dirs_moved": 0, "dups_skipped": 0, "renamed": 0}
            merge_tree(staging, final_root, stats)

            # 3. Delete the zip (only after extraction + merge succeeded)
            deleted = False
            if not args.keep_zips:
                progress.set_phase("deleting zip")
                zip_path.unlink()
                deleted = True

            progress.finish_line()

            elapsed_zip = max(time.monotonic() - zip_start, 1e-6)
            free_after = shutil.disk_usage(base).free
            grand_moved += stats["files_moved"]
            grand_dups += stats["dups_skipped"]
            grand_renamed += stats["renamed"]
            print(
                f"Done {idx}/{len(zips)}: {zip_path.name} — "
                f"{human_bytes(zip_bytes)} in {human_time(elapsed_zip)} "
                f"({human_bytes(zip_bytes / elapsed_zip)}/s) | "
                f"moved {stats['files_moved']} files, "
                f"skipped {stats['dups_skipped']} duplicates, "
                f"renamed {stats['renamed']} conflicts"
                + (", zip deleted" if deleted else ", zip kept")
                + f" | free space: {human_bytes(free_after)}",
                flush=True,
            )
    except KeyboardInterrupt:
        progress.finish_line()
        print("\nInterrupted. Current zip was NOT deleted (if it still exists, just re-run to continue).")
        shutil.rmtree(staging, ignore_errors=True)
        sys.exit(130)
    except Exception:
        progress.finish_line()
        shutil.rmtree(staging, ignore_errors=True)
        raise

    shutil.rmtree(staging, ignore_errors=True)
    total_elapsed = time.monotonic() - run_start
    print(
        f"\nAll done in {human_time(total_elapsed)}. "
        f"Merged into: {base / 'Takeout'} "
        f"(moved {grand_moved} files, skipped {grand_dups} duplicates, renamed {grand_renamed} conflicts)."
    )


if __name__ == "__main__":
    main()
