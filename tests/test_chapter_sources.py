import hashlib
import json
import asyncio
from pathlib import Path

from app import extraction
from app.chapter_sources import ChapterCache, bind_sources, merge_source_batch_modules, resolve_data_columns, source_catalogue, source_catalogue_batches, source_gaps
from app.rule_compiler import load_investment_rule_definitions, read_rule_source

_, EXECUTION_PLANS, MODULE_RULES = load_investment_rule_definitions()
ASSET_RULE, INDUSTRY_RULE, STOCK_RULE = (
    next(rule for rule in MODULE_RULES if rule["rule_id"] == rule_id)
    for rule_id in ("investment.asset_allocation", "investment.industry_stock_portfolio", "investment.stock_holdings")
)


def test_cross_page_chapters_cover_all_real_source_rows():
    rule_texts = {rule["rule_id"]: read_rule_source(rule["file"]) for rule in MODULE_RULES}
    from app.pdf_document import page_tables, verified_conversion

    for filename, expected_pages in [
        ("易方达上证50交易型开放式指数证券投资基金更新的招募说明书.pdf", [55, 56]),
        ("易方达上证50交易型开放式指数证券投资基金2025年第4季度报告.pdf", [9, 10]),
        ("易方达上证50交易型开放式指数证券投资基金2026年第2季度报告.pdf", [9, 10]),
    ]:
        path = Path("assets") / filename
        content = path.read_bytes()
        document, pages = extraction._read_pdf(content, filename)
        try:
            conversion = verified_conversion(content)
            markdown = conversion["reader_markdown"]
            contexts = extraction._chapter_contexts(extraction._anydoc_sections(markdown, rule_texts), pages, rule_texts)
            selected = {page["physical_page"] for context in contexts.values() for page in context["physical_pages"]}
            native = page_tables(conversion)
            tables = {page: native.get(page, []) for page in selected}
            maps = extraction._header_column_maps(
                tables, {rule["rule_id"]: extraction._header_aliases(EXECUTION_PLANS[rule["rule_id"]]) for rule in MODULE_RULES},
                required_fields_by_rule={rule["rule_id"]: set(rule["fields"]) for rule in MODULE_RULES},
                column_tolerance=extraction._cross_page_column_tolerance(),
            )
            assert [page["physical_page"] for page in contexts[INDUSTRY_RULE["rule_id"]]["physical_pages"]] == expected_pages
            for rule, expected in zip((ASSET_RULE, INDUSTRY_RULE, STOCK_RULE), (12, 20, 10)):
                context = contexts[rule["rule_id"]]
                active_rule = extraction._rule_for_execution_plan(rule, EXECUTION_PLANS[rule["rule_id"]])
                sources = source_catalogue(context, active_rule, tables, maps, hashlib.sha256(content).hexdigest())
                assert len(sources) == expected
                assert source_gaps(context, sources, active_rule) == []
                assert all(source["source_kind"] == "table_row" for source in sources.values())
                assert all(source["document_role"] == "periodic_report" for source in sources.values())
                assert all(len(source["source_id"]) == 24 for source in sources.values())
                assert all(source["bbox"] and len(source["bbox"]) == 4 for source in sources.values())
                assert all(source["raw_text"] and source["page"] > 0 for source in sources.values())
                money_field = "amount" if rule is ASSET_RULE else "fair_value"
                assert all(source["fields"][money_field]["unit"] == "元" for source in sources.values())
                if rule is INDUSTRY_RULE:
                    assert any("合计" in source["cells"] for source in sources.values())
        finally:
            document.close()


def test_source_binding_rejects_missing_duplicate_and_foreign_rows_and_preserves_zero():
    base_rule = INDUSTRY_RULE
    rule = extraction._rule_for_execution_plan(base_rule, EXECUTION_PLANS[base_rule["rule_id"]])
    records = {
        "p2t0r1": {"page": 2, "cells": ["B", "采矿业", "0", "-"],
                    "mapping": {"industry_code": 0, "industry_name": 1},
                    "fields": {"fair_value": {"raw_text": "0"}, "ratio_of_net_assets": {"raw_text": "-"}}},
        "p3t0r1": {"page": 3, "cells": ["", "合计", "0", "-"], "mapping": {}, "fields": {}},
    }
    module = {"found": True, "rows": [
        {"source_id": "p2t0r1", "row_label": "采矿业", "industry_code": "WRONG", "fields": {"fair_value": "999"}},
        {"source_id": "p2t0r1", "row_label": "重复"},
        {"source_id": "p99t0r1", "row_label": "其他章节"},
    ]}
    bound = bind_sources(module, records, rule)
    assert bound["rows"][0]["fields"]["fair_value"]["raw_text"] == "0"
    assert bound["rows"][0]["industry_code"] == "B"
    assert len(bound["rows"]) == 1
    assert bound["source_coverage"]["missing"] == ["p3t0r1"]
    assert bound["source_warnings"]


