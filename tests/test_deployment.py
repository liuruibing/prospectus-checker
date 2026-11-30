import json
import os
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app import main as app_main
from app.retention import cleanup_directory_by_size, cleanup_expired_tasks


def test_cleanup_expired_tasks_preserves_active_and_recent_tasks(tmp_path):
    old_done = tmp_path / "task_old_done"
    old_running = tmp_path / "task_old_running"
    recent_done = tmp_path / "task_recent_done"
    for d in (old_done, old_running, recent_done):
        d.mkdir()
        (d / "payload.bin").write_bytes(b"x" * 1024)

    now = time.time()
    old_ts = now - 40 * 86400
    recent_ts = now - 2 * 86400

    (old_done / "job.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    os.utime(old_done / "job.json", (old_ts, old_ts))

    (old_running / "job.json").write_text(json.dumps({"status": "running"}), encoding="utf-8")
    os.utime(old_running / "job.json", (old_ts, old_ts))

    (recent_done / "job.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    os.utime(recent_done / "job.json", (recent_ts, recent_ts))

    dry = cleanup_expired_tasks(tmp_path, retention_days=30, dry_run=True, now=now)
    assert dry["deleted"] == ["task_old_done"]
    assert dry["skipped_active"] == 1
    assert old_done.exists()

    actual = cleanup_expired_tasks(tmp_path, retention_days=30, dry_run=False, now=now)
    assert actual["deleted"] == ["task_old_done"]
    assert actual["freed_bytes"] >= 1024
    assert not old_done.exists()
    assert old_running.exists()
    assert recent_done.exists()


def test_cleanup_directory_by_size_evicts_oldest_first(tmp_path):
    now = time.time()
    for index, age_days in enumerate((30, 20, 5), start=1):
        entry = tmp_path / f"cache_{index}"
        entry.mkdir()
        (entry / "data.bin").write_bytes(b"a" * (600 * 1024))
        ts = now - age_days * 86400
        os.utime(entry, (ts, ts))

    dry = cleanup_directory_by_size(tmp_path, max_mb=1, dry_run=True)
    assert dry["deleted"] == ["cache_1", "cache_2"]
    assert (tmp_path / "cache_1").exists()

    actual = cleanup_directory_by_size(tmp_path, max_mb=1, dry_run=False)
    assert actual["deleted"] == ["cache_1", "cache_2"]
    assert not (tmp_path / "cache_1").exists()
    assert not (tmp_path / "cache_2").exists()
    assert (tmp_path / "cache_3").exists()


def test_app_health_and_static_cache_headers():
    with TestClient(app_main.app) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        static_resp = client.get("/static/index.html")
        assert static_resp.status_code == 200
        assert static_resp.headers.get("cache-control") == "public, max-age=86400"

        home = client.get("/")
        assert home.status_code == 200
        assert home.headers.get("cache-control") == "no-cache"
