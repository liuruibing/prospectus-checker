from collections import OrderedDict
import json

from fastapi.testclient import TestClient
import pymupdf as fitz

from app import main
from app.audit import TaskAuditStore


def test_other_service_recovery_keeps_live_owner_and_recovers_dead_owner(tmp_path, monkeypatch):
    import os
    store = TaskAuditStore(tmp_path / 'tasks')
    monkeypatch.setattr(main, 'AUDIT_STORE', store)
    monkeypatch.setattr(main, 'JOBS', {})
    for task_id in ('live_owner_123', 'dead_owner_123'):
        job = {'job_id': task_id, 'status': 'running', 'steps': {'comparison': 'running'}}
        store.create_task(task_id, job, {}, {})
    real_kill = os.kill
    def check_owner(pid, signal):
        if pid == 999999999:
            raise ProcessLookupError()
        return real_kill(pid, signal)
    dead = store.load_job('dead_owner_123')
    dead['owner_pid'] = 999999999
    store.save_job('dead_owner_123', dead)
    monkeypatch.setattr(main.os, 'kill', check_owner)
    main._recover_interrupted_jobs()
    assert store.load_job('live_owner_123')['status'] == 'running'
    assert store.load_job('dead_owner_123')['status'] == 'failed'


def test_job_history_and_artifact_endpoints_survive_process_memory_reset(tmp_path, monkeypatch):
    store = TaskAuditStore(tmp_path / "tasks")
    task_id = "history_task_123456"
    job = {
        "job_id": task_id,
        "run_id": task_id,
        "status": "completed",
        "stage": "completed",
        "created_at": "2026-11-05T00:00:00+00:00",
        "result": {"difference_count": 1},
    }
    store.create_task(
        task_id,
        job,
        {"prospectus": ("prospectus.pdf", b"%PDF-test")},
        {"provider": "TestProvider", "model": "test"},
    )
    store.write_artifact(task_id, "prospectus/model_response.txt", "raw model text")
    monkeypatch.setattr(main, "AUDIT_STORE", store)

    client = TestClient(main.app)
    listed = client.get("/api/jobs").json()["jobs"]
    assert listed[0]["job_id"] == task_id
    assert client.get(f"/api/jobs/{task_id}").json()["result"] == {"difference_count": 1}

    trace = client.get(f"/api/jobs/{task_id}/trace").json()
    assert trace["task"]["task_id"] == task_id
    assert any(item["path"] == "prospectus/model_response.txt" for item in trace["artifacts"])
    artifact = client.get(f"/api/jobs/{task_id}/artifacts/prospectus/model_response.txt")
    assert artifact.text == "raw model text"


def test_historical_pdf_page_renders_from_task_storage_after_preview_cache_is_lost(tmp_path, monkeypatch):
    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 72), "历史任务 PDF 页面")
    pdf_content = document.tobytes()
    document.close()

    store = TaskAuditStore(tmp_path / "tasks")
    task_id = "pdf_preview_task_12345"
    job = {
        "job_id": task_id,
        "run_id": task_id,
        "status": "completed",
        "stage": "completed",
        "created_at": "2026-11-05T00:00:00+00:00",
        "result": {
            "documents": {
                "prospectus": {
                    "filename": "prospectus.pdf",
                    "page_count": 1,
                    "preview_id": "expired-preview-id",
                },
            },
        },
    }
    store.create_task(
        task_id,
        job,
        {"prospectus": ("prospectus.pdf", pdf_content)},
        {"provider": "TestProvider", "model": "test"},
    )
    monkeypatch.setattr(main, "AUDIT_STORE", store)
    monkeypatch.setattr(main, "PREVIEW_PDFS", {})
    client = TestClient(main.app)

    result = client.get(f"/api/jobs/{task_id}").json()["result"]
    assert result["documents"]["prospectus"]["task_id"] == task_id

    image = client.get(f"/api/jobs/{task_id}/documents/prospectus/pages/1/image")
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/png"
    assert image.content.startswith(b"\x89PNG\r\n\x1a\n")


def test_historical_report_roles_render_from_task_storage(tmp_path, monkeypatch):
    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 72), "第四季度报告")
    pdf_content = document.tobytes()
    document.close()
    task_id = "historical_pdf_task_12345"
    store = TaskAuditStore(tmp_path / "tasks")
    store.create_task(task_id, {
        "job_id": task_id, "run_id": task_id, "status": "completed", "stage": "completed",
        "workflow_id": "historical-performance-verification", "created_at": "2026-11-19T00:00:00+00:00",
        "document_names": {"prospectus": "招募说明书.pdf", "historical_report_001": "2025年第4季度报告.pdf"},
        "result": {"documents": {"prospectus": {"filename": "招募说明书.pdf", "page_count": 1},
                                  "historical_report_001": {"filename": "2025年第4季度报告.pdf", "page_count": 1}}},
    }, {"prospectus": ("招募说明书.pdf", pdf_content), "historical_report_001": ("2025年第4季度报告.pdf", pdf_content)}, {})
    monkeypatch.setattr(main, "AUDIT_STORE", store)
    response = TestClient(main.app).get(f"/api/jobs/{task_id}/documents/historical_report_001/pages/1/image")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"