def test_source_binding_uses_rule_declared_identity_fields_without_domain_field_list():
    rule = {
        "rule_id": "synthetic.contracts",
        "fields": {"notional": "名义金额"},
        "row_matching": {
            "identity_fields": ["row_key"],
            "fallback_identity_fields": ["contract_code"],
            "scope_fields": ["share_class"],
            "hierarchy_fields": [],
            "identity_headers": {"contract_code": ["合约代码"], "share_class": ["份额类别"]},
        },
    }
    records = {
        "source-1": {
            "page": 7,
            "cells": ["IF2609", "A类", "1,250.00"],
            "mapping": {"contract_code": 0, "share_class": 1},
            "fields": {"notional": {"raw_text": "1,250.00"}},
        },
    }

    bound = bind_sources({"rows": [{"source_id": "source-1", "row_label": "IF2609"}]}, records, rule)

    assert bound["rows"][0]["contract_code"] == "IF2609"
    assert bound["rows"][0]["share_class"] == "A类"
    assert bound["rows"][0]["fields"]["notional"]["raw_text"] == "1,250.00"


def test_industry_table_without_optional_code_column_still_builds_numeric_sources():
    rule = INDUSTRY_RULE
    rule_text = read_rule_source(rule["file"])
    matrix = [
        ["行业类别", "公允价值（人民币元）", "占基金资产净值比例（%）"],
        ["采矿业", "590,532,437.70", "12.41"],
        ["制造业", "1,669,817,146.80", "35.08"],
    ]
    def make_table(rows):
        cell_rows = []
        for row_index in range(len(rows)):
            y0 = row_index * 20
            cell_rows.append([[index * 100, y0, (index + 1) * 100, y0 + 20] for index in range(3)])
        return {"matrix": rows, "columns": 3, "cells_by_row": cell_rows, "page_width": 300}

    adjacent_market_table = make_table([
        ["国家（地区）", "公允价值（人民币元）", "占基金资产净值比例（%）"],
        ["美国", "17,686,928,778.66", "90.85"],
        ["合计", "17,686,928,778.66", "90.85"],
    ])
    industry_table = make_table(matrix)
    tables = {1: [adjacent_market_table, industry_table]}
    maps = extraction._header_column_maps(
        tables,
        {rule["rule_id"]: extraction._header_aliases(EXECUTION_PLANS[rule["rule_id"]])},
        required_fields_by_rule={rule["rule_id"]: set(rule["fields"])},
        column_tolerance=0.015,
    )

    fair_value_field = next(field for field, label in rule["fields"].items() if "公允价值" in label)
    ratio_field = next(field for field, label in rule["fields"].items() if "比例" in label)
    numeric_columns = {fair_value_field: 1, ratio_field: 2}
    assert maps[rule["rule_id"]][1][0] == numeric_columns
    assert maps[rule["rule_id"]][1][1] == {
        "industry_name": 0,
        **numeric_columns,
    }
    context = {
        "physical_pages": [{"physical_page": 1}],
        "section_markdown": "|行业类别|公允价值（人民币元）|占基金资产净值比例（%）|\n"
                            "|采矿业|590,532,437.70|12.41|\n"
                            "|制造业|1,669,817,146.80|35.08|",
    }
    sources = source_catalogue(context, rule, tables, maps, "doc-hash")

    assert len(sources) == 2
    assert {source["cells"][0] for source in sources.values()} == {"采矿业", "制造业"}
    assert all(source["source_ref"]["table"] == 1 for source in sources.values())
    assert all(set(rule["fields"]).issubset(source["fields"]) for source in sources.values())


def test_large_source_catalogue_batches_preserve_headers_headings_and_exact_coverage():
    records = {
        f"id-{index}": {"source_id": f"id-{index}", "page": 4,
                        "source_ref": {"table": 0, "row": index + 1},
                        "cells": [str(index), f"证券{index}"]}
        for index in range(7)
    }
    context = {"section_markdown": "## 投资组合\n### 指数投资\n<table></table>"}
    tables = {4: [{"matrix": [["序号", "名称"], *[[str(i), f"证券{i}"] for i in range(7)]]}]}

    batches = source_catalogue_batches(context, records, tables, max_chars=180)

    assert len(batches) > 1
    assert [row["source_id"] for batch in batches for row in batch["rows"]] == list(records)
    assert all(batch["section_headings"] == ["## 投资组合", "### 指数投资"] for batch in batches)
    assert all(batch["table"]["headers"] == [["序号", "名称"], ["0", "证券0"], ["1", "证券1"]]
               for batch in batches)


def test_source_batches_bind_rows_to_their_matching_markdown_subsection():
    markdown = """## 股票投资明细
### 指数投资
<table>
<tr><td>代码</td><td>名称</td></tr>
<tr><td>600001</td><td>指数证券</td></tr>
</table>
### 积极投资
<!-- source-pages: 53,54 -->
<table>
<tr><td>代码</td><td>名称</td></tr>
<tr><td>688001</td><td>积极证券</td></tr>
</table>"""
    records = {
        "active-row": {"source_id": "active-row", "page": 54,
                       "source_ref": {"table": 0, "row": 1},
                       "cells": ["688001", "积极证券"]},
    }
    tables = {54: [{"matrix": [["代码", "名称"], ["688001", "积极证券"]]}]}

    batches = source_catalogue_batches(
        {"section_markdown": markdown}, records, tables, max_chars=1000,
    )

    assert len(batches) == 1
    assert batches[0]["section_headings"] == ["## 股票投资明细", "### 积极投资"]
    assert batches[0]["rows"][0]["source_id"] == "active-row"


