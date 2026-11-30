import asyncio
from io import BytesIO

import pymupdf as fitz
import pytest
from fastapi import HTTPException, UploadFile
from fastapi.testclient import TestClient

import app.main as main
from app.main import create_product_summary_job


def _pdf() -> bytes:
    doc = fitz.open()
    doc.new_page().insert_text((40, 40), "产品资料概要 / 定期报告", fontname="china-s")
    data = doc.tobytes()
    doc.close()
    return data


def _upload(name: str) -> UploadFile:
    return UploadFile(file=BytesIO(_pdf()), filename=name)


def test_summary_task_requires_periodic_report():
    async def submit():
        return await create_product_summary_job(
            product_summary=_upload("概要.pdf"),
            periodic_report=UploadFile(file=BytesIO(b""), filename=""),
        )

    with pytest.raises(HTTPException) as error:
        asyncio.run(submit())
    assert error.value.status_code == 422
    assert error.value.detail == "产品资料概要核对必须上传定期报告"


def test_summary_task_accepts_required_pair_and_optional_prospectus(monkeypatch):
    async def no_process(*args, **kwargs):
        return None

    saved = {}
    monkeypatch.setattr(main, "_process_job", no_process)
    monkeypatch.setattr(main.AUDIT_STORE, "create_task", lambda job_id, job, docs, runtime: saved.update(job_id=job_id, job=job, docs=docs))
    result = asyncio.run(create_product_summary_job(
        product_summary=_upload("概要.pdf"),
        periodic_report=_upload("定期报告.pdf"),
        prospectus=None,
    ))
    assert result["workflow_id"] == "product-summary-verification"
    assert set(saved["docs"]) == {"product_summary", "periodic_report"}
    assert saved["job"]["steps"]["fallback_lookup"] == "queued"


def test_summary_task_accepts_optional_prospectus(monkeypatch):
    async def no_process(*args, **kwargs):
        return None

    saved = {}
    monkeypatch.setattr(main, "_process_job", no_process)
    monkeypatch.setattr(main.AUDIT_STORE, "create_task", lambda job_id, job, docs, runtime: saved.update(docs=docs))
    asyncio.run(create_product_summary_job(
        product_summary=_upload("概要.pdf"),
        periodic_report=_upload("定期报告.pdf"),
        prospectus=_upload("招募说明书.pdf"),
    ))
    assert set(saved["docs"]) == {"product_summary", "periodic_report", "prospectus"}


def test_summary_upload_accepts_one_summary_and_supplemental_reports(monkeypatch):
    async def no_process(*args, **kwargs):
        return None

    saved = {}
    monkeypatch.setattr(main, "_process_job", no_process)
    monkeypatch.setattr(main, "_save_preview", lambda *args: "preview")
    monkeypatch.setattr(main.AUDIT_STORE, "create_task", lambda job_id, job, docs, runtime: saved.update(docs))
    pdf = _pdf()
    with TestClient(main.app) as client:
        response = client.post("/api/product-summary/jobs", files=[
            ("product_summary", ("概要.pdf", pdf, "application/pdf")),
            ("periodic_report", ("四季报.pdf", pdf, "application/pdf")),
            ("additional_reports", ("年报.pdf", pdf, "application/pdf")),
        ])

    assert response.status_code == 202
    assert {role: doc[0] for role, doc in saved.items()} == {
        "product_summary": "概要.pdf",
        "periodic_report": "四季报.pdf",
        "summary_report_1": "年报.pdf",
    }


def test_summary_upload_accepts_optional_previous_product_summary_and_preflight_validates(monkeypatch):
    from app.preflight import preflight_summary_documents

    async def no_process(*args, **kwargs):
        return None

    saved = {}
    monkeypatch.setattr(main, "_process_job", no_process)
    monkeypatch.setattr(main, "_save_preview", lambda *args: "preview")
    monkeypatch.setattr(main.AUDIT_STORE, "create_task", lambda job_id, job, docs, runtime: saved.update(docs))
    pdf = _pdf()
    with TestClient(main.app) as client:
        response = client.post("/api/product-summary/jobs", files=[
            ("product_summary", ("当前概要.pdf", pdf, "application/pdf")),
            ("periodic_report", ("四季报.pdf", pdf, "application/pdf")),
            ("previous_product_summary", ("上期概要.pdf", pdf, "application/pdf")),
        ])
    assert response.status_code == 202
    assert {role: doc[0] for role, doc in saved.items()} == {
        "product_summary": "当前概要.pdf",
        "periodic_report": "四季报.pdf",
        "previous_product_summary": "上期概要.pdf",
    }

    doc_curr = fitz.open()
    doc_curr.new_page().insert_text((40, 40), "样本基金基金产品资料概要更新\n编制日期：2026年6月30日\n基金代码：040003", fontname="china-s")
    curr_bytes = doc_curr.tobytes()
    doc_curr.close()

    doc_rep = fitz.open()
    doc_rep.new_page().insert_text((40, 40), "样本基金2025年第4季度报告\n2025年12月31日\n送出日期：2026年1月22日\n基金代码：040003", fontname="china-s")
    rep_bytes = doc_rep.tobytes()
    doc_rep.close()

    valid_prev = preflight_summary_documents({"documents": {
        "product_summary": {"filename": "curr.pdf", "content": curr_bytes},
        "periodic_report": {"filename": "q4.pdf", "content": rep_bytes},
        "previous_product_summary": {"filename": "prev.pdf", "content": curr_bytes},
    }})
    assert valid_prev["status"] == "READY"
    assert valid_prev["previous_product_summary"]["is_product_summary"] is True

    invalid_prev = preflight_summary_documents({"documents": {
        "product_summary": {"filename": "curr.pdf", "content": curr_bytes},
        "periodic_report": {"filename": "q4.pdf", "content": rep_bytes},
        "previous_product_summary": {"filename": "wrong.pdf", "content": rep_bytes},
    }})
    assert invalid_prev["status"] == "WRONG_SUPPLEMENT_TYPE"
    assert invalid_prev["blocked"] is True