def test_historical_job_submission_is_removed_from_public_entrypoints():
    document = fitz.open()
    document.new_page().insert_text((72, 72), "样本 PDF")
    pdf_content = document.tobytes()
    document.close()
    response = TestClient(main.app).post("/api/historical-performance/jobs", files=[
        ("prospectus", ("招募说明书.pdf", pdf_content, "application/pdf")),
        ("periodic_reports", ("2024年第4季度报告.pdf", pdf_content, "application/pdf")),
    ])
    assert response.status_code == 404
    assert {item["id"] for item in TestClient(main.app).get("/v1/workflows").json()["workflows"]} == {
        "prospectus-periodic-comparison", "product-summary-verification",
    }


def test_single_report_legacy_rerun_uses_regular_comparison_workflow(tmp_path, monkeypatch):
    store = TaskAuditStore(tmp_path / "tasks")
    pdf_content = b"%PDF-1.4 legacy test"
    task_id = "legacy_single_report_123"
    store.create_task(task_id, {
        "job_id": task_id, "run_id": task_id, "status": "completed", "stage": "completed",
        "workflow_id": "historical-performance-verification", "created_at": "2026-11-19T00:00:00+00:00",
        "document_names": {"prospectus": "招募说明书.pdf", "historical_report_001": "2024年年报.pdf"},
    }, {"prospectus": ("招募说明书.pdf", pdf_content), "historical_report_001": ("2024年年报.pdf", pdf_content)}, {})
    monkeypatch.setattr(main, "AUDIT_STORE", store)
    monkeypatch.setattr(main, "JOBS", {})
    calls = []

    async def regular_workflow(prospectus, periodic_report, force_refresh=False):
        calls.append((prospectus.filename, periodic_report.filename, force_refresh))
        return {"job_id": "new_regular_task", "workflow_id": "prospectus-periodic-comparison"}

    monkeypatch.setattr(main, "create_comparison_job", regular_workflow)
    response = TestClient(main.app).post(f"/api/jobs/{task_id}/rerun")
    assert response.status_code == 202
    assert calls == [("招募说明书.pdf", "2024年年报.pdf", True)]


def test_task_query_covers_all_history_and_supports_filters_and_pagination(tmp_path, monkeypatch):
    store = TaskAuditStore(tmp_path / "tasks")
    for index in range(105):
        task_id = f"task_history_{index:04d}"
        job = {"job_id": task_id, "status": "failed" if index == 0 else "completed",
               "created_at": "2026-11-05T16:15:00+00:00" if index == 0 else "2026-11-06T02:00:00+00:00",
               "error": "测试失败原因" if index == 0 else None,
               "result": None if index == 0 else {"status": "MATCH", "difference_count": 0}}
        store.create_task(task_id, job, {"prospectus": (f"基金{index}招募书.pdf", b"pdf"),
                                       "periodic_report": ("定期报告.pdf", b"pdf")}, {})
    # Older task directories have only metadata and job files.
    (store.task_dir("task_history_0000") / "summary.json").unlink()
    monkeypatch.setattr(main, "AUDIT_STORE", store)
    monkeypatch.setattr(main, "JOBS", {})
    client = TestClient(main.app)
    response = client.get("/api/tasks", params={"page": 11, "page_size": 10}).json()
    assert response["total"] == 105 and len(response["tasks"]) == 5
    failed = client.get("/api/tasks", params={"q": "task_history_0000", "status": "failed",
                                             "start_date": "2026-11-06", "end_date": "2026-11-06"}).json()
    assert failed["total"] == 1
    row = failed["tasks"][0]
    assert row["document_names"]["prospectus"] == "基金0招募书.pdf"
    assert row["error"] == "测试失败原因" and "result" not in row
    assert client.get("/api/tasks", params={"q": "基金104招募书"}).json()["total"] == 1
    assert client.get("/api/tasks", params={"result_status": "MATCH"}).json()["total"] == 104
    assert client.get("/api/tasks", params={"q": "不存在"}).json()["total"] == 0
    assert client.get("/api/tasks", params={"page": 0}).status_code == 422
    assert client.get("/api/tasks", params={"start_date": "2026-11-07", "end_date": "2026-11-06"}).status_code == 422
    assert client.get("/api/jobs/task_history_0000").json()["status"] == "failed"


def test_rerun_creates_new_job_id_from_stored_input_pdfs(tmp_path, monkeypatch):
    store = TaskAuditStore(tmp_path / "tasks")
    monkeypatch.setattr(main, "AUDIT_STORE", store)
    monkeypatch.setattr(main, "JOBS", {})
    monkeypatch.setattr(main, "JOB_TASKS", {})
    pdf_a = fitz.open()
    pdf_a.new_page()
    bytes_a = pdf_a.tobytes()
    pdf_a.close()
    original_job = {
        "job_id": "orig_task_1234",
        "workflow_id": "prospectus-periodic-comparison",
        "status": "completed",
        "document_names": {"prospectus": "样本招书.pdf", "periodic_report": "样本季报.pdf"},
        "created_at": "2026-11-11T00:00:00+00:00",
        "result": {"status": "UNRESOLVED", "difference_count": 0},
    }
    store.create_task(
        "orig_task_1234",
        original_job,
        {"prospectus": ("样本招书.pdf", bytes_a), "periodic_report": ("样本季报.pdf", bytes_a)},
        {},
    )
    captured = {}

    async def fake_create_comparison_job(prospectus, periodic_report, force_refresh=False):
        captured["prospectus_name"] = prospectus.filename
        captured["periodic_name"] = periodic_report.filename
        captured["prospectus_bytes"] = await prospectus.read()
        captured["force_refresh"] = force_refresh
        return {"job_id": "new_task_5678", "status": "queued", "workflow_id": "prospectus-periodic-comparison"}

    monkeypatch.setattr(main, "create_comparison_job", fake_create_comparison_job)
    client = TestClient(main.app)
    resp = client.post("/api/jobs/orig_task_1234/rerun")
    assert resp.status_code == 202
    assert resp.json()["job_id"] == "new_task_5678"
    assert captured["prospectus_name"] == "样本招书.pdf"
    assert captured["periodic_name"] == "样本季报.pdf"
    assert captured["prospectus_bytes"] == bytes_a
    assert captured["force_refresh"] is True
    assert client.post("/api/jobs/missing_task_999/rerun").status_code == 404