def test_source_batches_pack_continued_pages_with_matching_headers_or_headerless_continuation():
    context = {"section_markdown": "# 十一、基金的业绩\n## （一）基金净值表现\n<table></table>"}
    records = {
        "r1": {"source_id": "r1", "page": 10, "source_ref": {"table": 0, "row": 1}, "cells": ["2022", "1.0%"]},
        "r2": {"source_id": "r2", "page": 11, "source_ref": {"table": 0, "row": 1}, "cells": ["2023", "2.0%"]},
        "r3": {"source_id": "r3", "page": 12, "source_ref": {"table": 0, "row": 0}, "cells": ["2024", "3.0%"]},
        # Separate table on same page 12 must not merge into table 0
        "r4": {"source_id": "r4", "page": 12, "source_ref": {"table": 1, "row": 1}, "cells": ["2024", "4.0%"]},
        # Consecutive page 13 with different header must start a new batch
        "r5": {"source_id": "r5", "page": 13, "source_ref": {"table": 0, "row": 1}, "cells": ["其它", "5.0%"]},
    }
    hdr = ["阶段", "净值增长率"]
    tables = {
        10: [{"matrix": [hdr, ["2022", "1.0%"]]}],
        11: [{"matrix": [hdr, ["2023", "2.0%"]]}],
        12: [
            {"matrix": [["2024", "3.0%"]]},  # headerless continuation
            {"matrix": [hdr, ["2024", "4.0%"]]},  # separate table 1 on page 12
        ],
        13: [{"matrix": [["项目", "数值"], ["其它", "5.0%"]]}],
    }

    batches = source_catalogue_batches(context, records, tables, max_chars=24000)

    assert len(batches) == 3
    assert [r["source_id"] for r in batches[0]["rows"]] == ["r1", "r2", "r3"]
    assert [r["page"] for r in batches[0]["rows"]] == [10, 11, 12]
    assert [r["source_id"] for r in batches[1]["rows"]] == ["r4"]
    assert [r["source_id"] for r in batches[2]["rows"]] == ["r5"]


def test_batch_merge_marks_missing_source_rows_and_merges_scope_conservatively():
    records = {"a": {}, "b": {}, "c": {}}
    merged = merge_source_batch_modules([
        {"found": True, "scope": {"market_scope": "domestic", "investment_scope": "index"},
         "rows": [{"source_id": "a"}, {"source_id": "b"}]},
        {"found": True, "scope": {"market_scope": "hk_connect", "investment_scope": "active"},
         "rows": [{"source_id": "b"}]},
    ], records)

    assert merged["scope"] == {"market_scope": "all", "investment_scope": "all"}
    assert merged["source_coverage"] == {"expected": 3, "covered": 2, "missing": ["c"]}
    assert len(merged["source_warnings"]) == 2


def test_source_gaps_detects_unmapped_plain_text_continuation_row_without_row_name_rules():
    rule = ASSET_RULE
    context = {"section_markdown": "|8|其他各项资产|10|1|\n第 44 页 共 65 页\n合计 110 100 注：表格口径说明。"}
    field_values = dict(zip(rule["fields"], ["10", "1"]))
    records = {"row1": {"cells": ["8", "其他各项资产", "10", "1"],
                         "fields": {field: {"raw_text": value} for field, value in field_values.items()}}}

    gaps = source_gaps(context, records, rule)

    assert gaps == ["合计 110 100 注：表格口径说明。"]


def test_source_gaps_ignores_page_image_links_in_plain_text_completeness_scan():
    context = {
        "section_markdown": """<table>
<tr><td>行业</td><td>金额</td><td>比例</td></tr>
<tr><td>采矿业</td><td>10.00</td><td>0.10</td></tr>
</table>
<!-- source-pages: 37 -->
![原图：物理页 37](assets/p0037-image1.png)"""
    }
    records = {
        "row-1": {
            "cells": ["采矿业", "10.00", "0.10"],
            "fields": {
                "amount": {"raw_text": "10.00"},
                "ratio": {"raw_text": "0.10"},
            },
        }
    }
    rule = {"fields": ["amount", "ratio"]}

    assert source_gaps(context, records, rule) == []


def test_source_gaps_ignores_parenthesized_subheading_without_hash():
    context = {
        "section_markdown": (
            "（3）其他资产构成\n"
            "<table>\n"
            "<tr><td>序号</td><td>名称</td><td>金额（元）</td></tr>\n"
            "<tr><td>1</td><td>存出保证金</td><td>100.00</td></tr>\n"
            "</table>"
        )
    }
    records = {
        "row-1": {
            "cells": ["1", "存出保证金", "100.00"],
            "fields": {"amount": {"raw_text": "100.00"}},
        }
    }
    rule = {"fields": ["amount"]}

    assert source_gaps(context, records, rule) == []


