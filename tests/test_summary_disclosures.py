import asyncio
import json

from app.summary_check import compare_product_summary
from app.summary_disclosures import (
    _performance_rows, _year_end_report_facts, eligible_quarters, extract_disclosures, fee_items, load_policy, performance_items, performance_sources,
    prechecked_disclosures,
)


def doc(**metadata):
    return {"filename": "华安模拟样本.pdf", "metadata": {
        "fund_code": "040003", "fund_codes": ["040003"], "share_class": "A", **metadata,
    }}


def test_fee_share_full_name_requires_matching_original_evidence():
    policy = load_policy()
    metadata = {"fund_code": "040009", "share_class": "A", "compiled_date": "2025-12-15"}
    label = {"source_id": "label", "quote": "基金运作综合费率"}
    value = {"source_id": "value", "quote": "0.99%"}
    name = {"source_id": "name", "quote": "华安稳定收益债券A"}
    base = {"kind": "fee", "category": "基金运作综合费率", "value": "0.99%", "evidence": [label, value]}
    full = {**base, "share": "华安稳定收益债券A", "evidence": [name, label, value]}
    results = fee_items([base, full], metadata, policy)
    assert [(x["label"], x["status"]) for x in results if "综合费率" in x["label"]] == [
        ("基金运作综合费率（A类）", "MATCH")]
    conflicting = {**full, "share": "华安稳定收益债券C"}
    results = fee_items([base, conflicting], metadata, policy)
    assert [x["status"] for x in results if "综合费率" in x["label"]] == ["MATCH", "UNRESOLVED"]


def catalogue(role, lines, section):
    sources = [{"source_id": f"{role}-{i}", "document_role": role, "page": 1,
                "section_id": "section", "section_path": [section], "raw_text": raw,
                "row_text": raw, "bbox": [0, 0, 10, 10]}
               for i, raw in enumerate(lines)]
    return {"role": role, "filename": "华安模拟样本.pdf", "pages": [{"sources": sources}],
            "page_count": 1, "page_dimensions": [], "source_count": len(sources), "chapters": []}


def test_year_end_tables_bind_share_only_to_nearby_heading():
    header = ["阶段", "份额净值增长率", "业绩比较基准收益率"]
    pages, units = [], []
    for page, (name, rate) in enumerate([("样本基金A", "7.46%"), ("样本基金B", "7.03%")], 1):
        heading = {"source_id": f"h{page}", "page": page, "section_id": "sec", "raw_text": name,
                   "bbox": [0, 80, 100, 90]}
        cells = [*header, "过去一年", rate, "8.32%"]
        table_sources = [{"source_id": f"{page}-{i}", "page": page, "section_id": "sec",
                          "raw_text": cell, "bbox": [i * 10, 100 + i, 100, 110 + i]}
                         for i, cell in enumerate(cells)]
        pages.append({"sources": [heading, *table_sources]})
        units.append({"kind": "table", "pages": [page], "source_ids": [x["source_id"] for x in table_sources],
                      "markdown": "| 阶段 | 份额净值增长率 | 业绩比较基准收益率 |\n| --- | --- | --- |\n"
                                  f"| 过去一年 | {rate} | 8.32% |"})
    report = {"pages": pages, "reader_context": {"status": "READY", "verification": {"ok": True}, "logical_units": units}}
    facts = _year_end_report_facts(report, load_policy())
    rows = _performance_rows(facts, {"report_subtype": "annual"}, report_year=2024)
    assert set(rows) == {(2024, "A"), (2024, "B")}
    assert next(iter(rows[(2024, "A")]))[0][0] != next(iter(rows[(2024, "B")]))[0][0]
    report["pages"][1]["sources"][0]["bbox"] = [0, 0, 100, 10]
    assert [fact["share"] for fact in _year_end_report_facts(report, load_policy())] == ["A"]


def test_verified_tables_compare_the_disclosed_share_and_complete_strategy():
    policy = load_policy()
    rules = [
        {"item_id": item_id, "label": item_id, "module_id": "test",
         "execution_plan": {"source_selection": {"primary_role": "periodic_report"}}}
        for item_id in ("fund_code", "investment_strategy", "exchange_names")
    ]
    documents = {
        "product_summary": doc(fund_code="000123", compiled_date="2025-12-15"),
        "periodic_report": doc(fund_code="000123", sent_date="2025-10-20"),
    }

    def table(role, rows):
        contents = catalogue(role, [cell for row in rows for cell in row], "基金产品概况")
        contents["reader_context"] = {
            "status": "READY", "verification": {"ok": True},
            "logical_units": [{
                "kind": "table", "markdown": "\n".join("| " + " | ".join(row) + " |" for row in rows),
                "source_ids": [s["source_id"] for s in contents["pages"][0]["sources"]],
            }],
        }
        return contents

    summary = [["基金代码", "000123"], ["下属基金简称", "样本基金C", "下属基金交易代码", "000456"],
               ["下属基金前端交易代码", "000456", "下属基金后端交易代码", "000457"],
               ["主要投资策略", "分散投资与久期管理"], ["上市交易所及上市日期", "—"]]
    report = [["基金主代码", "000123"], ["下属分级基金的基金简称", "样本基金A", "样本基金C"],
              ["下属分级基金的交易代码", "000123", "000456"],
              ["下属分级基金的前端交易代码", "-", "000456"],
              ["下属分级基金的后端交易代码", "-", "000457"], ["投资策略", "分散投资与久期管理"]]

    def compare():
        return prechecked_disclosures(rules, documents, {
            "product_summary": table("product_summary", summary),
            "periodic_report": table("periodic_report", report),
        }, policy)

    result = compare()
    assert {key: item["status"] for key, item in result.items()} == {
        "fund_code": "MATCH", "investment_strategy": "MATCH", "exchange_names": "NOT_APPLICABLE",
    }
    assert "样本基金A" not in result["fund_code"]["reference"]["raw_text"]
    assert "000457" in result["fund_code"]["reference"]["raw_text"]
    report[4][-1] = "000789"
    report[5][-1] = "分散投资"
    summary.append(["场内简称", "上市样本"])
    assert compare() == {}


def test_shared_chart_heading_does_not_hide_a_region_or_unreadable_chart():
    heading = "## (二) 投资组合资产配置图表/区域配置图表"
    asset = "## 投资组合资产配置图表\n| 资产类别 | 占比 |\n| 债券 | 80% |"
    region = "## 区域配置图表\n| 美国 | 80% |"
    policy = load_policy()
    rule = {"item_id": "regional_allocation_chart", "label": "区域配置图表", "module_id": "投资信息",
            "execution_plan": {"source_selection": {"primary_role": "periodic_report"}}}

    def compare(*charts):
        target = catalogue("product_summary", [heading, *filter(None, charts)], heading)
        sources = target["pages"][0]["sources"]
        units = [{"kind": "text", "markdown": heading}]
        for position, chart in enumerate(charts, 1):
            locator = f"chart-{position}.png"
            units.append({"kind": "image", "markdown": f"![图表]({locator})"})
            if chart:
                source = next(s for s in sources if s["raw_text"] == chart)
                source.update(source_kind="image_ocr", locator=locator)
        target["reader_context"] = {"status": "READY", "verification": {"ok": True}, "logical_units": units}
        return prechecked_disclosures([rule], {"product_summary": doc()}, {"product_summary": target}, policy)

    assert compare(asset)["regional_allocation_chart"]["status"] == "NOT_APPLICABLE"
    assert compare(asset, region) == {}
    assert compare(asset, None) == {}
    assert compare() == {}