def test_intake_preview_suggest_and_submit_enforce_exact_portfolio_period_for_investment(monkeypatch):
    def make_pdf(*lines: str) -> bytes:
        doc = fitz.open()
        page = doc.new_page(width=600, height=900)
        for idx, line in enumerate(lines):
            page.insert_text((40, 50 + idx * 20), line, fontname="china-s", fontsize=11)
        data = doc.tobytes()
        doc.close()
        return data

    files_payload = [
        (
            "files",
            (
                "样本基金更新招募说明书.pdf",
                make_pdf(
                    "样本交易型开放式指数证券投资基金更新的招募说明书",
                    "二〇二六年一月",
                    "基金主代码：510100",
                    "投资组合报告截止日为2025年06月30日，本报告数据源于《样本基金2025年第2季度报告》。",
                ),
                "application/pdf",
            ),
        ),
        (
            "files",
            (
                "样本基金2025年第2季度报告.pdf",
                make_pdf(
                    "样本交易型开放式指数证券投资基金",
                    "2025年第2季度报告",
                    "2025年6月30日",
                    "基金主代码\n510100",
                    "送出日期：2025年7月21日",
                ),
                "application/pdf",
            ),
        ),
        (
            "files",
            (
                "样本基金2025年中期报告.pdf",
                make_pdf(
                    "样本交易型开放式指数证券投资基金",
                    "2025年中期报告",
                    "2025年6月30日",
                    "基金主代码\n510100",
                    "送出日期：2025年8月29日",
                ),
                "application/pdf",
            ),
        ),
        (
            "files",
            (
                "样本基金2025年第3季度报告.pdf",
                make_pdf(
                    "样本交易型开放式指数证券投资基金",
                    "2025年第3季度报告",
                    "2025年9月30日",
                    "基金主代码\n510100",
                    "送出日期：2025年10月28日",
                ),
                "application/pdf",
            ),
        ),
        (
            "files",
            (
                "样本基金2025年第4季度报告.pdf",
                make_pdf(
                    "样本交易型开放式指数证券投资基金",
                    "2025年第4季度报告",
                    "2025年12月31日",
                    "基金主代码\n510100",
                    "送出日期：2026年1月22日",
                ),
                "application/pdf",
            ),
        ),
        (
            "files",
            (
                "样本基金2025年年度报告.pdf",
                make_pdf(
                    "样本交易型开放式指数证券投资基金",
                    "2025年年度报告",
                    "2025年12月31日",
                    "基金主代码\n510100",
                    "送出日期：2026年3月31日",
                ),
                "application/pdf",
            ),
        ),
        (
            "files",
            (
                "样本基金产品资料概要更新.pdf",
                make_pdf(
                    "样本交易型开放式指数证券投资基金基金产品资料概要更新",
                    "编制日期：2026年1月26日",
                    "基金代码：510100",
                ),
                "application/pdf",
            ),
        ),
    ]

    class WrongAiProvider:
        async def generate_text(self, system_prompt: str, user_prompt: str) -> str:
            payload = json.loads(user_prompt)
            ai_calls.append(len(payload.get("core_documents", [])))
            matches = []
            for core in payload.get("core_documents", []):
                if core.get("role") == "prospectus":
                    matches.append({
                        "core_file_id": core["id"],
                        "periodic_file_id": doc_by_name["样本基金2025年第3季度报告.pdf"]["id"],
                        "same_product": True,
                        "confidence": 0.95,
                        "reason": "AI误配不同报告期末",
                    })
                else:
                    matches.append({
                        "core_file_id": core["id"],
                        "periodic_file_id": doc_by_name["样本基金2025年年度报告.pdf"]["id"],
                        "same_product": True,
                        "confidence": 0.95,
                        "reason": "AI误配晚于编制日期的年度报告",
                    })
            return json.dumps({"matches": matches}, ensure_ascii=False)

    doc_by_name = {}
    ai_calls = []
    monkeypatch.setattr(main, "INTAKE_BATCHES", OrderedDict())
    monkeypatch.setattr(main, "provider", WrongAiProvider())

    async def fake_compare(prospectus, periodic_report, force_refresh=False):
        return {"job_id": f"cmp_{periodic_report.filename}", "status": "queued"}

    async def fake_summary(product_summary, periodic_report, prospectus=None):
        return {"job_id": f"sum_{periodic_report.filename}", "status": "queued"}

    monkeypatch.setattr(main, "create_comparison_job", fake_compare)
    monkeypatch.setattr(main, "create_product_summary_job", fake_summary)

    client = TestClient(main.app)
    preview_resp = client.post("/api/intake/preview", files=files_payload)
    assert preview_resp.status_code == 200
    preview = preview_resp.json()
    doc_by_name = {doc["filename"]: doc for doc in preview["documents"]}

    pros = doc_by_name["样本基金更新招募说明书.pdf"]
    q2 = doc_by_name["样本基金2025年第2季度报告.pdf"]
    interim = doc_by_name["样本基金2025年中期报告.pdf"]
    q3 = doc_by_name["样本基金2025年第3季度报告.pdf"]
    q4 = doc_by_name["样本基金2025年第4季度报告.pdf"]
    annual = doc_by_name["样本基金2025年年度报告.pdf"]
    summary = doc_by_name["样本基金产品资料概要更新.pdf"]

    assert pros["role"] == "prospectus"
    assert pros["portfolio_period_end_interval"] == {"start": "2025-06-30", "end": "2025-06-30"}
    assert pros["portfolio_report_subtype"] == "quarterly"
    assert q4["report_send_date_interval"] == {"start": "2026-01-22", "end": "2026-01-22"}
    assert annual["report_send_date_interval"] == {"start": "2026-03-31", "end": "2026-03-31"}
    assert preview["suggested_matches"] == []

    # Verify AI suggestions violating portfolio_period_end or compiled_date >= report_send_date are blocked.
    unresolved_docs = {
        pros["id"]: {
            "id": pros["id"], "role": "prospectus", "filename": pros["filename"], "relative_path": pros["filename"],
            "metadata": {"fund_name": "招书未对齐名称", "portfolio_period_end_interval": pros["portfolio_period_end_interval"]},
        },
        summary["id"]: {
            "id": summary["id"], "role": "product_summary", "filename": summary["filename"], "relative_path": summary["filename"],
            "metadata": {"fund_name": "概要未对齐名称", "date_interval": summary["date_interval"]},
        },
        q3["id"]: {
            "id": q3["id"], "role": "periodic_report", "filename": q3["filename"], "relative_path": q3["filename"],
            "metadata": {"fund_name": "报告名称", "date_interval": q3["date_interval"], "report_send_date_interval": q3["report_send_date_interval"]},
        },
        annual["id"]: {
            "id": annual["id"], "role": "periodic_report", "filename": annual["filename"], "relative_path": annual["filename"],
            "metadata": {"fund_name": "报告名称", "date_interval": annual["date_interval"], "report_send_date_interval": annual["report_send_date_interval"]},
        },
    }
    import asyncio
    assert asyncio.run(main._suggest_intake_matches(unresolved_docs)) == []
    assert ai_calls == [2]

    # Reject investment submission with mismatched period_end (2025-06-30 vs 2025-09-30) and summary with compiled_date < report_send_date (2026-01-26 < 2026-03-31)
    bad_submit = client.post("/api/intake/submit", json={
        "batch_id": preview["batch_id"],
        "groups": [
            {
                "workflow": "investment",
                "core_file_id": pros["id"],
                "periodic_file_id": q3["id"],
            },
            {
                "workflow": "summary",
                "core_file_id": summary["id"],
                "periodic_file_id": annual["id"],
            },
        ],
    })
    assert bad_submit.status_code == 200
    bad_data = bad_submit.json()
    assert bad_data["jobs"] == []
    assert len(bad_data["errors"]) == 2
    assert "2025-06-30" in bad_data["errors"][0]["message"]
    assert "2025-09-30" in bad_data["errors"][0]["message"]
    assert "2026-01-26" in bad_data["errors"][1]["message"]
    assert "2026-03-31" in bad_data["errors"][1]["message"]

    # Accept matching same-period investment and summary compiled >= report_send_date (2026-01-26 >= 2026-01-22)
    good_submit = client.post("/api/intake/submit", json={
        "batch_id": preview["batch_id"],
        "groups": [
            {
                "workflow": "investment",
                "core_file_id": pros["id"],
                "periodic_file_id": interim["id"],
            },
            {
                "workflow": "summary",
                "core_file_id": summary["id"],
                "periodic_file_id": q4["id"],
            },
        ],
    })
    assert good_submit.status_code == 200
    good_data = good_submit.json()
    assert good_data["errors"] == []
    assert [job["job_id"] for job in good_data["jobs"]] == [
        "cmp_样本基金2025年中期报告.pdf",
        "sum_样本基金2025年第4季度报告.pdf",
    ]
    assert q2["role"] == "periodic_report" and interim["role"] == "periodic_report" and q3["role"] == "periodic_report" and summary["role"] == "product_summary"