def test_merged_header_columns_bind_to_body_cells_by_horizontal_geometry():
    rule = INDUSTRY_RULE
    table = {
        "matrix": [
            ["", "代码", "", "", "行业类别", "公允价值（元）", "占基金资产净值比例(%)", ""],
            ["A", None, None, "农、林、牧、渔业", None, "10.00", "0.10", None],
        ],
        "columns": 8,
        "cells_by_row": [
            [[76, 0, 82, 10], [82, 0, 111, 10], [111, 0, 117, 10], [117, 0, 122, 10],
             [122, 0, 208, 10], [208, 0, 369, 10], [369, 0, 513, 10], [513, 0, 519, 10]],
            [[76, 10, 117, 30], None, None, [117, 10, 208, 30], None,
             [208, 10, 369, 30], [369, 10, 519, 30], None],
        ],
        "page_width": 595,
    }
    fair_value_field = next(field for field, label in rule["fields"].items() if "公允价值" in label)
    ratio_field = next(field for field, label in rule["fields"].items() if "比例" in label)
    mapping = {"industry_code": 1, "industry_name": 4, fair_value_field: 5, ratio_field: 6}
    resolved = resolve_data_columns(table, mapping, 1)
    assert resolved == {"industry_code": 0, "industry_name": 3, fair_value_field: 5, ratio_field: 6}

    context = {"section_markdown": "|A|农、林、牧、渔业|10.00|0.10|", "physical_pages": [{"physical_page": 10}]}
    records = source_catalogue(context, rule, {10: [table]}, {rule["rule_id"]: {10: {0: mapping}}})
    record = next(iter(records.values()))
    assert record["mapping"] == resolved
    assert record["fields"][fair_value_field]["raw_text"] == "10.00"
    assert record["fields"][ratio_field]["raw_text"] == "0.10"


def test_headerless_continuation_inherits_column_centers_across_different_grid_counts():
    rule = INDUSTRY_RULE
    previous = {
        "matrix": [["", "代码", "", "", "行业类别", "公允价值（元）", "占基金资产净值比例(%)", ""],
                   ["A", None, None, "农业", None, "10.00", "0.10", ""]],
        "columns": 8,
        "cells_by_row": [
            [[76, 0, 82, 10], [82, 0, 111, 10], [111, 0, 117, 10], [117, 0, 122, 10],
             [122, 0, 208, 10], [208, 0, 369, 10], [369, 0, 513, 10], [513, 0, 519, 10]],
            [[76, 10, 117, 30], None, None, [117, 10, 208, 30], None,
             [208, 10, 369, 30], [369, 10, 519, 30], None],
        ], "page_width": 595,
    }
    continued = {
        "matrix": [["B", "采矿业", "20.00", "0.20"]],
        "columns": 4,
        "cells_by_row": [[[76, 0, 117, 20], [117, 0, 208, 20], [208, 0, 369, 20], [369, 0, 519, 20]]],
        "page_width": 595,
    }
    rules = {rule["rule_id"]: extraction._header_aliases(EXECUTION_PLANS[rule["rule_id"]])}
    maps = extraction._header_column_maps(
        {1: [previous], 2: [continued]}, rules,
        required_fields_by_rule={rule["rule_id"]: set(rule["fields"])},
        column_tolerance=0.02,
    )

    inherited = maps[rule["rule_id"]][2][0]
    assert extraction._tables_have_compatible_columns(previous, continued, 0.02) is False
    fair_value_field = next(field for field, label in rule["fields"].items() if "公允价值" in label)
    ratio_field = next(field for field, label in rule["fields"].items() if "比例" in label)
    assert resolve_data_columns(continued, inherited, 0, rule["rule_id"]) == {
        "industry_code": 0, "industry_name": 1, fair_value_field: 2, ratio_field: 3,
    }


def test_cached_chapter_is_invalidated_by_rules_document_and_model_and_corruption(tmp_path, monkeypatch):
    monkeypatch.setenv("PROSPECTUS_CACHE_DIR", str(tmp_path))
    cache = ChapterCache()
    namespace = {"model": "model-a", "document_hash": "doc-a"}
    key = cache.key(namespace, "system", "rules-a")
    cache.save(key, '{"found":true,"rows":[]}')
    assert cache.load(key)["response"] == '{"found":true,"rows":[]}'
    assert cache.load(cache.key(namespace, "system", "rules-b")) is None
    assert cache.load(cache.key({**namespace, "model": "model-b"}, "system", "rules-a")) is None
    assert cache.load(cache.key({**namespace, "document_hash": "doc-b"}, "system", "rules-a")) is None
    (tmp_path / f"{key}.json").write_text(json.dumps({"key": "wrong", "response": ""}))
    assert cache.load(key) is None


