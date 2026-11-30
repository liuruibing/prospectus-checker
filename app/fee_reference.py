"""Interface data for product-summary fee comparisons.

The bundled provider is explicitly marked as mock and can be replaced by a
real provider with the same request and response contract.
"""
from __future__ import annotations

import json
import os
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/fee-reference", tags=["费用参考数据"])
FIXTURE = Path(__file__).resolve().parent.parent / "rules" / "product_summary" / "fee_reference_mock.json"


class FeeQuery(BaseModel):
    fund_code: str = Field(min_length=1, max_length=32, description="基金主代码")
    share_class: str = Field(default="", max_length=32, description="份额类别；未知时仅匹配明确适用于基金整体的参考数据")
    as_of_date: date = Field(description="概要编制或披露日期")


class FeeValue(BaseModel):
    category: str = Field(min_length=1, max_length=100)
    value: Decimal
    unit: Literal["percent", "CNY"]
    period: str | None = None
    amount_type: str | None = None


class FeeComparisonRequest(FeeQuery):
    values: list[FeeValue] = Field(default_factory=list)


def _http_reference(query: FeeQuery, base_url: str) -> dict:
    """Fetch operating fees and comprehensive rate from a configured HTTP provider without falling back to mock."""
    timeout = float(os.getenv("FEE_REFERENCE_API_TIMEOUT", "10.0"))
    token = os.getenv("FEE_REFERENCE_API_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    body = query.model_dump(mode="json")
    base = base_url.rstrip("/")
    try:
        with httpx.Client(timeout=timeout, headers=headers) as client:
            op_resp = client.post(f"{base}/operating-fees", json=body)
            comp_resp = client.post(f"{base}/comprehensive-rate", json=body)
    except httpx.TimeoutException as exc:
        raise HTTPException(status_code=504, detail="费用参考接口超时") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="费用参考接口请求失败") from exc
    for resp in (op_resp, comp_resp):
        if resp.status_code in {404, 409}:
            detail = "未找到费用参考数据"
            try:
                detail = str(resp.json().get("detail") or detail)
            except ValueError:
                pass
            raise HTTPException(status_code=resp.status_code, detail=detail)
        if resp.status_code >= 400:
            raise HTTPException(status_code=502, detail=f"费用参考接口返回错误（HTTP {resp.status_code}）")
    try:
        op_data = op_resp.json()
        comp_data = comp_resp.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="费用参考接口返回无效 JSON") from exc
    if not isinstance(op_data, dict) or not isinstance(comp_data, dict):
        raise HTTPException(status_code=502, detail="费用参考接口响应结构无效")
    items = op_data.get("items") or op_data.get("operating_fees")
    comp_item = comp_data.get("item") or comp_data.get("comprehensive_rate")
    if not isinstance(items, list) or not isinstance(comp_item, dict):
        raise HTTPException(status_code=502, detail="费用参考接口缺少费用明细或综合费率字段")
    reference_id = str(op_data.get("reference_id") or comp_data.get("reference_id") or "")
    return {
        "source": str(op_data.get("source") or "http"),
        "query": body,
        "reference_id": reference_id,
        "operating_fees": items,
        "comprehensive_rate": comp_item,
    }


def _reference(query: FeeQuery) -> dict:
    base_url = os.getenv("FEE_REFERENCE_API_BASE_URL", "").strip()
    if base_url:
        return _http_reference(query, base_url)
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    matches = [
        item for item in payload["records"]
        if item["fund_code"] == query.fund_code
        and ((query.share_class and item.get("share_class", "").casefold() == query.share_class.casefold())
             or (not query.share_class and item.get("scope") == "fund"))
        and date.fromisoformat(item["effective_from"]) <= query.as_of_date
        and (not item.get("effective_to") or query.as_of_date <= date.fromisoformat(item["effective_to"]))
    ]
    if len(matches) > 1:
        raise HTTPException(status_code=409, detail="模拟数据存在重叠的生效区间")
    if not matches:
        raise HTTPException(status_code=404, detail="未找到该基金、份额及日期对应的模拟数据")
    return {"source": "mock", "query": query.model_dump(mode="json"), **matches[0]}