def test_batch_delete_jobs_deletes_finished_and_skips_active_or_missing(tmp_path, monkeypatch):
    store = TaskAuditStore(tmp_path)
    monkeypatch.setattr(main, "AUDIT_STORE", store)
    monkeypatch.setattr(main, "JOBS", {})

    done_job = {
        "job_id": "job_done_1",
        "run_id": "job_done_1",
        "status": "completed",
        "stage": "completed",
        "created_at": "2026-11-16T00:00:00+00:00",
        "document_names": {"prospectus": "a.pdf", "periodic_report": "b.pdf"},
    }
    running_job = {
        "job_id": "job_running_1",
        "run_id": "job_running_1",
        "status": "running",
        "stage": "running",
        "created_at": "2026-11-16T00:01:00+00:00",
        "document_names": {"prospectus": "c.pdf", "periodic_report": "d.pdf"},
    }
    store.create_task("job_done_1", done_job, {"prospectus": ("a.pdf", b"%PDF-1.4")}, {})
    store.create_task("job_running_1", running_job, {"prospectus": ("c.pdf", b"%PDF-1.4")}, {})
    main.JOBS["job_done_1"] = done_job
    main.JOBS["job_running_1"] = running_job

    client = TestClient(main.app)
    resp = client.post("/api/jobs/batch-delete", json={"job_ids": ["job_done_1", "job_running_1", "job_missing"]})
    assert resp.status_code == 200
    data = resp.json()
    assert data["deleted_ids"] == ["job_done_1"]
    assert {item["job_id"] for item in data["skipped"]} == {"job_running_1", "job_missing"}
    assert store.load_job("job_done_1") is None
    assert store.load_job("job_running_1") is not None