def test_source_address_resolves_duplicate_labels_but_rejects_wrong_values():
    tables = {1: [{"matrix": [["重复项目", "1"], ["重复项目", "2"]],
                   "cells_by_row": [[[0, 0, 10, 10], [10, 0, 20, 10]], [[0, 10, 10, 20], [10, 10, 20, 20]]]}]}
    maps = {"module": {1: {0: {"amount": 1}}}}
    assert extraction._referenced_bbox(tables, maps, 1, "module", "重复项目", "2", "amount", {"table": 0, "row": 1}) == [10.0, 10.0, 20.0, 20.0]
    assert extraction._referenced_bbox(tables, maps, 1, "module", "重复项目", "1", "amount", {"table": 0, "row": 1}) is None
    assert extraction._referenced_bbox(tables, maps, 1, "module", "其他行", "2", "amount", {"table": 0, "row": 1}) is None


def test_invalid_json_retries_only_the_failed_chapter():
    class Provider:
        def __init__(self):
            self.calls = {}

        async def generate_text(self, system, prompt):
            rule_id = next(rule["rule_id"] for rule in MODULE_RULES if f"模块：{rule['rule_id']}。" in prompt)
            self.calls[rule_id] = self.calls.get(rule_id, 0) + 1
            if rule_id == INDUSTRY_RULE["rule_id"] and self.calls[rule_id] == 1:
                return '{"found":'
            return '{"found":true,"rows":[]}'

    provider = Provider()
    result = asyncio.run(extraction._extract_chapters(
        "sample.pdf", "periodic_report", provider, {}, [],
        {rule["rule_id"]: read_rule_source(rule["file"]) for rule in MODULE_RULES},
        {}, {}, set(), None, False, "sample", None,
    ))
    assert provider.calls == {rule["rule_id"]: 2 if rule is INDUSTRY_RULE else 1 for rule in MODULE_RULES}
    assert len(result["modules"]) == len(MODULE_RULES)


def test_table_fast_path_groups_logical_tables_and_expands_rows():
    from app.chapter_sources import (
        bind_sources,
        can_use_table_fast_path,
        expand_table_classifications,
        table_classification_groups,
    )

    rule = {**STOCK_RULE, "row_matching": EXECUTION_PLANS["investment.stock_holdings"]["row_matching"]}
    records = {}
    for index in range(1, 46):
        page = 1 if index <= 25 else 2 if index <= 35 else 3
        table_idx = 0 if index <= 35 else 1
        code = f"{600000 + index:06d}"
        name = f"样本股票{index}"
        records[f"p{page}_t{table_idx}_r{index}"] = {
            "source_id": f"p{page}_t{table_idx}_r{index}",
            "page": page,
            "source_ref": {"table": table_idx, "row": index},
            "mapping": {"security_code": 1, "security_name": 2, "shares": 3, "fair_value": 4, "nav_ratio": 5},
            "cells": [str(index), code, name, "100", "1,000.00", "0.50"],
            "fields": {
                "security_code": {"raw_text": code, "normalized_value": code},
                "security_name": {"raw_text": name, "normalized_value": name},
                "shares": {"raw_text": "100", "normalized_value": "100"},
                "fair_value": {"raw_text": "1,000.00", "normalized_value": "1000.00"},
                "nav_ratio": {"raw_text": "0.50", "normalized_value": "0.50"},
            },
            "cell_boxes": {k: [0.0, 0.0, 10.0, 10.0] for k in ("security_code", "security_name", "shares", "fair_value", "nav_ratio")},
        }

    assert can_use_table_fast_path(records, rule) is True
    assert can_use_table_fast_path(dict(list(records.items())[:40]), rule) is False
    assert can_use_table_fast_path(records, {**rule, "row_matching": {**rule["row_matching"], "hierarchy_fields": ["category"]}}) is False

    tables = {
        1: [{"matrix": [["序号", "股票代码", "股票名称", "数量（股）", "公允价值（元）", "占基金资产净值比例（％）"]]}],
        2: [{"matrix": [["序号", "股票代码", "股票名称", "数量（股）", "公允价值（元）", "占基金资产净值比例（％）"]]}],
        3: [
            {"matrix": []},
            {"matrix": [["序号", "股票代码", "股票名称", "数量（股）", "公允价值（元）", "占基金资产净值比例（％）"]]},
        ],
    }
    section_markdown = (
        "### 1.2 指数投资股票明细\n"
        "<table><tr><th>序号</th><th>股票代码</th><th>股票名称</th><th>数量（股）</th><th>公允价值（元）</th><th>占基金资产净值比例（％）</th></tr>"
        "<tr><td>1</td><td>600001</td><td>样本股票1</td><td>100</td><td>1,000.00</td><td>0.50</td></tr>"
        "<tr><td>26</td><td>600026</td><td>样本股票26</td><td>100</td><td>1,000.00</td><td>0.50</td></tr></table>\n"
        "### 1.3 积极投资股票明细\n"
        "<table><tr><th>序号</th><th>股票代码</th><th>股票名称</th><th>数量（股）</th><th>公允价值（元）</th><th>占基金资产净值比例（％）</th></tr>"
        "<tr><td>36</td><td>600036</td><td>样本股票36</td><td>100</td><td>1,000.00</td><td>0.50</td></tr></table>\n"
    )
    groups = table_classification_groups({"section_markdown": section_markdown}, records, tables)
    assert [len(group["source_ids"]) for group in groups] == [35, 10]
    assert groups[0]["pages"] == [1, 2]
    assert groups[1]["pages"] == [3]

    expanded = expand_table_classifications(
        {
            "found": True,
            "scope": {"disclosure_scope": "all"},
            "table_classifications": [
                {"table_id": groups[0]["table_id"], "investment_scope": "指数投资"},
                {"table_id": groups[1]["table_id"], "investment_scope": "积极投资"},
            ],
        },
        groups,
        records,
        rule,
    )
    bound = bind_sources(expanded, records, rule)
    assert bound["source_warnings"] == []
    assert len(bound["rows"]) == 45
    assert bound["rows"][0]["investment_scope"] == "指数投资"
    assert bound["rows"][34]["investment_scope"] == "指数投资"
    assert bound["rows"][35]["investment_scope"] == "积极投资"
    assert bound["rows"][0]["fields"]["fair_value"]["raw_text"] == "1,000.00"