def test_ocr_annual_table_keeps_all_rows_without_model_output():
    chart = "样本基金C类年度净值表现\n| 年度 | 业绩比较基准收益率 | 基金净值增长率 |\n"
    chart += "| --- | --- | --- |\n| 2022年 | 0.25% | 1.16% |\n| 2023年 | 0.35% | -0.72% |"
    target = catalogue("product_summary", [chart], "基金净值表现")
    target["pages"][0]["sources"][0]["source_kind"] = "image_ocr"
    policy = load_policy()

    class Provider:
        async def generate_text(self, system, prompt):
            return '{"items":[]}'

    facts = asyncio.run(extract_disclosures(Provider(), target, policy, "performance"))
    documents = {"product_summary": doc(compiled_date="2024-10-01", share_class="C")}
    result = {i["key"]: i for i in performance_items(facts, {}, documents=documents, policy=policy)}
    assert result["annual_nav_performance_chart_2022_C"]["summary"]["raw_text"] == "1.16% / 0.25%"
    assert result["annual_nav_performance_chart_2023_C"]["summary"]["raw_text"] == "-0.72% / 0.35%"
    assert result["annual_nav_performance_chart_2023_C"]["status"] == "UNRESOLVED"
    assert "annual_nav_performance_chart_coverage" not in result
    documents["product_summary"]["metadata"]["share_class"] = "A"
    result = performance_items(facts, {}, documents=documents, policy=policy)
    assert all("_2023_A" not in item["key"] for item in result)


def test_horizontal_year_chart_and_annual_source_match_when_model_unavailable():
    chart = """年度业绩
| 指标 | 2023年 | 2024年 |
| --- | --- | --- |
| 净值增长率（%） | -1.04 | 27.45 |
| 业绩基准收益率（%） | -0.36 | 28.19 |"""
    target = catalogue("product_summary", [chart], "基金净值表现")
    target["pages"][0]["sources"][0]["source_kind"] = "image_ocr"
    cells = [["阶段", "份额净值增长率①", "业绩比较基准收益率③"], ["过去一年", "27.45%", "28.19%"]]
    reference = catalogue("summary_report_1", [cell for row in cells for cell in row], "基金净值表现")
    reference["reader_context"] = {
        "status": "READY", "verification": {"ok": True},
        "logical_units": [{"kind": "table", "markdown": "\n".join("| " + " | ".join(row) + " |" for row in cells),
                           "source_ids": [src["source_id"] for src in reference["pages"][0]["sources"]]}],
    }

    class Provider:
        async def generate_text(self, system, prompt):
            raise RuntimeError("simulated model outage")

    policy = load_policy()
    facts = asyncio.run(extract_disclosures(Provider(), target, policy, "performance"))
    rows = asyncio.run(extract_disclosures(Provider(), reference, policy, "performance"))
    documents = {
        "product_summary": doc(compiled_date="2026-01-20", share_class=None),
        "summary_report_1": doc(report_subtype="annual", period_end="2024-12-31", share_class=None),
    }
    results = {i["key"]: i for i in performance_items(
        facts, {"summary_report_1": rows}, documents=documents, policy=policy,
    )}
    assert results["annual_nav_performance_chart_2024_"]["status"] == "MATCH"
    assert results["annual_nav_performance_chart_2023_"]["summary"]["raw_text"] == "-1.04% / -0.36%"
    assert results["annual_nav_performance_chart_2023_"]["status"] == "UNRESOLVED"
    assert results["annual_nav_performance_chart_2025_"]["status"] == "UNRESOLVED"
    assert results["annual_nav_performance_chart_2025_"]["reference"]["raw_text"] == ""


def test_region_chart_matches_only_a_country_table_for_the_same_period():
    policy = load_policy()
    rule = {"item_id": "regional_allocation_chart", "label": "区域配置图表", "module_id": "投资信息",
            "execution_plan": {"source_selection": {"primary_role": "periodic_report"}}}
    chart = "## 区域配置图表（2025年12月31日）\n| 国家（地区） | 投资占比 |\n| 美国 | 92.39% |"
    target = catalogue("product_summary", [chart], "基金投资")
    target["pages"][0]["sources"][0]["source_kind"] = "image_ocr"
    columns = [["国家（地区）", "公允价值", "占基金资产净值比例（%）"], ["美国", "1000", "92.39"]]
    report = catalogue("periodic_report", [cell for row in columns for cell in row], "报告期末权益投资分布")
    report["reader_context"] = {
        "status": "READY", "verification": {"ok": True},
        "logical_units": [{"kind": "table", "markdown": "\n".join("| " + " | ".join(row) + " |" for row in columns),
                           "source_ids": [src["source_id"] for src in report["pages"][0]["sources"]]}],
    }
    documents = {"product_summary": doc(), "periodic_report": doc(period_end="2025-12-31")}

    def compare():
        return prechecked_disclosures(
            [rule], documents, {"product_summary": target, "periodic_report": report}, policy,
        )

    assert compare()["regional_allocation_chart"]["status"] == "MATCH"
    documents["periodic_report"]["metadata"]["period_end"] = "2025-09-30"
    assert compare()["regional_allocation_chart"]["status"] == "UNRESOLVED"
    documents["periodic_report"]["metadata"]["period_end"] = "2025-12-31"
    unit = report["reader_context"]["logical_units"][0]
    unit["markdown"] = unit["markdown"].replace("占基金资产净值比例", "占基金总资产的比例")
    assert compare() == {}


def test_newest_quarter_for_portfolio_and_year_end_reports_for_performance():
    documents = {
        "product_summary": doc(compiled_date="2026-08-01"),
        "periodic_report": doc(report_subtype="quarterly", report_quarter="4", period_end="2025-12-31", sent_date="2026-01-22"),
        "summary_report_1": doc(report_subtype="quarterly", report_quarter="2", period_end="2026-06-30", sent_date="2026-07-21"),
        "summary_report_2": doc(report_subtype="annual", period_end="2025-12-31", sent_date="2026-03-31"),
        "summary_report_3": doc(report_subtype="quarterly", report_quarter="2", period_end="2026-06-30", sent_date="2026-08-02"),
        "summary_report_4": doc(fund_code="040009", report_subtype="quarterly", report_quarter="2", period_end="2026-06-30", sent_date="2026-07-23"),
    }
    quarters = eligible_quarters(documents)
    assert quarters == ["summary_report_1", "periodic_report"]
    assert performance_sources(documents, quarters) == ["periodic_report", "summary_report_2"]


def test_summary_workflow_uses_annual_when_q4_lacks_evidence_and_compares_mock_fees():
    documents = {
        "product_summary": doc(compiled_date="2025-12-15"),
        "periodic_report": doc(report_subtype="quarterly", report_quarter="4", period_end="2024-12-31", sent_date="2025-01-22"),
        "summary_report_1": doc(report_subtype="annual", period_end="2024-12-31", sent_date="2025-03-31"),
    }
    catalogues = {
        "product_summary": catalogue("product_summary", [
            "2024 2.5% 2.0%", "2023 1.5% 1.0%",
            "管理费 0.27%", "基金运作综合费率 0.57%",
        ], "基金净值表现和基金运作相关费用"),
        "periodic_report": catalogue("periodic_report", ["过去一年 99% 98%"], "基金净值表现"),
        "summary_report_1": catalogue("summary_report_1", ["2024 2.5% 2.0%", "2023 1.4% 1.0%"], "基金净值表现"),
    }

    class Provider:
        async def generate_text(self, system, prompt):
            payload = json.loads(prompt)
            by_text = {source["text"]: source["source_id"] for source in payload["sources"]}

            def cited(raw, fields):
                return {**fields, "citations": [{"quote": raw, "source_id": by_text[raw]}]}

            items = []
            if "类型 fee" in system:
                for category, value in [("管理费", "0.27%"), ("基金运作综合费率", "0.57%")]:
                    items.append(cited(f"{category} {value}", {"kind": "fee", "category": category, "value": value}))
            else:
                for line in by_text:
                    year, value, benchmark = line.split() if line[0].isdigit() else ("", "", "")
                    if year:
                        items.append(cited(line, {
                            "kind": "year", "year": year, "label": year,
                            "fund_return": value, "benchmark_return": benchmark,
                        }))
            return json.dumps({"items": items})

    result = asyncio.run(compare_product_summary(
        documents=documents, provider=Provider(), source_catalogues=catalogues,
        rule_snapshot={"scope": "product_summary", "rules_version": "test", "rule_config": {}, "rules": [],
                       "disclosure_policy": load_policy()},
        disclosure_checks=True,
    ))
    items = {item["key"]: item for item in result["items"]}
    assert items["annual_nav_performance_chart_2024_A"]["status"] == "MATCH"
    assert items["annual_nav_performance_chart_2024_A"]["reference"]["role"] == "summary_report_1"
    assert items["annual_nav_performance_chart_2023_A"]["status"] == "MISMATCH"
    assert items["management_fee_A"]["reference"]["source"] == "mock"
    assert items["fee_api_基金运作综合费率_A"]["status"] == "MATCH"
    assert result["difference_count"] == 1