def test_investment_submit_and_rerun_preserve_historical_reports(tmp_path, monkeypatch):
    from collections import OrderedDict
    import fitz

    store = TaskAuditStore(tmp_path / "tasks")
    monkeypatch.setattr(main, "AUDIT_STORE", store)
    monkeypatch.setattr(main, "JOBS", {})
    monkeypatch.setattr(main, "JOB_TASKS", {})
    monkeypatch.setattr(main, "INTAKE_BATCHES", OrderedDict())

    def pdf_bytes():
        doc = fitz.open()
        doc.new_page()
        raw = doc.tobytes()
        doc.close()
        return raw

    raw_pdf = pdf_bytes()
    main.INTAKE_BATCHES["batch_hist_01234567"] = {
        "expires_at": main.time.monotonic() + 300,
        "documents": {
            "f0": {"id": "f0", "role": "prospectus", "filename": "招书.pdf", "content": raw_pdf, "metadata": {"portfolio_period_end_interval": {"start": "2025-12-31", "end": "2025-12-31"}}},
            "f1": {"id": "f1", "role": "periodic_report", "filename": "2025年报.pdf", "content": raw_pdf, "metadata": {"date_interval": {"start": "2025-12-31", "end": "2025-12-31"}}},
            "f2": {"id": "f2", "role": "periodic_report", "filename": "2024年报.pdf", "content": raw_pdf, "metadata": {"date_interval": {"start": "2024-12-31", "end": "2024-12-31"}}},
        },
    }

    calls = []

    async def fake_create_comparison_job(prospectus, periodic_report, force_refresh=False, historical_reports=None):
        extra_names = [item.filename for item in (historical_reports or [])]
        calls.append({
            "prospectus": prospectus.filename,
            "periodic": periodic_report.filename,
            "force_refresh": force_refresh,
            "historicals": extra_names,
        })
        job_id = f"cmp_job_{len(calls)}"
        doc_names = {"prospectus": prospectus.filename, "periodic_report": periodic_report.filename}
        inputs = {"prospectus": (prospectus.filename, raw_pdf), "periodic_report": (periodic_report.filename, raw_pdf)}
        for idx, item in enumerate(historical_reports or [], start=1):
            role = f"historical_report_{idx:03}"
            doc_names[role] = item.filename
            inputs[role] = (item.filename, raw_pdf)
        job = {"job_id": job_id, "run_id": job_id, "workflow_id": "prospectus-periodic-comparison", "status": "queued", "document_names": doc_names}
        store.create_task(job_id, job, inputs, {})
        main.JOBS[job_id] = job
        return job

    monkeypatch.setattr(main, "create_comparison_job", fake_create_comparison_job)
    client = TestClient(main.app)

    resp = client.post("/api/intake/submit", json={
        "batch_id": "batch_hist_01234567",
        "groups": [{
            "workflow": "investment",
            "core_file_id": "f0",
            "periodic_file_id": "f1",
            "historical_file_ids": ["f2"],
        }],
    })
    assert resp.status_code == 200
    assert resp.json()["errors"] == []
    assert calls[0]["historicals"] == ["2024年报.pdf"]

    rerun_resp = client.post("/api/jobs/cmp_job_1/rerun")
    assert rerun_resp.status_code == 202
    assert calls[1]["historicals"] == ["2024年报.pdf"]


def test_task_audit_store_caches_job_summaries_and_updates_on_mutations(tmp_path, monkeypatch):
    store = TaskAuditStore(tmp_path / "tasks")
    store.create_task("task_alpha_1", {
        "job_id": "task_alpha_1",
        "run_id": "task_alpha_1",
        "status": "running",
        "stage": "extracting",
        "created_at": "2026-11-27T01:00:00+00:00",
    }, {}, {})
    store.create_task("task_beta_2", {
        "job_id": "task_beta_2",
        "run_id": "task_beta_2",
        "status": "completed",
        "stage": "completed",
        "created_at": "2026-11-27T02:00:00+00:00",
    }, {}, {})

    first = store.job_summaries()
    assert [item["job_id"] for item in first] == ["task_beta_2", "task_alpha_1"]

    def fail_on_disk_rescan(*args, **kwargs):
        raise AssertionError("cached job_summaries() should not re-read disk")

    monkeypatch.setattr(store.root.__class__, "glob", fail_on_disk_rescan)
    second = store.job_summaries()
    assert [item["job_id"] for item in second] == ["task_beta_2", "task_alpha_1"]
    monkeypatch.undo()

    updated = store.load_job("task_alpha_1")
    updated["status"] = "completed"
    updated["stage"] = "completed"
    store.save_job("task_alpha_1", updated)
    after_save = {item["job_id"]: item for item in store.job_summaries()}
    assert after_save["task_alpha_1"]["status"] == "completed"

    assert store.delete_task("task_beta_2") is True
    assert [item["job_id"] for item in store.job_summaries()] == ["task_alpha_1"]
    assert [item["job_id"] for item in store.recent_jobs(1)] == ["task_alpha_1"]