def test_table_fast_path_supports_generic_identity_fields():
    from app.chapter_sources import (
        bind_sources,
        can_use_table_fast_path,
        expand_table_classifications,
        table_classification_groups,
    )

    generic_rule = {
        "rule_id": "investment.generic_contracts",
        "title": "衍生品合约明细",
        "fields": ["market_value"],
        "field_operations": {"market_value": "decimal"},
        "row_matching": {
            "identity_fields": ["contract_code", "contract_name"],
            "scope_fields": ["market_scope"],
            "required_scope_fields": [],
            "hierarchy_fields": [],
            "fallback_identity_fields": [],
        },
    }
    records = {}
    for index in range(1, 42):
        code = f"IF25{index:02d}"
        name = f"股指合约{index}"
        records[f"p1_t0_r{index}"] = {
            "source_id": f"p1_t0_r{index}",
            "page": 1,
            "source_ref": {"table": 0, "row": index},
            "mapping": {"contract_code": 0, "contract_name": 1, "market_value": 2},
            "cells": [code, name, "500.00"],
            "fields": {
                "contract_code": {"raw_text": code, "normalized_value": code},
                "contract_name": {"raw_text": name, "normalized_value": name},
                "market_value": {"raw_text": "500.00", "normalized_value": "500.00"},
            },
            "cell_boxes": {k: [0.0, 0.0, 10.0, 10.0] for k in ("contract_code", "contract_name", "market_value")},
        }

    assert can_use_table_fast_path(records, generic_rule) is True
    tables = {1: [{"matrix": [["合约代码", "合约名称", "合约市值"]]}]}
    groups = table_classification_groups({"section_markdown": "### 衍生品合约明细"}, records, tables)
    expanded = expand_table_classifications(
        {
            "found": True,
            "scope": {"disclosure_scope": "all"},
            "table_classifications": [{"table_id": groups[0]["table_id"], "market_scope": "境内"}],
        },
        groups,
        records,
        generic_rule,
    )
    assert expanded["rows"][0]["row_key"] == "IF2501"
    assert expanded["rows"][0]["row_label"] == "股指合约1"
    assert expanded["rows"][0]["market_scope"] == "境内"
    bound = bind_sources(expanded, records, generic_rule)
    assert bound["source_warnings"] == []
    assert len(bound["rows"]) == 41