def test_year_end_tables_cross_page_ambiguous_and_caption_spacing():
    header = ["阶段", "份额净值增长率", "业绩比较基准收益率"]
    policy = load_policy()

    def make_table(page, row_y, rate):
        cells = [*header, "过去一年", rate, "8.32%"]
        table_sources = [{
            "source_id": f"t-{page}-{i}", "page": page, "section_id": "sec",
            "raw_text": cell, "bbox": [i * 10, row_y, 100, row_y + 12],
        } for i, cell in enumerate(cells)]
        unit = {"kind": "table", "pages": [page], "source_ids": [x["source_id"] for x in table_sources],
                "markdown": "| 阶段 | 份额净值增长率 | 业绩比较基准收益率 |\n| --- | --- | --- |\n"
                            f"| 过去一年 | {rate} | 8.32% |"}
        return table_sources, unit

    # 1. Cross-page heading at bottom of page 7 -> table at top of page 8;
    #    Unit caption between heading and table on page 9 (gap=75 <= 90).
    t8, u8 = make_table(8, 80, "7.46%")
    t9, u9 = make_table(9, 175, "7.03%")
    pages = [
        {"sources": [{"source_id": "h7", "page": 7, "section_id": "sec", "raw_text": "华安稳定收益债券A", "bbox": [0, 780, 150, 795]}]},
        {"sources": t8},
        {"sources": [{"source_id": "h9", "page": 9, "section_id": "sec", "raw_text": "华安稳定收益债券B", "bbox": [0, 85, 150, 100]},
                     {"source_id": "cap9", "page": 9, "section_id": "sec", "raw_text": "单位：%", "bbox": [0, 120, 60, 132]}, *t9]},
    ]
    report = {"pages": pages, "reader_context": {"status": "READY", "verification": {"ok": True}, "logical_units": [u8, u9]}}
    facts = _year_end_report_facts(report, policy)
    assert [(f["share"], f["fund_return"]) for f in facts] == [("A", "7.46%"), ("B", "7.03%")]

    # 2. Ambiguous multi-share heading ("A/B类份额") must be rejected, and unlabeled sibling table dropped.
    t10, u10 = make_table(10, 180, "6.50%")
    ambiguous_report = {
        "pages": [
            {"sources": [{"source_id": "h9", "page": 9, "section_id": "sec", "raw_text": "华安稳定收益债券B", "bbox": [0, 85, 150, 100]}, *t9]},
            {"sources": [{"source_id": "h10", "page": 10, "section_id": "sec", "raw_text": "华安稳定收益债券A/B类份额", "bbox": [0, 150, 200, 165]}, *t10]},
        ],
        "reader_context": {"status": "READY", "verification": {"ok": True}, "logical_units": [u9, u10]},
    }
    facts2 = _year_end_report_facts(ambiguous_report, policy)
    assert [(f["share"], f["fund_return"]) for f in facts2] == [("B", "7.03%")]


def test_previous_product_summary_verifies_t_minus_2_and_earlier_years_only():
    policy = load_policy()
    documents = {
        "product_summary": doc(compiled_date="2026-06-30", sent_date="2026-06-30"),
        "periodic_report": doc(report_subtype="quarterly", report_quarter="4", period_end="2025-12-31", sent_date="2026-01-22"),
        "previous_product_summary": doc(compiled_date="2025-06-30", sent_date="2025-06-30"),
        "summary_report_1": doc(report_subtype="annual", period_end="2022-12-31", sent_date="2023-03-31"),
    }
    quarters = eligible_quarters(documents)
    assert quarters == ["periodic_report"]
    assert performance_sources(documents, quarters) == ["periodic_report", "previous_product_summary", "summary_report_1"]

    curr_chart = (
        "样本基金A类\n| 年度 | 基金净值增长率 | 业绩比较基准收益率 |\n| --- | --- | --- |\n"
        "| 2022年 | 1.10% | 1.00% |\n| 2023年 | 2.20% | 2.00% |\n| 2024年 | 7.46% | 8.32% |\n| 2025年 | 5.10% | 4.80% |"
    )
    prev_chart = (
        "样本基金A类\n| 年度 | 基金净值增长率 | 业绩比较基准收益率 |\n| --- | --- | --- |\n"
        "| 2023年 | 2.20% | 2.00% |\n| 2024年 | 7.99% | 8.32% |\n| 2025年 | 9.99% | 9.99% |"
    )
    target_cat = catalogue("product_summary", [curr_chart], "基金净值表现")
    target_cat["pages"][0]["sources"][0]["source_kind"] = "image_ocr"
    prev_cat = catalogue("previous_product_summary", [prev_chart], "基金净值表现")
    prev_cat["pages"][0]["sources"][0]["source_kind"] = "image_ocr"

    q4_cells = [["阶段", "份额净值增长率", "业绩比较基准收益率"], ["过去一年", "5.10%", "4.80%"]]
    q4_cat = catalogue("periodic_report", [cell for row in q4_cells for cell in row], "基金净值表现")
    q4_cat["reader_context"] = {
        "status": "READY", "verification": {"ok": True},
        "logical_units": [{"kind": "table", "markdown": "\n".join("| " + " | ".join(r) + " |" for r in q4_cells),
                           "source_ids": [s["source_id"] for s in q4_cat["pages"][0]["sources"]]}],
    }

    class Provider:
        async def generate_text(self, system, prompt):
            return '{"items":[]}'

    target_facts = asyncio.run(extract_disclosures(Provider(), target_cat, policy, "performance"))
    prev_facts = asyncio.run(extract_disclosures(Provider(), prev_cat, policy, "performance"))
    q4_facts = asyncio.run(extract_disclosures(Provider(), q4_cat, policy, "performance"))
    ann_facts = [{
        "kind": "year", "year": "2022", "label": "2022年", "share": "A",
        "fund_return": "1.10%", "benchmark_return": "1.00%",
        "evidence": [{"source_id": "ann-1", "quote": "2022年 1.10% 1.00%"}],
    }]

    items = {i["key"]: i for i in performance_items(
        target_facts,
        {"periodic_report": q4_facts, "previous_product_summary": prev_facts, "summary_report_1": ann_facts},
        documents=documents, policy=policy,
    )}
    # T-1 (2025) matches 2025 Q4, NEVER previous_product_summary (even though prev has conflicting 2025)
    assert items["annual_nav_performance_chart_2025_A"]["status"] == "MATCH"
    assert items["annual_nav_performance_chart_2025_A"]["reference"]["role"] == "periodic_report"
    # T-2 (2024) and T-3 (2023) match/mismatch against previous_product_summary
    assert items["annual_nav_performance_chart_2024_A"]["status"] == "MISMATCH"
    assert items["annual_nav_performance_chart_2024_A"]["reference"]["role"] == "previous_product_summary"
    assert items["annual_nav_performance_chart_2023_A"]["status"] == "MATCH"
    assert items["annual_nav_performance_chart_2023_A"]["reference"]["role"] == "previous_product_summary"
    # T-4 (2022) falls back to annual report when previous_product_summary lacks that year
    assert items["annual_nav_performance_chart_2022_A"]["status"] == "MATCH"
    assert items["annual_nav_performance_chart_2022_A"]["reference"]["role"] == "summary_report_1"

    # Q4 lacking 2025 must NOT be satisfied by previous_product_summary
    no_q4_items = {i["key"]: i for i in performance_items(
        target_facts,
        {"previous_product_summary": prev_facts},
        documents=documents, policy=policy,
    )}
    assert no_q4_items["annual_nav_performance_chart_2025_A"]["status"] == "UNRESOLVED"

    # Missing T-1 (2025) on left summary + verified T-1 (2025) on Q4 must yield MISMATCH with right-hand evidence
    missing_latest_chart = (
        "样本基金A类\n| 年度 | 基金净值增长率 | 业绩比较基准收益率 |\n| --- | --- | --- |\n"
        "| 2023年 | 2.20% | 2.00% |\n| 2024年 | 7.46% | 8.32% |"
    )
    missing_latest_cat = catalogue("product_summary", [missing_latest_chart], "基金净值表现")
    missing_latest_cat["pages"][0]["sources"][0]["source_kind"] = "image_ocr"
    missing_latest_facts = asyncio.run(extract_disclosures(Provider(), missing_latest_cat, policy, "performance"))
    missing_items = {i["key"]: i for i in performance_items(
        missing_latest_facts,
        {"periodic_report": q4_facts, "previous_product_summary": prev_facts},
        documents=documents, policy=policy,
    )}
    t_minus_1 = missing_items["annual_nav_performance_chart_2025_A"]
    assert t_minus_1["status"] == "MISMATCH"
    assert t_minus_1["summary"]["raw_text"] == ""
    assert t_minus_1["summary"]["evidence"]
    assert t_minus_1["reference"]["role"] == "periodic_report"
    assert t_minus_1["reference"]["raw_text"] == "5.10% / 4.80%"
    assert t_minus_1["reference"]["evidence"]
    assert "缺少 2025 年业绩数据" in t_minus_1["reason"]

    # Reject previous_product_summary if compiled date is not strictly earlier or fund differs
    bad_date_docs = {**documents, "previous_product_summary": doc(compiled_date="2026-06-30", sent_date="2026-06-30")}
    assert "previous_product_summary" not in performance_sources(bad_date_docs, quarters)
    bad_fund_docs = {**documents, "previous_product_summary": doc(fund_code="040009", fund_codes=["040009"], compiled_date="2025-06-30")}
    assert "previous_product_summary" not in performance_sources(bad_fund_docs, quarters)


