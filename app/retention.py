"""Disk retention helpers for task artifacts and parsed PDF caches."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any


def _entry_size_bytes(path: Path) -> int:
    try:
        if path.is_file() or path.is_symlink():
            return path.stat(follow_symlinks=False).st_size
    except OSError:
        return 0
    total = 0
    for dirpath, _, filenames in os.walk(path, followlinks=False):
        for filename in filenames:
            try:
                total += (Path(dirpath) / filename).stat(follow_symlinks=False).st_size
            except OSError:
                continue
    return total


def _remove_entry(path: Path) -> bool:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _is_active_task(task_dir: Path) -> bool:
    job_file = task_dir / "job.json"
    if not job_file.is_file():
        return False
    try:
        payload = json.loads(job_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(payload, dict) and payload.get("status") in {"queued", "running"}


def cleanup_expired_tasks(
    task_root: Path,
    retention_days: int,
    *,
    dry_run: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Delete finished task directories older than retention_days."""
    if retention_days <= 0 or not task_root.exists():
        return {"deleted": [], "skipped_active": 0, "freed_bytes": 0}
    cutoff = (time.time() if now is None else float(now)) - retention_days * 86400
    deleted: list[str] = []
    skipped_active = 0
    freed_bytes = 0
    for entry in sorted(task_root.iterdir(), key=lambda p: p.name):
        try:
            if not entry.is_dir() or entry.is_symlink():
                continue
            if _is_active_task(entry):
                skipped_active += 1
                continue
            ref_file = entry / "job.json"
            mtime = (ref_file if ref_file.is_file() else entry).stat().st_mtime
            if mtime >= cutoff:
                continue
            size = _entry_size_bytes(entry)
            if dry_run or _remove_entry(entry):
                deleted.append(entry.name)
                freed_bytes += size
        except OSError:
            continue
    return {"deleted": deleted, "skipped_active": skipped_active, "freed_bytes": freed_bytes}


def cleanup_directory_by_size(
    cache_root: Path,
    max_mb: int,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Evict oldest cache entries when cache_root exceeds max_mb MiB."""
    if max_mb <= 0 or not cache_root.exists():
        return {"deleted": [], "freed_bytes": 0, "remaining_bytes": 0}
    limit_bytes = max_mb * 1024 * 1024
    entries: list[tuple[float, Path, int]] = []
    total_bytes = 0
    for entry in cache_root.iterdir():
        try:
            mtime = entry.stat(follow_symlinks=False).st_mtime
            size = _entry_size_bytes(entry)
        except OSError:
            continue
        entries.append((mtime, entry, size))
        total_bytes += size
    if total_bytes <= limit_bytes:
        return {"deleted": [], "freed_bytes": 0, "remaining_bytes": total_bytes}
    entries.sort(key=lambda item: item[0])
    deleted: list[str] = []
    freed_bytes = 0
    for _, entry, size in entries:
        if total_bytes <= limit_bytes:
            break
        if dry_run or _remove_entry(entry):
            deleted.append(entry.name)
            freed_bytes += size
            total_bytes -= size
    return {"deleted": deleted, "freed_bytes": freed_bytes, "remaining_bytes": max(0, total_bytes)}


def _env_nonneg_int(name: str, default: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def run_retention_from_env(
    root: Path,
    *,
    task_root: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run task and PDF cache retention using environment thresholds (0 disables)."""
    task_days = _env_nonneg_int("PROSPECTUS_TASK_RETENTION_DAYS", 0)
    pdf_cache_max_mb = _env_nonneg_int("PROSPECTUS_PDF_CACHE_MAX_MB", 0)
    resolved_task_root = task_root
    if resolved_task_root is None:
        raw_dir = Path(os.getenv("PROSPECTUS_TASK_LOG_DIR", str(root / "var" / "tasks"))).expanduser()
        resolved_task_root = raw_dir if raw_dir.is_absolute() else root / raw_dir
    return {
        "tasks": cleanup_expired_tasks(resolved_task_root, task_days, dry_run=dry_run),
        "pdf_markdown": cleanup_directory_by_size(
            root / "var" / "pdf_markdown", pdf_cache_max_mb, dry_run=dry_run,
        ),
    }


def _main() -> None:
    parser = argparse.ArgumentParser(description="Clean expired tasks and oversized PDF caches.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--task-days", type=int, default=_env_nonneg_int("PROSPECTUS_TASK_RETENTION_DAYS", 0))
    parser.add_argument("--pdf-cache-max-mb", type=int, default=_env_nonneg_int("PROSPECTUS_PDF_CACHE_MAX_MB", 0))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    task_dir = args.root / "var" / "tasks"
    result = {
        "dry_run": args.dry_run,
        "tasks": cleanup_expired_tasks(task_dir, args.task_days, dry_run=args.dry_run),
        "pdf_markdown": cleanup_directory_by_size(
            args.root / "var" / "pdf_markdown", args.pdf_cache_max_mb, dry_run=args.dry_run,
        ),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _main()