def test_source_catalogue_excludes_same_page_alien_table_sharing_total_row_and_keeps_real_continuation():
    rule = INDUSTRY_RULE
    fair_value_field = next(field for field, label in rule["fields"].items() if "公允价值" in label)
    ratio_field = next(field for field, label in rule["fields"].items() if "比例" in label)

    def make_table(rows):
        cell_rows = [
            [[col * 100, row_idx * 20, (col + 1) * 100, (row_idx + 1) * 20] for col in range(3)]
            for row_idx in range(len(rows))
        ]
        return {"matrix": rows, "columns": 3, "cells_by_row": cell_rows, "page_width": 300}

    # Case 1: Page 8 has 5.2 Country table ending with identical 合计 row + 5.3 Industry table
    alien_country_table = make_table([
        ["国家（地区）", "公允价值（人民币元）", "占基金资产净值比例（%）"],
        ["美国", "9,035,994,303.10", "92.39"],
        ["合计", "9,035,994,303.10", "92.39"],
    ])
    spilled_prior_total = make_table([
        ["合计", "9,035,994,303.10", "92.39"],
    ])
    industry_table = make_table([
        ["行业类别", "公允价值（人民币元）", "占基金资产净值比例(%)"],
        ["能源", "43,764,923.36", "0.45"],
        ["合计", "9,035,994,303.10", "92.39"],
    ])
    tables = {8: [alien_country_table, spilled_prior_total, industry_table]}
    maps = {
        rule["rule_id"]: {
            8: {
                0: {fair_value_field: 1, ratio_field: 2},
                1: {fair_value_field: 1, ratio_field: 2},
                2: {"industry_name": 0, fair_value_field: 1, ratio_field: 2},
            }
        }
    }
    context = {
        "physical_pages": [{"physical_page": 8}],
        "section_markdown": (
            "## 5.3 报告期末按行业分类的股票投资组合\n"
            "|行业类别|公允价值（人民币元）|占基金资产净值比例(%)|\n"
            "|能源|43,764,923.36|0.45|\n"
            "|合计|9,035,994,303.10|92.39|"
        ),
    }
    sources = source_catalogue(context, rule, tables, maps, "doc-hash-1")
    assert len(sources) == 2
    assert [s["cells"][0] for s in sources.values()] == ["能源", "合计"]
    assert all(s["source_ref"]["table"] == 2 for s in sources.values())

    # Case 2: Genuine 1-row cross-page 合计 continuation on Page 9 whose 合计 row is NOT in table 0
    page8_body = make_table([
        ["行业类别", "公允价值（人民币元）", "占基金资产净值比例(%)"],
        ["能源", "43,764,923.36", "0.45"],
    ])
    page9_total = make_table([
        ["合计", "9,035,994,303.10", "92.39"],
    ])
    tables2 = {8: [page8_body], 9: [page9_total]}
    maps2 = {
        rule["rule_id"]: {
            8: {0: {"industry_name": 0, fair_value_field: 1, ratio_field: 2}},
            9: {0: {fair_value_field: 1, ratio_field: 2}},
        }
    }
    context2 = {
        "physical_pages": [{"physical_page": 8}, {"physical_page": 9}],
        "section_markdown": context["section_markdown"],
    }
    sources2 = source_catalogue(context2, rule, tables2, maps2, "doc-hash-2")
    assert len(sources2) == 2
    assert [(s["page"], s["cells"][0]) for s in sources2.values()] == [(8, "能源"), (9, "合计")]


def test_merge_cross_page_continuation_rows_and_markdown_rows():
    from app.chapter_sources import markdown_rows, merge_cross_page_continuation_rows

    p73_table = {
        "matrix": [
            ["序号", "公司名称(英文)", "公司名称(中文)", "证券代码", "所在证券市场", "所属国家（地区）", "数量(股)", "公允价值（人民币元）", "占基金资产净值比例(%)"],
            ["7 ", "ALPHABET ", "谷歌", "GOOGL ", "美国 ", "美国 ", "149,228 ", "328,303,748.88 ", "3.36 "],
        ],
        "cells_by_row": [
            [[col * 50, 0, (col + 1) * 50, 20] for col in range(9)],
            [[col * 50, 700, (col + 1) * 50, 720] for col in range(9)],
        ],
    }
    p74_table = {
        "matrix": [
            ["", "INC-CL A ", "公司 ", "US ", "", "", "", "", ""],
            ["8 ", "ALPHABET INC-CL C ", "谷歌公司 ", "GOOG US ", "美国 ", "美国 ", "138,697 ", "305,915,296.02 ", "3.13 "],
        ],
        "cells_by_row": [
            [[col * 50, 50, (col + 1) * 50, 70] for col in range(9)],
            [[col * 50, 75, (col + 1) * 50, 95] for col in range(9)],
        ],
    }
    table_cache = {73: [p73_table], 74: [p74_table]}
    merge_cross_page_continuation_rows(table_cache)

    assert table_cache[73][0]["matrix"][-1] == [
        "7", "ALPHABET INC-CL A", "谷歌公司", "GOOGL US", "美国", "美国", "149,228", "328,303,748.88", "3.36"
    ]
    assert len(table_cache[74][0]["matrix"]) == 1
    assert table_cache[74][0]["matrix"][0][0].strip() == "8"
    assert len(table_cache[74][0]["cells_by_row"]) == 1

    # Negative case: repeated header row or numeric continuation row on next page must not merge
    neg_cache = {
        1: [{
            "matrix": [["1", "NVIDIA CORP", "NVDA US", "100.00", "5.00"]],
            "cells_by_row": [[[col * 50, 700, (col + 1) * 50, 720] for col in range(5)]],
        }],
        2: [{
            "matrix": [
                ["序号", "公司名称", "代码", "金额", "占比"],
                ["2", "APPLE INC", "AAPL US", "200.00", "6.00"],
            ],
            "cells_by_row": [
                [[col * 50, 50, (col + 1) * 50, 70] for col in range(5)],
                [[col * 50, 75, (col + 1) * 50, 95] for col in range(5)],
            ],
        }],
    }
    merge_cross_page_continuation_rows(neg_cache)
    assert len(neg_cache[2][0]["matrix"]) == 2
    assert neg_cache[1][0]["matrix"][0][1] == "NVIDIA CORP"

    # Markdown HTML <tr> wrapped continuation rows merge identically and report no source_gaps
    md = (
        "<table>"
        "<tr><td>7</td><td>ALPHABET</td><td>谷歌</td><td>GOOGL</td><td>美国</td><td>美国</td><td>149,228</td><td>328,303,748.88</td><td>3.36</td></tr>"
        "<tr><td></td><td>INC-CL A</td><td>公司</td><td>US</td><td></td><td></td><td></td><td></td><td></td></tr>"
        "</table>"
    )
    rows = markdown_rows(md)
    assert rows == [["7", "ALPHABET INC-CL A", "谷歌公司", "GOOGL US", "美国", "美国", "149,228", "328,303,748.88", "3.36"]]
    rule = {
        "rule_id": "investment.stock_holdings",
        "fields": ("holding_quantity", "fair_value", "nav_ratio"),
        "field_operations": {"holding_quantity": "decimal", "fair_value": "decimal", "nav_ratio": "decimal"},
    }
    fake_records = {
        "s1": {
            "cells": rows[0],
            "fields": {
                "holding_quantity": {"raw_text": "149,228"},
                "fair_value": {"raw_text": "328,303,748.88"},
                "nav_ratio": {"raw_text": "3.36"},
            },
        }
    }
    assert source_gaps({"section_markdown": md}, fake_records, rule) == []