def _compare(values: list[FeeValue], records: list[dict]) -> list[dict]:
    results = []
    for value in values:
        candidates = [item for item in records if item["category"] == value.category]
        item = {"category": value.category, "target": value.model_dump(mode="json")}
        if not candidates:
            results.append({**item, "status": "UNRESOLVED", "reason": "接口未提供该费用类别"})
            continue
        if len(candidates) != 1:
            results.append({**item, "status": "UNRESOLVED", "reason": "接口返回多个候选，无法唯一匹配"})
            continue
        reference = candidates[0]
        if value.unit != reference["unit"]:
            reason = "费用单位不一致"
        elif reference.get("period") and value.period != reference["period"]:
            reason = "费用期间不一致或缺失"
        elif reference.get("amount_type") and value.amount_type != reference["amount_type"]:
            reason = "费用性质不一致或缺失"
        else:
            reason = None
        if reason:
            results.append({**item, "reference": reference, "status": "UNRESOLVED", "reason": reason})
            continue
        try:
            expected = Decimal(str(reference["value"]))
        except InvalidOperation as exc:
            raise HTTPException(status_code=502, detail="接口返回的金额或费率无效") from exc
        results.append({**item, "reference": reference,
                        "status": "MATCH" if value.value == expected else "MISMATCH"})
    return results


def compare_verified_facts(query: FeeQuery, facts: list[dict]) -> dict:
    """Compare already verified PDF facts against the configured provider.

    Missing, ambiguous, or unverified facts remain unresolved. This function
    does not derive an amount period from an unrelated report date.
    """
    reference = _reference(query)
    reference_items = [*reference["operating_fees"], reference["comprehensive_rate"]]
    results = []
    for fact in facts:
        category = str(fact.get("category") or "")
        evidence = fact.get("evidence")
        raw_value = str(fact.get("value") or "")
        if not evidence:
            results.append({"category": category, "status": "UNRESOLVED", "reason": "概要原文证据未核验"})
            continue
        numbers = re.findall(r"(?<![\d.])[-+]?\d[\d,]*(?:\.\d+)?\s*(?:%|元)", raw_value)
        if len(numbers) != 1:
            results.append({"category": category, "status": "UNRESOLVED", "reason": "概要费用数值不唯一"})
            continue
        token = numbers[0].replace(",", "").replace(" ", "")
        try:
            value = FeeValue(category=category, value=Decimal(token[:-1]),
                             unit="percent" if token.endswith("%") else "CNY",
                             period=fact.get("period"), amount_type=fact.get("amount_type"))
        except (InvalidOperation, ValueError):
            results.append({"category": category, "status": "UNRESOLVED", "reason": "概要费用数值无效"})
            continue
        compared = _compare([value], reference_items)[0]
        compared["evidence"] = evidence
        results.append(compared)
    return {"source": reference.get("source", "mock"), "reference_id": reference["reference_id"], "results": results}


@router.post("/operating-fees")
def operating_fees(query: FeeQuery) -> dict:
    """Return fee items effective on the requested date."""
    reference = _reference(query)
    items = reference.pop("operating_fees")
    reference.pop("comprehensive_rate")
    return {**reference, "items": items}


@router.post("/comprehensive-rate")
def comprehensive_rate(query: FeeQuery) -> dict:
    """Return the separately supplied comprehensive rate."""
    reference = _reference(query)
    item = reference.pop("comprehensive_rate")
    reference.pop("operating_fees")
    return {**reference, "item": item}


@router.post("/compare-operating-fees")
def compare_operating_fees(request: FeeComparisonRequest) -> dict:
    reference = _reference(request)
    return {"source": "mock", "query": request.model_dump(mode="json", exclude={"values"}),
            "results": _compare(request.values, reference["operating_fees"])}


@router.post("/compare-comprehensive-rate")
def compare_comprehensive_rate(request: FeeComparisonRequest) -> dict:
    reference = _reference(request)
    return {"source": "mock", "query": request.model_dump(mode="json", exclude={"values"}),
            "results": _compare(request.values, [reference["comprehensive_rate"]])}
