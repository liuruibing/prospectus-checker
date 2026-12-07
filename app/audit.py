from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from threading import RLock
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.chmod(0o600)
    os.replace(temporary, path)


class TaskAuditStore:
    """Local, human-readable audit records for background comparison jobs."""

    SUMMARY_VERSION = 4

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().resolve()
        self._lock = RLock()
        self._summary_cache: dict[str, dict[str, Any]] | None = None
        self._summary_mtimes: dict[str, int] = {}
        self._summary_root_mtime_ns: int | None = None

    def _index_path(self) -> Path:
        return self.root / "_summary_index.json"

    def _write_summary_index(self) -> None:
        if self._summary_cache is None or not self.root.exists():
            return
        payload = {
            "version": self.SUMMARY_VERSION,
            "entries": {
                task_id: {
                    "mtime_ns": self._summary_mtimes.get(task_id, 0),
                    "summary": summary,
                }
                for task_id, summary in self._summary_cache.items()
            },
        }
        _atomic_json(self._index_path(), payload)

    def _root_mtime_ns(self) -> int | None:
        try:
            return self.root.stat().st_mtime_ns
        except OSError:
            return None

    def _set_cached_summary(self, task_id: str, summary: dict[str, Any]) -> None:
        if self._summary_cache is not None:
            clean = dict(summary)
            clean.pop("_summary_version", None)
            if clean.get("job_id"):
                self._summary_cache[task_id] = clean
                try:
                    self._summary_mtimes[task_id] = self.task_dir(task_id).stat().st_mtime_ns
                except OSError:
                    self._summary_mtimes.pop(task_id, None)
            self._summary_root_mtime_ns = self._root_mtime_ns()

    def task_dir(self, task_id: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", task_id):
            raise ValueError("TASK_ID_INVALID")
        return self.root / task_id

    def create_task(
        self,
        task_id: str,
        job: dict[str, Any],
        documents: dict[str, tuple[str, bytes]],
        runtime: dict[str, Any],
    ) -> None:
        job["owner_pid"] = os.getpid()
        directory = self.task_dir(task_id)
        with self._lock:
            directory.mkdir(parents=True, exist_ok=False, mode=0o700)
            directory.chmod(0o700)
            document_meta = {}
            for role, (filename, content) in documents.items():
                relative = f"inputs/{role}.pdf"
                target = directory / relative
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                target.parent.chmod(0o700)
                target.write_bytes(content)
                target.chmod(0o600)
                document_meta[role] = {
                    "filename": Path(filename).name,
                    "stored_as": relative,
                    "size_bytes": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            metadata = {
                "task_id": task_id,
                "created_at": job.get("created_at") or _now(),
                "owner_id": None,
                "workflow_id": job.get("workflow_id", "prospectus-periodic-comparison"),
                "runtime": runtime,
                "documents": document_meta,
                "storage": "local filesystem",
            }
            _atomic_json(directory / "metadata.json", metadata)
            _atomic_json(directory / "job.json", job)
            summary = self.summarize(job, metadata)
            _atomic_json(directory / "summary.json", summary)
            self._set_cached_summary(task_id, summary)
        self.record_event(task_id, "task_created", {"status": job.get("status"), "stage": job.get("stage")})

    def save_job(self, task_id: str, job: dict[str, Any]) -> None:
        with self._lock:
            _atomic_json(self.task_dir(task_id) / "job.json", job)
            summary = self.summarize(job)
            _atomic_json(self.task_dir(task_id) / "summary.json", summary)
            self._set_cached_summary(task_id, summary)

    def summarize(self, job: dict[str, Any], metadata: dict | None = None) -> dict:
        fields = ("job_id", "run_id", "workflow_id", "historical", "status", "stage", "message", "created_at", "started_at", "updated_at", "completed_at", "steps", "error")
        summary = {key: job.get(key) for key in fields}
        summary["_summary_version"] = self.SUMMARY_VERSION
        if summary["workflow_id"] == "historical-performance-verification":
            summary["workflow_id"] = "prospectus-periodic-comparison"
            summary["legacy_performance_result"] = True
        result = job.get("result") or {}
        preflight = result.get("preflight") or {}
        documents = result.get("documents") or {}
        names = dict(job.get("document_names") or {})
        if not names:
            if metadata is None:
                try:
                    metadata = json.loads((self.task_dir(job["job_id"]) / "metadata.json").read_text(encoding="utf-8"))
                except (OSError, ValueError, KeyError):
                    metadata = {}
            names = {role: value.get("filename") for role, value in (metadata.get("documents") or {}).items()}
        for role, document in documents.items():
            if document.get("filename"):
                names[role] = document["filename"]
        document_dates = {}
        document_roles = ["prospectus", "periodic_report", "product_summary", "previous_product_summary"]
        document_roles.extend(role for role in names if role.startswith(("historical_report_", "summary_report_")))
        for role in dict.fromkeys(document_roles):
            preflight_info = preflight.get(role) or (preflight.get("documents") or {}).get(role) or {}
            document_info = (documents.get(role) or {}).get("document_info") or {}
            interval = (
                preflight_info.get("display_date_interval")
                or document_info.get("display_date_interval")
                or preflight_info.get("date_interval")
                or document_info.get("date_interval")
            )
            if not isinstance(interval, dict) and (role == "periodic_report" or role.startswith(("historical_report_", "summary_report_"))):
                period_end = document_info.get("period_end")
                if period_end:
                    interval = {"start": period_end, "end": period_end}
            if isinstance(interval, dict) and interval.get("start"):
                document_dates[role] = {
                    "label": (
                        preflight_info.get("display_date_label")
                        or document_info.get("display_date_label")
                        or preflight_info.get("date_label")
                        or document_info.get("date_label")
                    ),
                    "start": interval.get("start"),
                    "end": interval.get("end") or interval.get("start"),
                }
        identity_role = "product_summary" if job.get("workflow_id") == "product-summary-verification" else "prospectus"
        info = (documents.get(identity_role) or {}).get("document_info") or preflight.get(identity_role) or preflight.get("prospectus") or {}
        unresolved_count = result.get("unresolved_count")
        if unresolved_count is None and isinstance(result.get("modules"), list):
            unresolved_count = 0
            for module in result["modules"]:
                diffs = module.get("differences") or []
                unresolved_diffs = sum(
                    item.get("status") in {"UNRESOLVED", "UNRESOLVED_ROW_IDENTITY", "UNRESOLVED_STRUCTURE", "NOT_CHECKED"}
                    for item in diffs
                )
                if unresolved_diffs:
                    unresolved_count += unresolved_diffs
                elif module.get("status") not in {None, "MATCH", "NOT_APPLICABLE", "MISMATCH", "MISSING_ROW", "MISSING_FIELD", "MISSING_MODULE", "RANK_ORDER_CHANGED"}:
                    unresolved_count += 1
        summary.update(document_names=names, document_dates=document_dates, fund_name=info.get("fund_name"), fund_code=info.get("fund_code"),
                       result_status=result.get("status"), difference_count=result.get("difference_count"),
                       unresolved_count=unresolved_count, not_checked_count=result.get("not_checked_count"),
                       preflight_blocked=bool(preflight.get("blocked")), preflight_message=preflight.get("message"))
        return summary

    def job_summaries(self) -> list[dict[str, Any]]:
        with self._lock:
            root_mtime_ns = self._root_mtime_ns()
            if self._summary_cache is None or self._summary_root_mtime_ns != root_mtime_ns:
                seed_entries: dict[str, dict[str, Any]] = {}
                if self._summary_cache is not None:
                    seed_entries = {
                        tid: {"mtime_ns": self._summary_mtimes.get(tid), "summary": summary}
                        for tid, summary in self._summary_cache.items()
                    }
                else:
                    index_path = self._index_path()
                    if index_path.is_file():
                        try:
                            index_payload = json.loads(index_path.read_text(encoding="utf-8"))
                            if index_payload.get("version") == self.SUMMARY_VERSION and isinstance(index_payload.get("entries"), dict):
                                seed_entries = index_payload["entries"]
                        except (OSError, ValueError, TypeError):
                            seed_entries = {}

                cache: dict[str, dict[str, Any]] = {}
                mtimes: dict[str, int] = {}
                dirty = not self._index_path().is_file()
                seen_ids: set[str] = set()
                if self.root.exists():
                    for entry in self.root.iterdir():
                        if not entry.is_dir():
                            continue
                        task_id = entry.name
                        seen_ids.add(task_id)
                        job_path = entry / "job.json"
                        if not job_path.is_file():
                            continue
                        try:
                            dir_mtime_ns = entry.stat().st_mtime_ns
                        except OSError:
                            continue
                        seeded = seed_entries.get(task_id)
                        if (
                            isinstance(seeded, dict)
                            and seeded.get("mtime_ns") == dir_mtime_ns
                            and isinstance(seeded.get("summary"), dict)
                            and seeded["summary"].get("job_id")
                        ):
                            cache[task_id] = dict(seeded["summary"])
                            mtimes[task_id] = dir_mtime_ns
                            continue
                        dirty = True
                        summary_path = entry / "summary.json"
                        try:
                            if summary_path.exists() and summary_path.stat().st_mtime_ns >= job_path.stat().st_mtime_ns:
                                summary = json.loads(summary_path.read_text(encoding="utf-8"))
                            else:
                                summary = {}
                            if summary.get("_summary_version") != self.SUMMARY_VERSION:
                                summary = self.summarize(json.loads(job_path.read_text(encoding="utf-8")))
                                _atomic_json(summary_path, summary)
                                dir_mtime_ns = entry.stat().st_mtime_ns
                            if summary.get("job_id"):
                                clean = dict(summary)
                                clean.pop("_summary_version", None)
                                cache[task_id] = clean
                                mtimes[task_id] = dir_mtime_ns
                        except (OSError, ValueError, TypeError, AttributeError):
                            continue
                if set(seed_entries.keys()) != seen_ids:
                    dirty = True
                self._summary_cache = cache
                self._summary_mtimes = mtimes
                if dirty and self.root.exists():
                    try:
                        self._write_summary_index()
                    except OSError:
                        pass
                self._summary_root_mtime_ns = self._root_mtime_ns()
            summaries = [dict(item) for item in self._summary_cache.values()]
        return sorted(summaries, key=lambda job: (str(job.get("created_at") or ""), job["job_id"]), reverse=True)

    def record_event(self, task_id: str, event: str, details: dict[str, Any] | None = None) -> None:
        record = {"timestamp": _now(), "event": event, "details": details or {}}
        directory = self.task_dir(task_id)
        with self._lock:
            directory.mkdir(parents=True, exist_ok=True)
            directory.chmod(0o700)
            events_path = directory / "events.jsonl"
            with events_path.open("a", encoding="utf-8") as output:
                output.write(json.dumps(record, ensure_ascii=False) + "\n")
            events_path.chmod(0o600)

    def write_artifact(self, task_id: str, relative_path: str, value: Any) -> str:
        relative = PurePosixPath(relative_path)
        if relative.is_absolute() or not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
            raise ValueError("TASK_ARTIFACT_PATH_INVALID")
        directory = self.task_dir(task_id)
        target = (directory / Path(*relative.parts)).resolve()
        if directory not in target.parents:
            raise ValueError("TASK_ARTIFACT_PATH_INVALID")
        with self._lock:
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            target.parent.chmod(0o700)
            if isinstance(value, bytes):
                temporary = target.with_suffix(target.suffix + ".tmp")
                temporary.write_bytes(value)
                temporary.chmod(0o600)
                os.replace(temporary, target)
            elif isinstance(value, str):
                temporary = target.with_suffix(target.suffix + ".tmp")
                temporary.write_text(value, encoding="utf-8")
                temporary.chmod(0o600)
                os.replace(temporary, target)
            else:
                _atomic_json(target, value)
        return relative.as_posix()

    def load_job(self, task_id: str) -> dict[str, Any] | None:
        path = self.task_dir(task_id) / "job.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def recover_interrupted_tasks(self, active_ids: set[str] | None = None) -> list[str]:
        """Mark stale queued/running tasks left behind by a prior process crash/restart as interrupted."""
        recovered: list[str] = []
        active = set(active_ids or ())
        with self._lock:
            if not self.root.exists():
                return recovered
            now = _now()
            for job_path in self.root.glob("*/job.json"):
                task_id = job_path.parent.name
                if task_id in active:
                    continue
                summary_path = job_path.with_name("summary.json")
                try:
                    if summary_path.exists() and summary_path.stat().st_mtime_ns >= job_path.stat().st_mtime_ns:
                        summary = json.loads(summary_path.read_text(encoding="utf-8"))
                        if summary.get("_summary_version") == self.SUMMARY_VERSION and summary.get("status") not in {"queued", "running"}:
                            continue
                    job = json.loads(job_path.read_text(encoding="utf-8"))
                except (OSError, ValueError, TypeError):
                    continue
                if job.get("status") not in {"queued", "running"}:
                    continue
                steps = dict(job.get("steps") or {})
                for step, step_status in steps.items():
                    if step_status in {"queued", "running"}:
                        steps[step] = "interrupted"
                job.update({
                    "status": "failed",
                    "stage": "interrupted",
                    "message": "服务重启导致任务中断",
                    "steps": steps,
                    "error": "服务重启，后台核对已中断",
                    "completed_at": now,
                    "updated_at": now,
                })
                _atomic_json(job_path, job)
                summary = self.summarize(job)
                _atomic_json(summary_path, summary)
                self._set_cached_summary(task_id, summary)
                self.record_event(task_id, "job_interrupted_on_startup", {"recovered_at": now})
                recovered.append(task_id)
        return recovered

    def delete_task(self, task_id: str) -> bool:
        directory = self.task_dir(task_id)
        with self._lock:
            if not directory.exists():
                return False
            shutil.rmtree(directory)
            if self._summary_cache is not None:
                self._summary_cache.pop(task_id, None)
                self._summary_mtimes.pop(task_id, None)
                self._summary_root_mtime_ns = self._root_mtime_ns()
            return True

    def recent_jobs(self, limit: int) -> list[dict[str, Any]]:
        if limit <= 0 or not self.root.exists():
            return []
        jobs = []
        for summary in self.job_summaries()[:limit]:
            job = self.load_job(str(summary["job_id"]))
            if job is not None:
                jobs.append(job)
        return jobs

    def task_trace(self, task_id: str) -> dict[str, Any] | None:
        directory = self.task_dir(task_id)
        metadata_path = directory / "metadata.json"
        if not metadata_path.is_file():
            return None
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        events = []
        events_path = directory / "events.jsonl"
        if events_path.is_file():
            for line in events_path.read_text(encoding="utf-8").splitlines():
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        artifacts = []
        for path in sorted(directory.rglob("*")):
            if not path.is_file() or path.name.endswith(".tmp") or path.name == "job.json":
                continue
            artifacts.append({
                "path": path.relative_to(directory).as_posix(),
                "size_bytes": path.stat().st_size,
            })
        try:
            job = json.loads((directory / "job.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            job = None
        return {"task": metadata, "job": job, "events": events, "artifacts": artifacts}

    def artifact_path(self, task_id: str, relative_path: str) -> Path | None:
        directory = self.task_dir(task_id)
        relative = PurePosixPath(relative_path)
        if relative.is_absolute() or not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
            raise ValueError("TASK_ARTIFACT_PATH_INVALID")
        path = (directory / Path(*relative.parts)).resolve()
        if directory not in path.parents or not path.is_file():
            return None
        return path