def test_ungraded_fund_with_front_and_back_trading_codes_matches_performance():
    policy = load_policy()
    documents = {
        "product_summary": doc(fund_code="040007", fund_codes=["040007", "041007"], share_class=None, compiled_date="2026-02-26"),
        "periodic_report": doc(fund_code="040007", fund_codes=["040007"], share_class=None, report_subtype="quarterly", report_quarter="4", period_end="2025-12-31", sent_date="2026-01-22"),
        "previous_product_summary": doc(fund_code="040007", fund_codes=["040007", "041007"], share_class=None, compiled_date="2025-02-26"),
    }
    target_facts = [
        {"kind": "year", "year": "2024", "label": "2024年", "share": "",
         "fund_return": "23.61%", "benchmark_return": "4.82%", "verified_percent_table": True,
         "evidence": [{"source_id": "t1", "quote": "2024年 23.61% 4.82%"}]},
    ]
    prev_facts = [
        {"kind": "year", "year": "2024", "label": "2024年", "share": "",
         "fund_return": "23.61%", "benchmark_return": "4.82%", "verified_percent_table": True,
         "evidence": [{"source_id": "p1", "quote": "2024年 23.61% 4.82%"}]},
    ]
    q4_facts = [
        {"kind": "year", "label": "过去一年", "share": "",
         "fund_return": "6.50%", "benchmark_return": "28.24%",
         "evidence": [{"source_id": "q1", "quote": "过去一年 6.50% 28.24%"}]},
    ]
    items = {i["key"]: i for i in performance_items(
        target_facts,
        {"periodic_report": q4_facts, "previous_product_summary": prev_facts},
        documents=documents, policy=policy,
    )}
    assert items["annual_nav_performance_chart_2025_"]["status"] == "MISMATCH"
    assert items["annual_nav_performance_chart_2025_"]["reference"]["raw_text"] == "6.50% / 28.24%"
    assert items["annual_nav_performance_chart_2024_"]["status"] == "MATCH"
    assert items["annual_nav_performance_chart_2024_"]["reference"]["role"] == "previous_product_summary"

    # Multi-share report (multiple distinct codes in reference) with unlabeled share="" must stay UNRESOLVED
    multi_docs = {
        **documents,
        "periodic_report": doc(fund_code="040009", fund_codes=["040009", "040010"], share_class=None, report_subtype="quarterly", report_quarter="4", period_end="2025-12-31", sent_date="2026-01-22"),
    }
    multi_docs["product_summary"]["metadata"].update(fund_code="040009", fund_codes=["040009", "040010"])
    multi_items = {i["key"]: i for i in performance_items(
        target_facts, {"periodic_report": q4_facts}, documents=multi_docs, policy=policy,
    )}
    assert multi_items["annual_nav_performance_chart_2025_"]["status"] == "UNRESOLVED"


def test_extract_disclosures_short_circuits_only_when_deterministic_facts_complete():
    policy = load_policy()
    calls = []

    class CountingProvider:
        async def generate_text(self, system, prompt):
            calls.append(1)
            return '{"items":[]}'

    # 1. Fees 100% deterministic -> LLM skipped
    fee_rows = [
        ["费用类别", "收费方式/年费率或金额", "收取方"],
        ["管理费", "0.50%", "基金管理人"],
        ["托管费", "0.10%", "基金托管人"],
        ["审计费用", "50000.00元", "会计师事务所"],
        ["信息披露费", "120000.00元", "规定披露报刊"],
    ]
    comp_rows = [["基金运作综合费率（年化）"], ["0.67%"]]
    note_texts = [
        "注：1、证券投资基金等交易产生的费用和税负，按实际发生额从基金资产扣除。",
        "2、审计费用、信息披露费为基金整体承担费用，年金额为预估值，最终实际金额以定期报告为准。",
    ]
    fee_cat = catalogue(
        "product_summary",
        [cell for row in fee_rows for cell in row] + [cell for row in comp_rows for cell in row] + note_texts,
        "基金运作相关费用",
    )
    all_fee_srcs = fee_cat["pages"][0]["sources"]
    n_main = sum(len(r) for r in fee_rows)
    fee_cat["reader_context"] = {
        "status": "READY",
        "verification": {"ok": True},
        "logical_units": [
            {"kind": "table", "markdown": "\n".join("| " + " | ".join(r) + " |" for r in fee_rows),
             "source_ids": [s["source_id"] for s in all_fee_srcs[:n_main]]},
            {"kind": "table", "markdown": "\n".join("| " + " | ".join(r) + " |" for r in comp_rows),
             "source_ids": [s["source_id"] for s in all_fee_srcs[n_main:n_main + 2]]},
        ],
    }
    fee_facts = asyncio.run(extract_disclosures(CountingProvider(), fee_cat, policy, "fees"))
    assert calls == []
    assert any(f.get("category") == "管理费" for f in fee_facts)

    # Incomplete fees (drop note_texts) -> LLM must still be called
    incomplete_cat = catalogue("product_summary", [cell for row in fee_rows for cell in row], "基金运作相关费用")
    incomplete_cat["reader_context"] = {
        "status": "READY",
        "verification": {"ok": True},
        "logical_units": [
            {"kind": "table", "markdown": "\n".join("| " + " | ".join(r) + " |" for r in fee_rows),
             "source_ids": [s["source_id"] for s in incomplete_cat["pages"][0]["sources"]]},
        ],
    }
    asyncio.run(extract_disclosures(CountingProvider(), incomplete_cat, policy, "fees"))
    assert len(calls) == 1

    # 2. Quarterly report performance with _year_end_report_facts -> LLM skipped; annual report -> LLM called
    calls.clear()
    q_cells = [["阶段", "份额净值增长率", "业绩比较基准收益率"], ["过去一年", "57.55%", "58.57%"]]
    q_cat = catalogue("periodic_report", [cell for r in q_cells for cell in r], "基金净值表现")
    q_cat["reader_context"] = {
        "status": "READY", "verification": {"ok": True},
        "logical_units": [{"kind": "table", "markdown": "\n".join("| " + " | ".join(r) + " |" for r in q_cells),
                           "source_ids": [s["source_id"] for s in q_cat["pages"][0]["sources"]]}],
    }
    q_facts = asyncio.run(extract_disclosures(
        CountingProvider(), q_cat, policy, "performance", metadata={"report_subtype": "quarterly"},
    ))
    assert calls == [] and len(q_facts) == 1
    asyncio.run(extract_disclosures(
        CountingProvider(), q_cat, policy, "performance", metadata={"report_subtype": "annual"},
    ))
    assert len(calls) == 1