def test_intake_submit_validates_previous_summary_date_and_wires_upload(monkeypatch):
    async def no_process(*args, **kwargs):
        return None

    saved = {}
    monkeypatch.setattr(main, "_process_job", no_process)
    monkeypatch.setattr(main, "_save_preview", lambda *args: "preview")
    monkeypatch.setattr(main.AUDIT_STORE, "create_task", lambda job_id, job, docs, runtime: saved.update(docs))
    pdf = _pdf()
    with main.INTAKE_LOCK:
        main.INTAKE_BATCHES["batch-prev-summary-test"] = {
            "expires_at": 1e12,
            "documents": {
                "0": {"id": "0", "filename": "当前概要.pdf", "relative_path": "当前概要.pdf", "role": "product_summary",
                      "metadata": {"display_date_interval": {"start": "2026-06-30", "end": "2026-06-30"}}, "content": pdf},
                "1": {"id": "1", "filename": "上期概要.pdf", "relative_path": "上期概要.pdf", "role": "product_summary",
                      "metadata": {"display_date_interval": {"start": "2025-06-30", "end": "2025-06-30"}}, "content": pdf},
                "2": {"id": "2", "filename": "四季报.pdf", "relative_path": "四季报.pdf", "role": "periodic_report",
                      "metadata": {"report_send_date_interval": {"start": "2025-01-22", "end": "2025-01-22"}}, "content": pdf},
            },
        }
    with TestClient(main.app) as client:
        bad = client.post("/api/intake/submit", json={
            "batch_id": "batch-prev-summary-test",
            "roles": {"0": "product_summary", "1": "product_summary", "2": "periodic_report"},
            "groups": [{"workflow": "summary", "core_file_id": "1", "periodic_file_id": "2", "previous_summary_file_id": "0"}],
        })
        assert bad.status_code == 200
        assert bad.json()["jobs"] == []
        assert "必须早于当前产品资料概要编制日期" in bad.json()["errors"][0]["message"]

        ok = client.post("/api/intake/submit", json={
            "batch_id": "batch-prev-summary-test",
            "roles": {"0": "product_summary", "1": "product_summary", "2": "periodic_report"},
            "groups": [{"workflow": "summary", "core_file_id": "0", "periodic_file_id": "2", "previous_summary_file_id": "1"}],
        })
        assert ok.status_code == 200
        assert len(ok.json()["jobs"]) == 1
        assert {role: doc[0] for role, doc in saved.items()} == {
            "product_summary": "当前概要.pdf",
            "periodic_report": "四季报.pdf",
            "previous_product_summary": "上期概要.pdf",
        }


def test_index_injects_bundle_mtime_and_intake_preview_exposes_share_class():
    import re
    from pathlib import Path

    doc_a = fitz.open()
    doc_a.new_page().insert_text((40, 40), "华安样本基金（华安样本基金A）基金产品资料概要更新\n基金代码：040009", fontname="china-s")
    pdf_a = doc_a.tobytes()
    doc_a.close()

    bundle_path = Path("static/app.bundle.js")
    expected_v = str(int(bundle_path.stat().st_mtime)) if bundle_path.exists() else "0"
    with TestClient(main.app) as client:
        home = client.get("/")
        assert home.status_code == 200
        assert home.headers.get("cache-control") == "no-cache"
        match = re.search(r"/static/app\.bundle\.js\?v=(\d+)", home.text)
        assert match and match.group(1) == expected_v

        preview = client.post("/api/intake/preview", files=[("files", ("A类概要.pdf", pdf_a, "application/pdf"))])
        assert preview.status_code == 200
        docs = preview.json()["documents"]
        assert "share_class" in docs[0]
        assert docs[0]["share_class"] == "A"