def test_merge_continuation_rows_handles_same_page_intra_table_wraps():
    from app.chapter_sources import merge_cross_page_continuation_rows

    p74_table = {
        "matrix": [
            ["序号", "衍生品类别", "衍生品名称", "公允价值（人民币元）", "占基金资产净值比例(%)"],
            ["1", "期货品种_", "NQ2603", "-", "-"],
            ["", "股指", "", "", ""],
        ],
        "cells_by_row": [
            [[col * 60, 10, (col + 1) * 60, 25] for col in range(5)],
            [[col * 60, 30, (col + 1) * 60, 45] for col in range(5)],
            [[col * 60, 45, (col + 1) * 60, 58] for col in range(5)],
        ],
    }
    table_cache = {74: [p74_table]}
    merge_cross_page_continuation_rows(table_cache)
    assert table_cache[74][0]["matrix"] == [
        ["序号", "衍生品类别", "衍生品名称", "公允价值（人民币元）", "占基金资产净值比例(%)"],
        ["1", "期货品种_股指", "NQ2603", "-", "-"],
    ]
    assert len(table_cache[74][0]["cells_by_row"]) == 2


def test_source_gaps_ignores_date_subtitles_while_keeping_dated_numeric_rows():
    rule = {"fields": ("nav_growth_rate", "benchmark_return_rate")}
    records = {
        "r1": {
            "cells": ["2024年1月1日至2024年12月31日", "10.00%", "9.50%"],
            "fields": {
                "nav_growth_rate": {"raw_text": "10.00%"},
                "benchmark_return_rate": {"raw_text": "9.50%"},
            },
        }
    }
    subtitle_md = (
        "## 九、基金的业绩\n"
        "（截止时间 2025 年6 月30 日）\n"
        "（截至 2025-12-31）\n"
        "<table><tr><td>2024年1月1日至2024年12月31日</td><td>10.00%</td><td>9.50%</td></tr></table>\n"
    )
    assert source_gaps({"section_markdown": subtitle_md}, records, rule) == []

    missing_row_md = subtitle_md + "2023年1月1日至2023年12月31日 12.34% 11.20%\n"
    assert source_gaps({"section_markdown": missing_row_md}, records, rule) == [
        "2023年1月1日至2023年12月31日 12.34% 11.20%"
    ]


def test_source_batches_preserve_plain_text_share_captions_before_tables():
    markdown = """# 十、基金的业绩
## （一）基金净值表现
华安稳定收益债券A 类基金份额净值增长率与同期业绩比较基准收益率比较表
<table>
<tr><td>阶段</td><td>份额净值增长率</td><td>业绩比较基准收益率</td></tr>
<tr><td>2024-01-01 至 2024-12-31</td><td>7.46%</td><td>8.32%</td></tr>
</table>
华安稳定收益债券B 类基金份额净值增长率与同期业绩比较基准收益率比较表
<table>
<tr><td>阶段</td><td>份额净值增长率</td><td>业绩比较基准收益率</td></tr>
<tr><td>2024-01-01 至 2024-12-31</td><td>7.03%</td><td>8.32%</td></tr>
</table>"""
    records = {
        "a-row": {"source_id": "a-row", "page": 112, "source_ref": {"table": 0, "row": 1}, "cells": ["2024-01-01 至 2024-12-31", "7.46%", "8.32%"]},
        "b-row": {"source_id": "b-row", "page": 113, "source_ref": {"table": 0, "row": 1}, "cells": ["2024-01-01 至 2024-12-31", "7.03%", "8.32%"]},
    }
    hdr = ["阶段", "份额净值增长率", "业绩比较基准收益率"]
    tables = {
        112: [{"matrix": [hdr, records["a-row"]["cells"]]}],
        113: [{"matrix": [hdr, records["b-row"]["cells"]]}],
    }

    batches = source_catalogue_batches({"section_markdown": markdown}, records, tables, max_chars=24000)

    assert len(batches) == 2
    assert any("A 类" in h for h in batches[0]["section_headings"])
    assert any("B 类" in h for h in batches[1]["section_headings"])
    assert batches[0]["rows"][0]["source_id"] == "a-row"
    assert batches[1]["rows"][0]["source_id"] == "b-row"