def test_note_items_strip_markdown_tables_and_deduplicate_lines():
    from app.summary_disclosures import _note_items

    policy = load_policy()
    ocr_quote = (
        "### 样本基金每年净值增长率对比图\n\n单位：%\n\n"
        "| 年度 | 净值增长率 | 业绩比较基准收益率 |\n|---|---:|---:|\n| 2024 | 7.46% | 8.32% |\n\n"
        "注：基金合同生效当年不满完整自然年度的，按实际期限计算净值增长率，基金的过往业绩不代表未来表现。"
    )
    dup_quote = "注：基金合同生效当年不满完整自然年度的，按实际期限计算净值增长率,基金的过往业绩不代表未来表现。"
    facts = [{
        "kind": "note",
        "key": "performance_note",
        "evidence": [
            {"source_id": "ocr-1", "quote": ocr_quote},
            {"source_id": "txt-1", "quote": dup_quote},
        ],
    }]
    items = _note_items(facts, {"performance_note": policy["performance_note"]}, "投资信息", policy)
    assert len(items) == 1
    target = items[0]["summary"]["raw_text"]
    assert "| 2024 |" not in target
    assert "###" not in target
    assert target.startswith("注：基金合同生效当年不满完整自然年度")
    assert len(items[0]["summary"]["evidence"]) == 2


def test_performance_items_catches_missing_intermediate_year_from_annual_report_and_skips_integer_ocr():
    policy = load_policy()
    documents = {
        "product_summary": doc(
            fund_code="000001", fund_codes=["000001"], share_class=None,
            compiled_date="2026-01-19", sent_date="2026-01-20",
        ),
        "periodic_report": doc(
            fund_code="000001", fund_codes=["000001"], share_class=None,
            report_subtype="annual", period_end="2024-12-31", sent_date="2025-03-31",
        ),
    }
    target_facts = [
        {
            "kind": "year", "year": "2020", "label": "2020年", "share": "",
            "fund_return": "41.42%", "benchmark_return": "21.07%", "verified_percent_table": True,
            "evidence": [{"source_id": "t2020", "quote": "2020 41.42% 21.07%"}],
        },
        {
            "kind": "year", "year": "2023", "label": "2023年", "share": "",
            "fund_return": "-20.52%", "benchmark_return": "-7.27%", "verified_percent_table": True,
            "evidence": [{"source_id": "t2023", "quote": "2023 -20.52% -7.27%"}],
        },
    ]
    annual_facts = [
        # Imprecise integer-only bar-chart image_ocr rows in annual report should be ignored
        {
            "kind": "year", "year": "2020", "label": "2020", "share": "",
            "fund_return": "42%", "benchmark_return": "21%", "verified_percent_table": True,
            "evidence": [{"source_id": "img2020", "source_kind": "image_ocr", "quote": "2020 42% 21%"}],
        },
        # Exact 2-decimal rolling "过去一年" table row for 2024 annual report must be kept
        {
            "kind": "year", "year": "", "label": "过去一年", "share": "",
            "fund_return": "2.43%", "benchmark_return": "13.40%",
            "evidence": [{"source_id": "ann2024", "source_kind": "text_line", "quote": "过去一年 2.43% 13.40%"}],
        },
    ]
    items = {i["key"]: i for i in performance_items(
        target_facts, {"periodic_report": annual_facts}, documents=documents, policy=policy,
    )}
    assert items["annual_nav_performance_chart_2020_"]["status"] == "UNRESOLVED"
    assert items["annual_nav_performance_chart_2020_"]["reference"]["raw_text"] == ""
    assert items["annual_nav_performance_chart_2024_"]["status"] == "MISMATCH"
    assert items["annual_nav_performance_chart_2024_"]["reference"]["raw_text"] == "2.43% / 13.40%"
    assert "缺少 2024 年业绩数据" in items["annual_nav_performance_chart_2024_"]["reason"]


def test_performance_items_allows_ungraded_front_back_codes_on_annual_report_but_blocks_multi_share():
    policy = load_policy()
    documents = {
        "product_summary": doc(
            fund_code="040001", fund_codes=["040001", "041001"], share_class=None,
            compiled_date="2026-01-19", sent_date="2026-01-20",
        ),
        "periodic_report": doc(
            fund_code="040001", fund_codes=["040001", "041001"], front_back_codes=["040001", "041001"],
            share_class=None, report_subtype="annual", period_end="2024-12-31", sent_date="2025-03-31",
        ),
    }
    target_facts = [{
        "kind": "year", "year": "2023", "label": "2023年", "share": "",
        "fund_return": "-20.52%", "benchmark_return": "-7.27%", "verified_percent_table": True,
        "evidence": [{"source_id": "t2023", "quote": "2023 -20.52% -7.27%"}],
    }]
    annual_facts = [{
        "kind": "year", "year": "", "label": "过去一年", "share": "",
        "fund_return": "2.43%", "benchmark_return": "13.40%",
        "evidence": [{"source_id": "ann2024", "source_kind": "text_line", "quote": "过去一年 2.43% 13.40%"}],
    }]
    items = {i["key"]: i for i in performance_items(
        target_facts, {"periodic_report": annual_facts}, documents=documents, policy=policy,
    )}
    assert items["annual_nav_performance_chart_2024_"]["status"] == "MISMATCH"
    assert items["annual_nav_performance_chart_2024_"]["reference"]["raw_text"] == "2.43% / 13.40%"

    multi_docs = {
        **documents,
        "product_summary": doc(fund_code="040009", fund_codes=["040009", "040010"], share_class=None, compiled_date="2026-01-19"),
        "periodic_report": doc(fund_code="040009", fund_codes=["040009", "040010"], share_class=None, report_subtype="annual", period_end="2024-12-31", sent_date="2025-03-31"),
    }
    blocked = {i["key"]: i for i in performance_items(
        target_facts, {"periodic_report": annual_facts}, documents=multi_docs, policy=policy,
    )}
    assert blocked["annual_nav_performance_chart_2024_"]["status"] == "UNRESOLVED"