def test_api_jobs_uses_summaries_and_enables_gzip_for_large_job_detail(tmp_path, monkeypatch):
    store = TaskAuditStore(tmp_path / "tasks")
    task_id = "gzip_summary_task_1"
    job = {
        "job_id": task_id,
        "run_id": task_id,
        "status": "completed",
        "stage": "completed",
        "created_at": "2026-11-27T03:00:00+00:00",
        "result": {
            "documents": {
                "prospectus": {
                    "filename": "招书.pdf",
                    "document_info": {"fund_name": "测试混合基金", "fund_code": "000001"},
                },
            },
            "status": "存在差异",
            "difference_count": 2,
            "notes": ["测试内容" * 400],
        },
    }
    store.create_task(task_id, job, {}, {})
    monkeypatch.setattr(main, "AUDIT_STORE", store)
    monkeypatch.setattr(main, "JOBS", {})

    def forbid_full_job_load(*args, **kwargs):
        raise AssertionError("/api/jobs should not call load_job or recent_jobs")

    monkeypatch.setattr(store, "load_job", forbid_full_job_load)
    monkeypatch.setattr(store, "recent_jobs", forbid_full_job_load)

    client = TestClient(main.app)
    jobs_resp = client.get("/api/jobs")
    assert jobs_resp.status_code == 200
    jobs = jobs_resp.json()["jobs"]
    assert len(jobs) == 1
    assert jobs[0]["job_id"] == task_id
    assert jobs[0]["fund_name"] == "测试混合基金"
    assert jobs[0]["trace_url"] == f"/api/jobs/{task_id}/trace"

    monkeypatch.undo()
    monkeypatch.setattr(main, "AUDIT_STORE", store)
    monkeypatch.setattr(main, "JOBS", {})
    detail_resp = client.get(f"/api/jobs/{task_id}", headers={"Accept-Encoding": "gzip"})
    assert detail_resp.status_code == 200
    assert detail_resp.headers.get("content-encoding") == "gzip"
    assert detail_resp.json()["fund_name"] == "测试混合基金"
    assert detail_resp.json()["result"]["status"] == "存在差异"


def test_process_job_evicts_completed_job_from_memory_while_preserving_store_read(tmp_path, monkeypatch):
    import asyncio
    from app.runtime import WorkflowContext

    store = TaskAuditStore(tmp_path / "tasks")
    task_id = "evict_mem_task_1"
    job = {
        "job_id": task_id,
        "run_id": task_id,
        "workflow_id": "product-summary-verification",
        "status": "queued",
        "stage": "queued",
        "created_at": "2026-11-27T04:00:00+00:00",
        "steps": {"preflight": "queued"},
        "result": None,
    }
    store.create_task(task_id, job, {}, {})
    monkeypatch.setattr(main, "AUDIT_STORE", store)
    jobs_map = OrderedDict([(task_id, job)])
    monkeypatch.setattr(main, "JOBS", jobs_map)

    async def fake_run_comparison(workflow_id, context, progress_cb):
        return {
            "documents": {"product_summary": {"filename": "a.pdf", "document_info": {"fund_name": "内存回收测试基金"}}},
            "status": "一致",
            "difference_count": 0,
            "unresolved_count": 0,
            "not_checked_count": 0,
        }

    monkeypatch.setattr(main, "_run_comparison", fake_run_comparison)
    ctx = WorkflowContext(input_val={"documents": {"product_summary": {"content": b"%PDF-1.4"}}}, provider=main.provider, run_id=task_id)
    asyncio.run(main._process_job(task_id, "product-summary-verification", ctx))

    assert task_id not in jobs_map
    assert ctx.input_val == {}
    client = TestClient(main.app)
    resp = client.get(f"/api/jobs/{task_id}")
    assert resp.status_code == 200
    assert resp.json()["fund_name"] == "内存回收测试基金"


def test_admin_token_protects_write_endpoints_when_configured(monkeypatch):
    client = TestClient(main.app)

    monkeypatch.delenv("PROSPECTUS_ADMIN_TOKEN", raising=False)
    res_open = client.post("/api/jobs/batch-delete", json={"job_ids": ["nonexistent-id"]})
    assert res_open.status_code == 200

    monkeypatch.setenv("PROSPECTUS_ADMIN_TOKEN", "secret-123")
    assert client.delete("/api/jobs/nonexistent-id").status_code == 401
    assert client.post("/api/jobs/batch-delete", json={"job_ids": ["nonexistent-id"]}).status_code == 401
    assert client.post(
        "/api/jobs/batch-delete",
        json={"job_ids": ["nonexistent-id"]},
        headers={"X-Admin-Token": "wrong"},
    ).status_code == 401
    assert client.put(
        "/api/rules/investment/stock_index_futures_股指期货投资.md",
        json={"content": "x", "expected_sha256": "0" * 64},
    ).status_code == 401

    res_x = client.post(
        "/api/jobs/batch-delete",
        json={"job_ids": ["nonexistent-id"]},
        headers={"X-Admin-Token": "secret-123"},
    )
    assert res_x.status_code == 200

    res_bearer = client.post(
        "/api/jobs/batch-delete",
        json={"job_ids": ["nonexistent-id"]},
        headers={"Authorization": "Bearer secret-123"},
    )
    assert res_bearer.status_code == 200


