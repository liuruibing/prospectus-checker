from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.fee_reference import FeeQuery, compare_verified_facts, router


app = FastAPI()
app.include_router(router)
client = TestClient(app)
QUERY = {"fund_code": "040003", "share_class": "A", "as_of_date": "2025-12-16"}


def test_mock_reference_and_amount_comparison():
    response = client.post("/api/fee-reference/operating-fees", json=QUERY)
    assert response.status_code == 200
    assert response.json()["source"] == "mock"
    request = {**QUERY, "values": [
        {"category": "审计费用", "value": "72000.00", "unit": "CNY",
         "period": "2025", "amount_type": "annual_estimate"},
        {"category": "信息披露费", "value": "120001", "unit": "CNY",
         "period": "2025", "amount_type": "annual_estimate"},
    ]}
    result = client.post("/api/fee-reference/compare-operating-fees", json=request)
    assert [item["status"] for item in result.json()["results"]] == ["MATCH", "MISMATCH"]


def test_comprehensive_rate_and_unavailable_data():
    response = client.post("/api/fee-reference/compare-comprehensive-rate", json={
        **QUERY, "values": [{"category": "基金运作综合费率", "value": "0.57", "unit": "percent"}],
    })
    assert response.json()["results"][0]["status"] == "MATCH"
    assert client.post("/api/fee-reference/operating-fees", json={**QUERY, "fund_code": "000000"}).status_code == 404
    assert client.post("/api/fee-reference/operating-fees", json={**QUERY, "as_of_date": "2026-01-01"}).status_code == 404


def test_amount_type_and_units_must_match():
    response = client.post("/api/fee-reference/compare-operating-fees", json={
        **QUERY, "values": [
            {"category": "审计费用", "value": "72000", "unit": "CNY", "period": "2025", "amount_type": "actual"},
            {"category": "管理费", "value": "0.27", "unit": "CNY"},
        ],
    })
    assert [item["status"] for item in response.json()["results"]] == ["UNRESOLVED", "UNRESOLVED"]


def test_unspecified_share_only_accepts_explicit_fund_scope():
    query = {"fund_code": "518880", "as_of_date": "2026-03-16"}
    response = client.post("/api/fee-reference/compare-operating-fees", json={
        **query, "values": [
            {"category": "管理费", "value": "0.50", "unit": "percent"},
            {"category": "托管费", "value": "0.11", "unit": "percent"},
        ],
    })
    assert response.status_code == 200
    assert [item["status"] for item in response.json()["results"]] == ["MATCH", "MISMATCH"]
    assert client.post("/api/fee-reference/operating-fees", json={
        "fund_code": "040003", "as_of_date": "2025-12-16",
    }).status_code == 404


def test_bond_fund_mock_respects_share_and_amount_type():
    query = {"fund_code": "040009", "share_class": "A", "as_of_date": "2025-12-15"}
    response = client.post("/api/fee-reference/compare-operating-fees", json={
        **query, "values": [
            {"category": "管理费", "value": "0.60", "unit": "percent"},
            {"category": "审计费用", "value": "30000", "unit": "CNY", "period": "2025", "amount_type": "actual"},
        ],
    })
    assert [item["status"] for item in response.json()["results"]] == ["MATCH", "UNRESOLVED"]
    assert client.post("/api/fee-reference/operating-fees", json={**query, "share_class": "C"}).status_code == 404


def test_verified_fact_comparison_requires_evidence_and_unambiguous_values():
    query = FeeQuery(**QUERY)
    results = compare_verified_facts(query, [
        {"category": "管理费", "value": "0.27%", "evidence": [{"page": 3}]},
        {"category": "托管费", "value": "0.05%", "evidence": []},
        {"category": "销售服务费", "value": "0.25%或0.50%", "evidence": [{"page": 3}]},
        {"category": "审计费用", "value": "72,000.00元", "evidence": [{"page": 3}]},
    ])
    assert results["source"] == "mock"
    assert [item["status"] for item in results["results"]] == [
        "MATCH", "UNRESOLVED", "UNRESOLVED", "UNRESOLVED",
    ]
    assert results["results"][0]["evidence"][0]["page"] == 3


def test_all_seven_mock_records_cover_expected_funds():
    expected = [
        ("040001", "", "2026-01-20", "1.42"),
        ("040003", "A", "2025-12-16", "0.57"),
        ("040007", "", "2026-02-27", "1.41"),
        ("040009", "A", "2025-12-15", "0.99"),
        ("040180", "A", "2026-02-27", "0.29"),
        ("159632", "", "2026-02-27", "0.80"),
        ("518880", "", "2026-03-17", "0.67"),
    ]
    for code, share, dt, rate in expected:
        resp = client.post("/api/fee-reference/compare-comprehensive-rate", json={
            "fund_code": code, "share_class": share, "as_of_date": dt,
            "values": [{"category": "基金运作综合费率", "value": rate, "unit": "percent"}],
        })
        assert resp.status_code == 200, code
        assert resp.json()["results"][0]["status"] == "MATCH"


def test_http_provider_mode_propagates_errors_without_mock_fallback(monkeypatch):
    import httpx
    from app import fee_reference

    monkeypatch.setenv("FEE_REFERENCE_API_BASE_URL", "https://fee.example.com/api")

    class StubResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
        def json(self):
            return self._payload

    class OkClient:
        def __init__(self, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def post(self, url, json):
            if url.endswith("/operating-fees"):
                return StubResp(200, {"source": "http", "reference_id": "HTTP-040009",
                                      "items": [{"category": "管理费", "value": "0.60", "unit": "percent"}]})
            return StubResp(200, {"source": "http", "reference_id": "HTTP-040009",
                                  "item": {"category": "基金运作综合费率", "value": "0.99", "unit": "percent"}})

    monkeypatch.setattr(fee_reference.httpx, "Client", OkClient)
    res = compare_verified_facts(
        FeeQuery(fund_code="040009", share_class="A", as_of_date="2025-12-15"),
        [{"category": "管理费", "value": "0.60%", "evidence": [{"page": 3}]}],
    )
    assert res["source"] == "http"
    assert res["results"][0]["status"] == "MATCH"

    class TimeoutClient(OkClient):
        def post(self, url, json):
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(fee_reference.httpx, "Client", TimeoutClient)
    resp = client.post("/api/fee-reference/operating-fees", json=QUERY)
    assert resp.status_code == 504