def test_prechecked_disclosures_matches_static_basic_info_tables():
    policy = load_policy()
    rules = [
        {"item_id": item_id, "label": item_id, "module_id": "基金基本信息",
         "execution_plan": {"source_selection": {"primary_role": "periodic_report"}}}
        for item_id in ("fund_short_name", "manager", "custodian", "contract_start_date")
    ]
    documents = {
        "product_summary": doc(fund_code="000123", compiled_date="2025-12-15"),
        "periodic_report": doc(fund_code="000123", sent_date="2025-10-20"),
    }

    def table(role, rows):
        contents = catalogue(role, [cell for row in rows for cell in row], "基金基本情况")
        contents["reader_context"] = {
            "status": "READY", "verification": {"ok": True},
            "logical_units": [{
                "kind": "table", "markdown": "\n".join("| " + " | ".join(row) + " |" for row in rows),
                "source_ids": [s["source_id"] for s in contents["pages"][0]["sources"]],
            }],
        }
        return contents

    summary_rows = [
        ["基金简称", "样本混合"], ["基金管理人", "样本基金管理有限公司"],
        ["基金托管人", "样本托管银行股份有限公司"], ["基金合同生效日", "2001年9月21日"],
    ]
    report_rows = [
        ["基金简称", "样本混合"], ["基金管理人", "样本基金管理有限公司"],
        ["基金托管人", "样本托管银行股份有限公司"], ["基金合同生效日", "2001-09-21"],
    ]
    matched = prechecked_disclosures(rules, documents, {
        "product_summary": table("product_summary", summary_rows),
        "periodic_report": table("periodic_report", report_rows),
    }, policy)
    assert set(matched) == {"fund_short_name", "manager", "custodian", "contract_start_date"}
    assert all(item["status"] == "MATCH" for item in matched.values())

    report_rows[1][-1] = "另一家基金管理有限公司"
    partial = prechecked_disclosures(rules, documents, {
        "product_summary": table("product_summary", summary_rows),
        "periodic_report": table("periodic_report", report_rows),
    }, policy)
    assert "manager" not in partial
    assert set(partial) == {"fund_short_name", "custodian", "contract_start_date"}


def test_disclosure_completeness_skips_non_performance_images_and_prefers_text_notes():
    policy = load_policy()
    perf_chart = "| 年度 | 净值增长率 | 业绩比较基准收益率 |\n|---|---|---|\n| 2024 | 5.10% | 4.20% |"
    asset_chart = "资产配置图表（2025年12月31日）\n| 资产类别 | 占比 |\n|---|---|\n| 权益投资 | 80% |"
    perf_note = "注：基金合同生效当年不满完整自然年度的，按实际期限计算净值增长率，基金的过往业绩不代表未来表现。"
    perf_cat = catalogue("product_summary", [asset_chart, perf_chart, perf_note], "基金净值表现")
    perf_cat["pages"][0]["sources"][0]["source_kind"] = "image_ocr"
    perf_cat["pages"][0]["sources"][1]["source_kind"] = "image_ocr"

    calls = []

    class CountingProvider:
        async def generate_text(self, system, prompt):
            calls.append(1)
            return '{"items":[]}'

    perf_facts = asyncio.run(extract_disclosures(CountingProvider(), perf_cat, policy, "performance"))
    assert calls == []
    assert any(f.get("kind") == "year" and f.get("year") == "2024" for f in perf_facts)

    # Note matching should prefer clean text_line over an image_ocr table that happens to echo note terms
    fee_cat = catalogue("product_summary", [
        "交易费用税负按实际发生扣除 审计信息披露整体承担预估定期报告",
        "注：1、证券投资基金等交易产生的费用和税负，按实际发生额从基金资产扣除。",
        "2、审计费用、信息披露费为基金整体承担费用，年金额为预估值，最终实际金额以定期报告为准。",
    ], "基金运作相关费用")
    fee_cat["pages"][0]["sources"][0]["source_kind"] = "image_ocr"
    fee_facts = asyncio.run(extract_disclosures(CountingProvider(), fee_cat, policy, "fees"))
    note_facts = [f for f in fee_facts if f.get("kind") == "note"]
    assert note_facts and all(src.get("source_kind") != "image_ocr" for f in note_facts for src in f["evidence"])


def test_performance_note_requires_founding_clause_only_when_founding_year_in_chart():
    policy = load_policy()
    year_src = {"source_id": "y1", "quote": "| 2015 | 7.10% | 5.58% |", "raw_text": "| 2015 | 7.10% | 5.58% |"}
    note_src = {
        "source_id": "n1",
        "quote": "注：业绩表现截止日期2024年12月31日。基金过往业绩不代表未来表现。",
        "raw_text": "注：业绩表现截止日期2024年12月31日。基金过往业绩不代表未来表现。",
    }
    facts = [
        {
            "kind": "year", "label": "2015", "year": "2015",
            "fund_return": "7.10%", "benchmark_return": "5.58%",
            "verified_percent_table": True, "evidence": [year_src],
        },
        {"kind": "note", "key": "performance_note", "evidence": [note_src]},
    ]

    # Chart starts at 2015 after 2012 founding -> only "不代表未来" is required
    old_fund_docs = {"product_summary": doc(compiled_date="2025-11-24", contract_start_date="2012-05-04")}
    old_items = performance_items(facts, {}, documents=old_fund_docs, policy=policy)
    old_note = next(item for item in old_items if item["item_id"] == "performance_note")
    assert old_note["status"] == "MATCH"

    # Chart includes 2015 founding year -> missing partial-year clause keeps UNRESOLVED
    young_fund_docs = {"product_summary": doc(compiled_date="2025-11-24", contract_start_date="2015-05-04")}
    young_items = performance_items(facts, {}, documents=young_fund_docs, policy=policy)
    young_note = next(item for item in young_items if item["item_id"] == "performance_note")
    assert young_note["status"] == "UNRESOLVED"


def test_extract_disclosures_deterministically_extracts_old_fund_performance_note():
    policy = load_policy()
    perf_chart = "| 年度 | 净值增长率 | 业绩比较基准收益率 |\n|---|---|---|\n| 2015 | 7.10% | 5.58% |"
    perf_note = "注：业绩表现截止日期2024年12月31日。基金过往业绩不代表未来表现。"
    perf_cat = catalogue("product_summary", [perf_chart, perf_note], "基金净值表现")
    perf_cat["pages"][0]["sources"][0]["source_kind"] = "image_ocr"

    calls = []

    class CountingProvider:
        async def generate_text(self, system, prompt):
            calls.append(1)
            return '{"items":[]}'

    meta = {"compiled_date": "2025-11-24", "contract_start_date": "2012-05-04"}
    facts = asyncio.run(extract_disclosures(CountingProvider(), perf_cat, policy, "performance", metadata=meta))
    assert calls == []
    items = performance_items(facts, {}, documents={"product_summary": doc(**meta)}, policy=policy)
    note_item = next(item for item in items if item["item_id"] == "performance_note")
    assert note_item["status"] == "MATCH"