def test_cancel_comparison_job_endpoint_and_live_task(tmp_path, monkeypatch):
    import asyncio
    from app.runtime import WorkflowContext

    store = TaskAuditStore(tmp_path / "tasks")
    monkeypatch.setattr(main, "AUDIT_STORE", store)
    jobs_map = OrderedDict()
    job_tasks = {}
    monkeypatch.setattr(main, "JOBS", jobs_map)
    monkeypatch.setattr(main, "JOB_TASKS", job_tasks)
    monkeypatch.delenv("PROSPECTUS_ADMIN_TOKEN", raising=False)

    completed_id = "completed-job-123"
    store.create_task(completed_id, {"job_id": completed_id, "status": "completed", "stage": "completed"}, {}, {})
    stale_running_id = "stale-running-123"
    store.create_task(stale_running_id, {"job_id": stale_running_id, "status": "running", "stage": "comparison"}, {}, {})

    client = TestClient(main.app)
    assert client.post("/api/jobs/nonexistent-job-999/cancel").status_code == 404
    assert client.post(f"/api/jobs/{completed_id}/cancel").status_code == 409

    res_stale = client.post(f"/api/jobs/{stale_running_id}/cancel")
    assert res_stale.status_code == 200
    assert res_stale.json()["status"] == "interrupted"
    stale_after = store.load_job(stale_running_id)
    assert stale_after["status"] == "failed"
    assert stale_after["stage"] == "interrupted"

    started = asyncio.Event if hasattr(asyncio, "Event") else None
    assert started is not None

    async def _run_live_cancel():
        live_id = "live-running-123"
        live_job = {
            "job_id": live_id,
            "run_id": live_id,
            "workflow_id": "product-summary-verification",
            "status": "queued",
            "stage": "queued",
            "steps": {"preflight": "pending", "comparison": "pending"},
        }
        store.create_task(live_id, live_job, {}, {})
        jobs_map[live_id] = dict(live_job)
        entered = asyncio.Event()

        async def _slow_compare(workflow_id, context, progress_cb):
            progress_cb({
                "event": "workflow.progress",
                "data": {"stage": "comparison", "step_status": "running", "message": "核对中"},
            })
            entered.set()
            await asyncio.sleep(30)
            return {}

        monkeypatch.setattr(main, "_run_comparison", _slow_compare)
        ctx = WorkflowContext(input_val={"documents": {}}, provider=main.provider, run_id=live_id)
        task = asyncio.create_task(main._process_job(live_id, "product-summary-verification", ctx))
        job_tasks[live_id] = task
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        resp = await main.cancel_comparison_job(live_id)
        assert resp == {"cancelled": True, "job_id": live_id, "status": "interrupted"}
        try:
            await task
        except asyncio.CancelledError:
            pass
        saved = store.load_job(live_id)
        assert saved["status"] == "failed"
        assert saved["stage"] == "interrupted"
        assert saved["steps"]["comparison"] == "interrupted"
        assert live_id not in jobs_map
        assert live_id not in job_tasks

    asyncio.run(_run_live_cancel())


def test_cancel_job_requires_admin_token_and_query_separates_interrupted_from_failed(tmp_path, monkeypatch):
    store = TaskAuditStore(tmp_path / "tasks")
    monkeypatch.setattr(main, "AUDIT_STORE", store)
    monkeypatch.setattr(main, "JOBS", OrderedDict())
    monkeypatch.setattr(main, "JOB_TASKS", {})

    store.create_task("running-job-001", {
        "job_id": "running-job-001", "status": "running", "stage": "comparison",
        "created_at": "2026-12-07T01:00:00+00:00",
    }, {}, {})
    store.create_task("failed-job-001", {
        "job_id": "failed-job-001", "status": "failed", "stage": "failed",
        "error": "真实失败", "created_at": "2026-12-07T00:30:00+00:00",
    }, {}, {})

    client = TestClient(main.app)
    monkeypatch.setenv("PROSPECTUS_ADMIN_TOKEN", "secret-123")
    assert client.post("/api/jobs/running-job-001/cancel").status_code == 401
    assert client.post("/api/jobs/running-job-001/cancel", headers={"X-Admin-Token": "wrong"}).status_code == 401
    res_cancel = client.post("/api/jobs/running-job-001/cancel", headers={"X-Admin-Token": "secret-123"})
    assert res_cancel.status_code == 200
    assert res_cancel.json()["status"] == "interrupted"

    res_interrupted = client.get("/api/tasks", params={"status": "interrupted"})
    assert res_interrupted.status_code == 200
    assert [job["job_id"] for job in res_interrupted.json()["tasks"]] == ["running-job-001"]

    res_failed = client.get("/api/tasks", params={"status": "failed"})
    assert res_failed.status_code == 200
    assert [job["job_id"] for job in res_failed.json()["tasks"]] == ["failed-job-001"]