def test_fee_table_facts_supports_bare_estimated_amounts_and_standard_note():
    policy = load_policy()
    fee_cat = {
        "role": "product_summary",
        "filename": "样本AB概要.pdf",
        "pages": [{"sources": [
            {"source_id": "f1", "document_role": "product_summary", "page": 3, "section_id": "s1",
             "section_path": ["（二）基金运作相关费用"], "raw_text": "费用类别", "row_text": "费用类别 | 收费方式/年费率或金额", "bbox": [0, 0, 10, 10]},
            {"source_id": "f2", "document_role": "product_summary", "page": 3, "section_id": "s1",
             "section_path": ["（二）基金运作相关费用"], "raw_text": "收费方式/年费率或金额", "row_text": "费用类别 | 收费方式/年费率或金额", "bbox": [0, 0, 10, 10]},
            {"source_id": "f3", "document_role": "product_summary", "page": 3, "section_id": "s1",
             "section_path": ["（二）基金运作相关费用"], "raw_text": "审计费用", "row_text": "审计费用 | 80,000.00", "bbox": [0, 0, 10, 10]},
            {"source_id": "f4", "document_role": "product_summary", "page": 3, "section_id": "s1",
             "section_path": ["（二）基金运作相关费用"], "raw_text": "80,000.00", "row_text": "审计费用 | 80,000.00", "bbox": [0, 0, 10, 10]},
            {"source_id": "f5", "document_role": "product_summary", "page": 3, "section_id": "s1",
             "section_path": ["（二）基金运作相关费用"], "raw_text": "信息披露费", "row_text": "信息披露费 | 120,000.00", "bbox": [0, 0, 10, 10]},
            {"source_id": "f6", "document_role": "product_summary", "page": 3, "section_id": "s1",
             "section_path": ["（二）基金运作相关费用"], "raw_text": "120,000.00", "row_text": "信息披露费 | 120,000.00", "bbox": [0, 0, 10, 10]},
            {"source_id": "n1", "document_role": "product_summary", "page": 3, "section_id": "s1",
             "section_path": ["（二）基金运作相关费用"],
             "raw_text": "注：2、本基金运作相关费用年金额为基金整体承担费用，非单个份额类别费用，且年金额为预估值，最终实际金额以基金定期报告披露为准。",
             "row_text": "注：2、本基金运作相关费用年金额为基金整体承担费用，非单个份额类别费用，且年金额为预估值，最终实际金额以基金定期报告披露为准。",
             "bbox": [0, 0, 10, 10]},
        ]}],
        "reader_context": {
            "status": "READY",
            "verification": {"ok": True},
            "logical_units": [{
                "kind": "table",
                "pages": [3],
                "markdown": "| 费用类别 | 收费方式/年费率或金额 |\n|---|---|\n| 审计费用 | 80,000.00 |\n| 信息披露费 | 120,000.00 |",
                "source_ids": ["f1", "f2", "f3", "f4", "f5", "f6"],
            }],
        },
        "chapters": [],
    }

    class UnusedProvider:
        async def generate_text(self, system, prompt):
            return '{"items":[]}'

    facts = asyncio.run(extract_disclosures(UnusedProvider(), fee_cat, policy, "fees"))
    audit = next(f for f in facts if f.get("kind") == "fee" and f.get("category") == "审计费用")
    disc = next(f for f in facts if f.get("kind") == "fee" and f.get("category") == "信息披露费")
    assert audit["value"] == "80,000.00元" and audit["amount_type"] == "annual_estimate"
    assert disc["value"] == "120,000.00元" and disc["amount_type"] == "annual_estimate"
    note_results = fee_items(facts, {"compiled_date": "2026-09-21", "fund_code": "050011"}, policy)
    note_item = next(it for it in note_results if it["item_id"] == "fee_estimate_note")
    assert note_item["status"] == "MATCH"


def test_reverify_chart_mismatches_flips_only_when_recheck_agrees(tmp_path):
    import pymupdf
    from app.summary_disclosures import _item, reverify_chart_mismatches

    policy = load_policy()
    cur_dir = tmp_path / "cur"
    prev_dir = tmp_path / "prev"
    (cur_dir / "assets").mkdir(parents=True)
    (prev_dir / "assets").mkdir(parents=True)
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 1000, 470), False)
    pix.clear_with(245)
    (cur_dir / "assets" / "p0002-image2.png").write_bytes(pix.tobytes("png"))
    (prev_dir / "assets" / "p0002-image2.png").write_bytes(pix.tobytes("png"))

    table_md = "| 年份 | 净值增长率 | 业绩基准收益率 |\n|---|---:|---:|\n| 2020 | 29.09% | 27.21% |\n| 2022 | -20.32% | -21.63% |"
    cur_ev = [{"source_id": "s1", "source_kind": "image_ocr", "locator": "assets/p0002-image2.png", "raw_text": table_md}]
    prev_ev = [{"source_id": "r1", "source_kind": "image_ocr", "locator": "assets/p0002-image2.png", "raw_text": table_md}]
    catalogues = {
        "product_summary": {"reader_context": {"archive_path": str(cur_dir)}},
        "previous_product_summary": {"reader_context": {"archive_path": str(prev_dir)}},
    }

    class FakeVision:
        def __init__(self, responses):
            self.responses = responses
            self.calls = 0

        async def generate_multimodal_text(self, sys_p, usr_p, images):
            assert len(images) == 2
            self.calls += 1
            for yr, payload in self.responses.items():
                if f"{yr} 年" in usr_p:
                    return json.dumps(payload, ensure_ascii=False)
            return "{}"

    # 0 mismatches -> 0 calls
    no_diff = [_item("annual_nav_performance_chart_2020_", "2020 年业绩", "投资信息", "MATCH", "一致", role="previous_product_summary", target="29.09% / 27.21%", evidence=cur_ev, reference="29.09% / 27.21%", refs=prev_ev)]
    v0 = FakeVision({})
    asyncio.run(reverify_chart_mismatches(no_diff, catalogues, provider=v0, policy=policy))
    assert v0.calls == 0

    # 2020 agrees after 4x crop -> flips to MATCH; 2022 genuinely differs -> stays MISMATCH
    mismatches = [
        _item("annual_nav_performance_chart_2020_", "2020 年业绩", "投资信息", "MISMATCH", "存在差异", role="previous_product_summary", target="29.09% / 27.21%", evidence=cur_ev, reference="29.09% / 27.27%", refs=prev_ev),
        _item("annual_nav_performance_chart_2022_", "2022 年业绩", "投资信息", "MISMATCH", "存在差异", role="previous_product_summary", target="-20.32% / -21.63%", evidence=cur_ev, reference="-20.32% / -21.65%", refs=prev_ev),
    ]
    v1 = FakeVision({
        "2020": {"year": 2020, "current": {"fund_return": "29.09%", "benchmark_return": "27.21%"}, "previous": {"fund_return": "29.09%", "benchmark_return": "27.21%"}},
        "2022": {"year": 2022, "current": {"fund_return": "-20.32%", "benchmark_return": "-21.63%"}, "previous": {"fund_return": "-20.32%", "benchmark_return": "-21.65%"}},
    })
    updated = asyncio.run(reverify_chart_mismatches(mismatches, catalogues, provider=v1, policy=policy))
    assert v1.calls == 2
    assert updated[0]["status"] == "MATCH"
    assert updated[0]["reference"]["raw_text"] == "29.09% / 27.21%"
    assert updated[1]["status"] == "MISMATCH"