def test_recover_interrupted_tasks_and_job_concurrency_limit(tmp_path, monkeypatch):
    import asyncio
    from app.runtime import WorkflowContext

    store = TaskAuditStore(tmp_path / "tasks")
    store.create_task("stale-queued-1", {
        "job_id": "stale-queued-1", "status": "queued", "stage": "queued",
        "steps": {"preflight": "queued", "comparison": "queued"},
    }, {}, {})
    store.create_task("stale-running-1", {
        "job_id": "stale-running-1", "status": "running", "stage": "comparison",
        "steps": {"preflight": "completed", "comparison": "running"},
    }, {}, {})
    store.create_task("live-active-1", {
        "job_id": "live-active-1", "status": "running", "stage": "comparison",
        "steps": {"preflight": "completed", "comparison": "running"},
    }, {}, {})
    store.create_task("done-job-0001", {
        "job_id": "done-job-0001", "status": "completed", "stage": "completed",
        "steps": {"preflight": "completed", "comparison": "completed"},
    }, {}, {})

    recovered = store.recover_interrupted_tasks(active_ids={"live-active-1"})
    assert set(recovered) == {"stale-queued-1", "stale-running-1"}
    assert store.load_job("stale-queued-1")["stage"] == "interrupted"
    assert store.load_job("stale-running-1")["steps"]["comparison"] == "interrupted"
    assert store.load_job("live-active-1")["status"] == "running"
    assert store.load_job("done-job-0001")["status"] == "completed"

    monkeypatch.setattr(main, "AUDIT_STORE", store)
    monkeypatch.setattr(main, "JOBS", OrderedDict())
    monkeypatch.setattr(main, "JOB_TASKS", {})
    monkeypatch.setenv("PROSPECTUS_JOB_CONCURRENCY", "1")

    async def _verify_concurrency():
        active_now = 0
        peak_active = 0

        async def _fake_run(workflow_id, context, progress_cb):
            nonlocal active_now, peak_active
            active_now += 1
            peak_active = max(peak_active, active_now)
            await asyncio.sleep(0.05)
            active_now -= 1
            return {"status": "MATCH", "difference_count": 0, "warnings": [], "preflight": {"blocked": False}}

        monkeypatch.setattr(main, "_run_comparison", _fake_run)
        tasks = []
        for idx in range(3):
            jid = f"concurrent-job-{idx}"
            job = {"job_id": jid, "status": "queued", "stage": "queued", "steps": {"comparison": "queued"}}
            store.create_task(jid, job, {}, {})
            main.JOBS[jid] = dict(job)
            ctx = WorkflowContext(input_val={"documents": {}}, provider=main.provider, run_id=jid)
            tasks.append(asyncio.create_task(main._process_job(jid, "product-summary-verification", ctx)))
        await asyncio.gather(*tasks)
        assert peak_active == 1

    asyncio.run(_verify_concurrency())


def test_investment_workflow_skips_mismatched_period_extraction(monkeypatch):
    import asyncio
    from app import runtime
    from app.runtime import InvestmentComparisonWorkflow, WorkflowContext

    plan_with_period = {
        "rule_identity": "investment.asset_allocation",
        "display_title": "报告期末基金资产组合情况",
        "row_matching": {"target_population": "common_rows"},
        "comparison": {
            "fields": [{"field": "amount", "operation": "decimal"}],
            "context_checks": [{
                "label": "报告期末一致",
                "target_path": "document.document_info.period_end",
                "reference_path": "document.document_info.period_end",
                "operation": "matches_target",
                "required": True,
            }],
        },
    }
    async def _inline_run_pdf(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(runtime, "run_pdf", _inline_run_pdf)
    monkeypatch.setattr(
        runtime,
        "preflight_documents",
        lambda payload: {
            "status": "READY",
            "blocked": False,
            "message": None,
            "date_gap_days": 63,
            "prospectus": {
                "filename": "prospectus.pdf",
                "page_count": 100,
                "fund_name": "测试基金",
                "fund_code": "000001",
                "date_label": "招募说明书封面日期",
                "date_interval": {"start": "2026-09-21", "end": "2026-09-21"},
                "portfolio_period_end_interval": {"start": "2026-03-31", "end": "2026-03-31"},
            },
            "periodic_report": {
                "filename": "report_q2.pdf",
                "page_count": 20,
                "fund_name": "测试基金",
                "fund_code": "000001",
                "date_label": "报告期末",
                "date_interval": {"start": "2026-06-30", "end": "2026-06-30"},
                "report_subtype": "quarterly",
                "report_quarter": 2,
            },
        },
    )

    async def _fail_if_called(*args, **kwargs):
        raise AssertionError("analyze_document should be skipped when period_end clearly mismatches")

    async def _fake_perf(*args, **kwargs):
        return ([{
            "rule_id": "performance.annual_performance",
            "title": "逐年度基金业绩",
            "status": "NOT_APPLICABLE",
            "review_message": "当前未匹配到年度报告或第四季度报告",
            "differences": [],
            "prospectus_rows": [],
            "periodic_rows": [],
        }], {})

    monkeypatch.setattr(runtime, "analyze_document", _fail_if_called)
    monkeypatch.setattr(runtime, "_check_performance", _fake_perf)

    ctx = WorkflowContext(
        input_val={
            "prospectus_filename": "prospectus.pdf",
            "prospectus_content": b"%PDF-1.4",
            "periodic_filename": "report_q2.pdf",
            "periodic_content": b"%PDF-1.4",
            "rule_snapshot": {
                "rules_version": "test",
                "execution_plans": {"investment.asset_allocation": plan_with_period},
                "rule_texts": {},
            },
        },
        provider=object(),
        run_id="period-skip-test-01",
    )

    async def _run():
        wf = InvestmentComparisonWorkflow()
        final_result = None
        events = []
        async for ev in wf.stream(ctx):
            events.append(ev)
            if ev.get("event") == "workflow.completed":
                final_result = ev["data"]["result"]
        return events, final_result

    events, result = asyncio.run(_run())
    assert result is not None
    assert result["status"] == "UNRESOLVED"
    assert any("2026-03-31" in w and "2026-06-30" in w for w in result["warnings"])
    asset_mod = next(m for m in result["modules"] if m["rule_id"] == "investment.asset_allocation")
    assert asset_mod["status"] == "UNRESOLVED_STRUCTURE"
    assert "2026-03-31" in asset_mod["review_message"]
    assert any(
        ev.get("event") == "workflow.progress"
        and ev["data"].get("stage") == "prospectus"
        and ev["data"].get("step_status") == "skipped"
        for ev in events
    )