def test_combined_ab_share_group_matches_annual_report_and_merged_fee_columns():
    from app.summary_disclosures import _fee_table_facts, _heading_share_class, _year_end_report_facts

    policy = load_policy()
    assert _heading_share_class("1．博时信用债券A/B：") == ""
    assert _heading_share_class("1．博时信用债券A/B：", allowed_groups={"A/B"}) == "A/B"
    assert _heading_share_class("适用于A类和C类基金份额", allowed_groups={"A/B"}) == ""

    header = ["阶段", "份额净值增长率", "业绩比较基准收益率"]
    def make_ann_table(page, row_y, rate, sec_id):
        cells = [*header, "过去一年", rate, "1.84%"]
        row_ids = [f"cell-{page}-{i}" for i in range(len(cells))]
        srcs = [{
            "source_id": row_ids[i], "page": page, "section_id": sec_id,
            "raw_text": cell, "bbox": [i * 10, row_y, 100, row_y + 12],
            **({"row_source_ids": row_ids} if i >= 3 else {}),
        } for i, cell in enumerate(cells)]
        unit = {
            "kind": "table", "pages": [page], "source_ids": row_ids,
            "markdown": "| 阶段 | 份额净值增长率 | 业绩比较基准收益率 |\n| --- | --- | --- |\n"
                        f"| 过去一年 | {rate} | 1.84% |",
        }
        return srcs, unit

    t7, u7 = make_ann_table(7, 120, "19.62%", "sec_ab")
    t8, u8 = make_ann_table(8, 120, "19.20%", "sec_c")
    ann_cat = {
        "pages": [
            {"sources": [{"source_id": "h1", "page": 7, "bbox": [70, 90, 220, 108], "section_id": "sec_ab", "raw_text": "1．博时信用债券A/B："}, *t7]},
            {"sources": [{"source_id": "h2", "page": 8, "bbox": [70, 90, 220, 108], "section_id": "sec_c", "raw_text": "2．博时信用债券C："}, *t8]},
        ],
        "reader_context": {"status": "READY", "verification": {"ok": True}, "logical_units": [u7, u8]},
    }
    ann_facts = _year_end_report_facts(ann_cat, policy, allowed_share_groups={"A/B"})
    assert {(f["share"], f["fund_return"]) for f in ann_facts} == {("A/B", "19.62%"), ("C", "19.20%")}

    documents = {
        "product_summary": doc(
            fund_code="050011", fund_codes=["050011", "051011"], share_class=None, share_group="A/B",
            compiled_date="2026-09-18", sent_date="2026-09-21",
        ),
        "summary_report_1": doc(
            fund_code="050011", fund_codes=["050011"], share_class=None,
            report_subtype="annual", period_end="2025-12-31", sent_date="2026-03-31",
        ),
    }
    target_facts = [{
        "kind": "year", "year": "2025", "label": "2025", "share": "",
        "fund_return": "19.62%", "benchmark_return": "1.84%", "verified_percent_table": True,
        "evidence": [{"source_id": "img2025", "quote": "2025 19.62% 1.84%"}],
    }]
    perf_res = {i["key"]: i for i in performance_items(
        target_facts, {"summary_report_1": ann_facts}, documents=documents, policy=policy,
    )}
    assert perf_res["annual_nav_performance_chart_2025_A/B"]["status"] == "MATCH"

    fee_sources = [
        {"source_id": "fh0", "page": 3, "raw_text": "费用类别"},
        {"source_id": "fh1", "page": 3, "raw_text": "收费方式/年费率或金额收取方"},
        {"source_id": "f1a", "page": 3, "raw_text": "管理费", "row_source_ids": ["f1a", "f1b"]},
        {"source_id": "f1b", "page": 3, "raw_text": "固定比例0.70%基金管理人、销售机构", "row_source_ids": ["f1a", "f1b"]},
        {"source_id": "f2a", "page": 4, "raw_text": "审计费用", "row_source_ids": ["f2a", "f2b"]},
        {"source_id": "f2b", "page": 4, "raw_text": "80,000.00会计师事务所", "row_source_ids": ["f2a", "f2b"]},
    ]
    fee_cat = {
        "pages": [{"sources": fee_sources}],
        "reader_context": {
            "status": "READY",
            "verification": {"ok": True},
            "logical_units": [{
                "kind": "table",
                "pages": [3, 4],
                "source_ids": [s["source_id"] for s in fee_sources],
                "markdown": "| 费用类别 | 收费方式/年费率或金额收取方 |\n| --- | --- |\n| 管理费 | 固定比例0.70%基金管理人、销售机构 |\n| 审计费用 | 80,000.00会计师事务所 |",
            }],
        },
    }
    fee_facts = _fee_table_facts(fee_cat, policy, [])
    assert [(f["category"], f["value"]) for f in fee_facts] == [("管理费", "0.70%"), ("审计费用", "80,000.00元")]


def test_chart_ratio_header_peizhi_bili_triggers_regional_exclusion_and_asset_match():
    policy = load_policy()
    summary_cat = {
        "pages": [{
            "sources": [
                {"source_id": "s_sec", "page": 2, "raw_text": "(二) 投资组合资产配置图表/区域配置图表", "bbox": [1, 1, 2, 2]},
                {
                    "source_id": "img1",
                    "page": 2,
                    "source_kind": "image_ocr",
                    "locator": "assets/p0002-image1.png",
                    "raw_text": "### 投资组合资产配置图表（2025年9月30日）\n\n| 资产类别 | 配置比例 |\n|---|---:|\n| 固定收益投资 | 96.06% |\n| 其他资产 | 3.94% |",
                    "bbox": [10, 10, 200, 200],
                },
            ]
        }],
        "reader_context": {
            "status": "READY",
            "verification": {"ok": True},
            "logical_units": [
                {"kind": "text", "markdown": "## (二) 投资组合资产配置图表/区域配置图表"},
                {"kind": "image", "markdown": "![原图](assets/p0002-image1.png)"},
            ],
        },
    }
    report_cat = {
        "pages": [{
            "sources": [
                {"source_id": "r_hdr_lbl", "page": 8, "raw_text": "项目", "row_source_ids": ["r_hdr_lbl", "r_hdr_val"], "bbox": [1, 1, 2, 2]},
                {"source_id": "r_hdr_val", "page": 8, "raw_text": "占基金总资产的比例(%)", "row_source_ids": ["r_hdr_lbl", "r_hdr_val"], "bbox": [1, 1, 2, 2]},
                {"source_id": "r_num1", "page": 8, "raw_text": "3", "row_source_ids": ["r_num1", "r_lbl1", "r_val1"], "bbox": [1, 1, 2, 2]},
                {"source_id": "r_lbl1", "page": 8, "raw_text": "固定收益投资", "row_source_ids": ["r_num1", "r_lbl1", "r_val1"], "bbox": [1, 1, 2, 2]},
                {"source_id": "r_val1", "page": 8, "raw_text": "96.06", "row_source_ids": ["r_num1", "r_lbl1", "r_val1"], "bbox": [1, 1, 2, 2]},
                {"source_id": "r_num2", "page": 8, "raw_text": "9", "row_source_ids": ["r_num2", "r_lbl2", "r_val2"], "bbox": [1, 1, 2, 2]},
                {"source_id": "r_lbl2", "page": 8, "raw_text": "其他资产", "row_source_ids": ["r_num2", "r_lbl2", "r_val2"], "bbox": [1, 1, 2, 2]},
                {"source_id": "r_val2", "page": 8, "raw_text": "3.94", "row_source_ids": ["r_num2", "r_lbl2", "r_val2"], "bbox": [1, 1, 2, 2]},
            ]
        }],
        "reader_context": {
            "status": "READY",
            "verification": {"ok": True},
            "logical_units": [{
                "kind": "table",
                "pages": [8],
                "source_ids": ["r_hdr_lbl", "r_hdr_val", "r_num1", "r_lbl1", "r_val1", "r_num2", "r_lbl2", "r_val2"],
                "markdown": "| 序号 | 项目 | 占基金总资产的比例(%) |\n|---|---|---|\n| 3 | 固定收益投资 | 96.06 |\n| 9 | 其他资产 | 3.94 |",
            }],
        },
    }
    rules = [
        {"item_id": "asset_allocation_chart", "label": "资产配置图", "module_id": "investment", "execution_plan": {"source_selection": {"primary_role": "periodic_report"}}},
        {"item_id": "regional_allocation_chart", "label": "区域配置图", "module_id": "investment", "execution_plan": {"source_selection": {"primary_role": "periodic_report"}}},
    ]
    documents = {
        "product_summary": doc(fund_code="040009", share_class="A", compiled_date="2025-12-15", sent_date="2025-12-16"),
        "periodic_report": doc(fund_code="040009", share_class=None, report_subtype="quarterly", period_end="2025-09-30", sent_date="2025-10-28"),
    }
    res = prechecked_disclosures(rules, documents, {"product_summary": summary_cat, "periodic_report": report_cat}, policy)
    assert res["asset_allocation_chart"]["status"] == "MATCH"
    assert res["regional_allocation_chart"]["status"] == "NOT_APPLICABLE"

