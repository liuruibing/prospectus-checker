from app.comparison import _generic_compare_module, compare_declared_field, compare_documents, evaluate_declared_context
from app.domain import normalize_numeric
from app.rule_compiler import load_investment_rule_definitions

_, _, MODULE_RULES = load_investment_rule_definitions()
_ASSET_RULE = next(rule for rule in MODULE_RULES if rule["rule_id"] == "investment.asset_allocation")
_ASSET_RATIO_FIELD = next(field for field, label in _ASSET_RULE["fields"].items() if "比例" in label)


def module_result(result: dict, rule_id: str) -> dict:
    return next(module for module in result["modules"] if module["rule_id"] == rule_id)


def value(raw: str, unit: str = "元") -> dict:
    normalized = normalize_numeric(raw)
    return {
        "raw_text": raw,
        "normalized_value": normalized["value"],
        "value_kind": normalized["kind"],
        "unit": unit,
        "evidence": {"status": "LOCATED"},
    }


def test_declared_comparison_operations_are_shared_and_rule_data_driven():
    assert compare_declared_field(
        {"operation": "decimal"}, value("1,000.00"), value("1000"),
    ) == "MATCH"
    assert compare_declared_field(
        {"operation": "identifier"}, {"raw_text": "A-001"}, {"raw_text": "A001"},
    ) == "MATCH"
    assert compare_declared_field(
        {"operation": "identifier"}, {"raw_text": "基金代码：510300"}, {"raw_text": "基金主代码 510300"},
    ) == "MATCH"
    assert compare_declared_field(
        {"operation": "identifier"}, {"raw_text": "代码 510300 / 510500"}, {"raw_text": "510300"},
    ) == "UNRESOLVED"
    assert compare_declared_field(
        {"operation": "identifier"},
        {"raw_text": "基金代码：000001；交易代码：000001（前端）、000002（后端）；下属基金代码：000001"},
        {"raw_text": "基金主代码：000001；交易代码：000001（前端）、000002（后端）"},
        semantic_status="MATCH",
    ) == "MATCH"
    assert compare_declared_field(
        {"operation": "identifier"},
        {"raw_text": "基金代码：000001；交易代码：000002（后端）"},
        {"raw_text": "基金主代码：000001；交易代码：000003（后端）"},
        semantic_status="MATCH",
    ) == "UNRESOLVED"
    assert compare_declared_field(
        {"operation": "semantic"}, {"raw_text": "文本甲"}, {"raw_text": "文本乙"},
        semantic_status="MATCH",
    ) == "MATCH"
    assert compare_declared_field(
        {"operation": "semantic"}, {"raw_text": "文本甲"}, {"raw_text": "文本乙"},
    ) == "UNRESOLVED"


def document(*, period: str = "2025-12-31", disclosure: str = "2026-01-30", asset_rows=None, industry_rows=None, stock_rows=None) -> dict:
    modules = []
    for rule in MODULE_RULES:
        rows = []
        if rule["rule_id"] == "investment.asset_allocation":
            rows = asset_rows or []
        elif rule["rule_id"] == "investment.stock_holdings":
            rows = stock_rows or []
        elif rule["rule_id"] == "investment.industry_stock_portfolio":
            rows = industry_rows or []
        if rule["rule_id"] == "investment.stock_holdings":
            rows = []
            for original in stock_rows or []:
                row = {**original, "fields": dict(original.get("fields") or {})}
                if not row.get("security_code"):
                    row["security_code"] = row.get("stock_code")
                if not row.get("security_name"):
                    row["security_name"] = row.get("stock_name") or row.get("label")
                row["fields"].setdefault("security_name", value(str(row.get("security_name") or ""), ""))
                if "holding_quantity" not in row["fields"] and "quantity" in row["fields"]:
                    row["fields"]["holding_quantity"] = row["fields"]["quantity"]
                if "nav_ratio" not in row["fields"] and "ratio_of_net_assets" in row["fields"]:
                    row["fields"]["nav_ratio"] = row["fields"]["ratio_of_net_assets"]
                row.setdefault("investment_scope", "all")
                rows.append(row)
        elif rule["rule_id"] == "investment.industry_stock_portfolio":
            rows = []
            for original in industry_rows or []:
                row = {**original, "fields": dict(original.get("fields") or {})}
                if "nav_ratio" not in row["fields"] and "ratio_of_net_assets" in row["fields"]:
                    row["fields"]["nav_ratio"] = row["fields"]["ratio_of_net_assets"]
                rows.append(row)
        supplied = {
            "investment.asset_allocation": asset_rows,
            "investment.industry_stock_portfolio": industry_rows,
            "investment.stock_holdings": stock_rows,
        }.get(rule['rule_id'])
        modules.append({"rule_id": rule["rule_id"], "status": "EXTRACTED", "rows": rows,
                        "scope": {"investment_scope": "all", "disclosure_scope": "all",
                                  "fund_identity": "示例基金"},
                        "disclosures": [{"status": "NO_DATA", "period_end": period,
                                         "scope": {"market_scope": "all"}, "page": 1, "quote": "已核验的测试披露"}]
                        if supplied is None else []})
    return {
        "filename": "sample.pdf",
        "page_count": 10,
        "document_info": {
            "fund_name": "示例基金",
            "fund_code": "050001",
            "period_end": period,
            "disclosure_date": disclosure,
        },
        "modules": modules,
    }


def asset_row(amount: str = "4,722.00", ratio: str = "100.00") -> dict:
    return {
        "row_key": "equity_investment",
        "label": "权益投资",
        "fields": {
            "amount": value(amount),
            # Field roles are supplied by the active Markdown rule plan.
            _ASSET_RATIO_FIELD: value(ratio, "%"),
        },
    }


def test_numeric_formatting_differences_compare_equal():
    result = compare_documents(
        document(asset_rows=[asset_row("4,722.00", "100.0")]),
        document(asset_rows=[asset_row("4722", "100.00")]),
    )

    assert result["status"] == "MATCH"
    assert result["difference_count"] == 0
    module = module_result(result, "investment.asset_allocation")
    assert module["differences"] == []
    checks = {item["field_key"]: item for item in module["checks"]}
    assert set(checks) == {"amount", _ASSET_RATIO_FIELD}
    assert all(item["status"] == "MATCH" for item in checks.values())
    assert checks["amount"]["prospectus"]["raw_text"] == "4,722.00"
    assert checks["amount"]["periodic_report"]["raw_text"] == "4722"


def test_matching_fields_remain_visible_alongside_differences():
    result = compare_documents(
        document(asset_rows=[asset_row("4722", "100.0")]),
        document(asset_rows=[asset_row("4700", "100.00")]),
    )

    assert result["difference_count"] == 1
    module = module_result(result, "investment.asset_allocation")
    assert {item["field_key"]: item["status"] for item in module["checks"]} == {
        "amount": "MISMATCH",
        _ASSET_RATIO_FIELD: "MATCH",
    }
    assert [item["field_key"] for item in module["differences"]] == ["amount"]


def test_unresolved_extraction_is_not_reported_as_a_missing_module_difference():
    plan = {
        "rule_identity": "investment.synthetic",
        "display_title": "示例章节",
        "row_matching": {"target_population": "target_document", "reference_superset_allowed": True},
        "comparison": {},
    }
    result = _generic_compare_module(
        plan,
        {"modules": [{"rule_id": "investment.synthetic", "status": "UNRESOLVED_STRUCTURE", "rows": []}]},
        {"modules": [{"rule_id": "investment.synthetic", "status": "MISSING_MODULE", "rows": []}]},
        None,
    )
    assert result["status"] == "UNRESOLVED_STRUCTURE"
    assert result["differences"] == []


def test_verified_target_not_applicable_ignores_reference_only_module():
    plan = {
        "rule_identity": "investment.synthetic",
        "display_title": "示例章节",
        "row_matching": {"target_population": "target_document", "reference_superset_allowed": True},
        "comparison": {},
    }
    left = {"modules": [{
        "rule_id": "investment.synthetic", "status": "NOT_APPLICABLE", "rows": [],
        "applicability": {"status": "NOT_APPLICABLE", "evidence": {"page": 2, "quote": "该类投资不适用"}},
    }]}
    right = {"modules": [{
        "rule_id": "investment.synthetic", "status": "EXTRACTED", "rows": [{"label": "参考侧额外披露"}],
    }]}
    result = _generic_compare_module(plan, left, right, None)
    assert result["status"] == "NOT_APPLICABLE"
    assert result["differences"] == []


def test_target_not_located_without_verified_absence_remains_unresolved():
    plan = {
        "rule_identity": "investment.synthetic",
        "display_title": "示例章节",
        "row_matching": {"target_population": "target_document", "reference_superset_allowed": True},
        "comparison": {},
    }
    left = {"modules": [{"rule_id": "investment.synthetic", "status": "UNRESOLVED_STRUCTURE", "rows": []}]}
    right = {"modules": [{"rule_id": "investment.synthetic", "status": "EXTRACTED", "rows": []}]}
    result = _generic_compare_module(plan, left, right, None)
    assert result["status"] == "UNRESOLVED_STRUCTURE"
    assert result["differences"] == []

def _synthetic_rule_plan():
    return {
        "protocol_version": 2,
        "rule_identity": "synthetic_distribution_metric",
        "rule_scope": "investment",
        "display_title": "分红信息",
        "target_role": "prospectus",
        "reference_roles": ["periodic_report"],
        "search_intent": {
            "target_description": "核对基金分红信息",
            "preferred_sections": ["收益分配"],
            "include_continuations": True,
        },
        "row_matching": {
            "identity_description": "按基金和份额类别匹配",
            "identity_fields": ["instrument_id"],
            "scope_fields": ["share_class"],
            "hierarchy_fields": [],
            "fallback_identity_fields": [],
            "target_population": "target_document",
            "reference_superset_allowed": True,
            "require_complete_source_for_missing": True,
        },
        "comparison": {
            "identity_description": "比较目标文档列出的分红金额",
            "scope_conditions": ["基金身份一致"],
            "context_checks": [],
            "fields": [{"field": "distribution_amount", "label": "分红金额", "operation": "decimal", "required": True}],
        },
        "evidence_requirements": ["原文引用和定位"],
        "review_conditions": ["范围或证据不完整时待复核"],
    }


def test_new_rule_uses_same_generic_comparator_and_ignores_reference_extras():
    left, right = document(), document()
    target_row = {
        "instrument_id": "fund-x",
        "share_class": "A",
        "label": "A 类分红",
        "row_evidence": {"status": "LOCATED"},
        "fields": {"distribution_amount": value("0.25")},
    }
    reference_row = {
        **target_row,
        "fields": {"distribution_amount": value("0.2500")},
    }
    reference_extra = {
        "instrument_id": "fund-y",
        "share_class": "A",
        "label": "其他基金",
        "fields": {"distribution_amount": value("9.00")},
    }
    left["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED", "rows": [target_row], "scope": {}})
    right["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED", "rows": [reference_row, reference_extra], "scope": {"disclosure_scope": "all"}})

    result = compare_documents(left, right, {"synthetic_distribution_metric": _synthetic_rule_plan()})

    module = next(item for item in result["modules"] if item["rule_id"] == "synthetic_distribution_metric")
    assert module["status"] == "MATCH"
    assert module["differences"] == []


def test_rule_declared_row_name_equivalence_matches_different_local_keys():
    left, right = document(), document()
    left_row = {
        "row_key": "local-key-a", "label": "canonical label",
        "fields": {"distribution_amount": value("100")},
    }
    right_row = {
        "row_key": "local-key-b", "label": "explicit alternate label",
        "fields": {"distribution_amount": value("100.00")},
    }
    left["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                            "rows": [left_row], "scope": {"disclosure_scope": "all"}})
    right["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                             "rows": [right_row], "scope": {"disclosure_scope": "all"}})
    plan = _synthetic_rule_plan()
    plan["row_matching"]["identity_fields"] = ["row_key"]
    plan["row_matching"]["identity_equivalence_groups"] = [{
        "canonical_identity": "canonical label",
        "equivalent_labels": ["explicit alternate label"],
    }]

    result = compare_documents(left, right, {"synthetic_distribution_metric": plan})

    module = next(item for item in result["modules"] if item["rule_id"] == "synthetic_distribution_metric")
    assert module["status"] == "MATCH"
    assert module["differences"] == []


def test_rule_declared_row_name_equivalence_does_not_bridge_conflicting_scope():
    left, right = document(), document()
    left_row = {"row_key": "left", "label": "canonical label", "market_scope": "domestic",
                "fields": {"distribution_amount": value("100")}}
    right_row = {"row_key": "right", "label": "explicit alternate label", "market_scope": "overseas",
                 "fields": {"distribution_amount": value("100")}}
    left["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                            "rows": [left_row], "scope": {"disclosure_scope": "all"}})
    right["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                             "rows": [right_row], "scope": {"disclosure_scope": "all"}})
    plan = _synthetic_rule_plan()
    plan["row_matching"].update(identity_fields=["row_key"], scope_fields=["market_scope"])
    plan["row_matching"]["identity_equivalence_groups"] = [{
        "canonical_identity": "canonical label",
        "equivalent_labels": ["explicit alternate label"],
    }]

    result = compare_documents(left, right, {"synthetic_distribution_metric": plan})

    module = next(item for item in result["modules"] if item["rule_id"] == "synthetic_distribution_metric")
    assert module["status"] == "UNRESOLVED_STRUCTURE"


def test_generic_plan_detects_field_mismatch_without_chapter_specific_code():
    left, right = document(), document()
    left_row = {
        "instrument_id": "fund-x", "share_class": "A", "label": "A 类分红",
        "fields": {"distribution_amount": value("0.25")},
    }
    right_row = {
        **left_row, "fields": {"distribution_amount": value("0.30")},
    }
    left["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED", "rows": [left_row], "scope": {}})
    right["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED", "rows": [right_row], "scope": {"disclosure_scope": "all"}})

    result = compare_documents(left, right, {"synthetic_distribution_metric": _synthetic_rule_plan()})

    module = next(item for item in result["modules"] if item["rule_id"] == "synthetic_distribution_metric")
    assert module["status"] == "MISMATCH"
    assert module["differences"][0]["field_key"] == "distribution_amount"


def test_generic_context_checks_use_rule_declared_paths_without_business_field_aliases():
    left, right = document(), document()
    left["document_info"]["product_identity"] = "fund-x"
    right["document_info"]["product_identity"] = "fund-x"
    left_module = {"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED", "rows": [{
        "instrument_id": "fund-x", "label": "A 类分红",
        "fields": {"distribution_amount": value("0.25")},
    }], "scope": {"disclosure_scope": "all"}}
    right_module = {**left_module, "rows": [{**left_module["rows"][0], "fields": {
        "distribution_amount": value("0.25")}}]}
    left["modules"].append(left_module)
    right["modules"].append(right_module)
    plan = _synthetic_rule_plan()
    plan["comparison"]["context_checks"] = [{
        "label": "产品身份",
        "target_path": "document.document_info.product_identity",
        "reference_path": "module.scope.product_identity",
        "operation": "identifier",
        "required": True,
    }]
    right_module["scope"]["product_identity"] = "different-fund"

    result = compare_documents(left, right, {"synthetic_distribution_metric": plan})

    module = next(item for item in result["modules"] if item["rule_id"] == "synthetic_distribution_metric")
    assert module["status"] == "UNRESOLVED_STRUCTURE"
    assert "已停止逐行差异判定" in module["review_message"]
    assert module["differences"] == []


def test_context_checks_can_be_declared_for_a_specific_reference_role():
    plan = _synthetic_rule_plan()
    plan["reference_roles"] = ["periodic_report", "prospectus"]
    plan["comparison"]["context_checks_by_reference_role"] = {
        "prospectus": [{
            "label": "版本日期不晚于概要编制日",
            "target_path": "document.metadata.compiled_date",
            "reference_path": "document.metadata.filename_date_quote",
            "operation": "reference_before_or_equal",
            "required": True,
        }]
    }
    target = {"metadata": {"compiled_date": "2025-11-24"}}
    reference = {"metadata": {"filename_date_quote": "文件名日期前缀：2025-11-24"}}

    matched, assessments = evaluate_declared_context(
        plan, target, reference, reference_role="prospectus",
    )
    assert matched is True
    assert assessments == [{"label": "版本日期不晚于概要编制日", "status": "MATCH"}]

    later = {"metadata": {"filename_date_quote": "文件名日期前缀：2025-11-25"}}
    rejected, assessments = evaluate_declared_context(
        plan, target, later, reference_role="prospectus",
    )
    assert rejected is False
    assert assessments[0]["status"] == "UNRESOLVED"


def test_generic_period_context_mismatch_stops_row_difference_judgment():
    left, right = document(), document()
    left["document_info"]["period_end"] = "2025-06-30"
    right["document_info"]["period_end"] = "2025-12-31"
    left_row = {
        "instrument_id": "fund-x", "label": "持仓金额",
        "row_evidence": {"status": "LOCATED"},
        "fields": {"distribution_amount": value("100.00")},
    }
    right_row = {
        **left_row, "fields": {"distribution_amount": value("200.00")},
    }
    left["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                            "rows": [left_row], "scope": {"disclosure_scope": "all"}})
    right["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                             "rows": [right_row], "scope": {"disclosure_scope": "all"}})
    plan = _synthetic_rule_plan()
    plan["comparison"]["context_checks"] = [{
        "label": "报告期末",
        "target_path": "document.document_info.period_end",
        "reference_path": "document.document_info.period_end",
        "operation": "date",
        "required": True,
    }]

    result = compare_documents(left, right, {"synthetic_distribution_metric": plan})

    module = next(item for item in result["modules"] if item["rule_id"] == "synthetic_distribution_metric")
    assert module["status"] == "UNRESOLVED_STRUCTURE"
    assert module["differences"] == []
    assert result["warnings"] == []


def test_target_date_order_check_is_generic_and_fail_closed():
    plan = {"comparison": {"context_checks": [{
        "label": "目标日期不晚于参考日期",
        "target_path": "document.metadata.compiled_date",
        "reference_path": "document.metadata.sent_date",
        "operation": "before_or_equal",
        "required": True,
    }]}}
    target = {"metadata": {"compiled_date": "2026-01-20"}}
    reference = {"metadata": {"sent_date": "2026-01-21"}}

    assert evaluate_declared_context(plan, target, reference)[0] is True
    reference["metadata"]["sent_date"] = "2026-01-19"
    assert evaluate_declared_context(plan, target, reference)[0] is False
    reference["metadata"]["sent_date"] = None
    assert evaluate_declared_context(plan, target, reference)[0] is False


def test_reference_date_must_not_be_later_than_target_date():
    plan = {"comparison": {"context_checks": [{
        "label": "来源在目标时点已可用",
        "target_path": "document.metadata.compiled_date",
        "reference_path": "document.metadata.sent_date",
        "operation": "reference_before_or_equal",
        "required": True,
    }]}}
    target = {"metadata": {"compiled_date": "2026-01-26"}}
    reference = {"metadata": {"sent_date": "2026-01-21"}}

    assert evaluate_declared_context(plan, target, reference)[0] is True
    reference["metadata"]["sent_date"] = "2026-01-27"
    assert evaluate_declared_context(plan, target, reference)[0] is False


def test_comparison_uses_markdown_plan_date_order_instead_of_global_date_gate():
    left, right = document(), document()
    left["document_info"]["disclosure_date"] = "2026-01-26"
    right["document_info"]["disclosure_date"] = "2026-01-27"
    row = {"instrument_id": "fund-x", "label": "A 类分红",
           "fields": {"distribution_amount": value("0.25")}}
    for doc in (left, right):
        doc["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                               "rows": [row], "scope": {"disclosure_scope": "all"}})
    plan = _synthetic_rule_plan()
    plan["comparison"]["context_checks"] = [{
        "label": "参考披露时点",
        "target_path": "document.document_info.disclosure_date",
        "reference_path": "document.document_info.disclosure_date",
        "operation": "reference_before_or_equal",
        "required": True,
    }]

    result = compare_documents(left, right, {"synthetic_distribution_metric": plan})

    module = result["modules"][0]
    assert module["status"] == "UNRESOLVED_STRUCTURE"
    assert module["differences"] == []
    assert result["status"] == "UNRESOLVED"


def test_generic_context_check_supports_normalized_exact_equality():
    left, right = document(), document()
    for doc in (left, right):
        doc["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED", "rows": [{
            "instrument_id": "fund-x", "label": "A 类分红",
            "fields": {"distribution_amount": value("0.25")},
        }], "scope": {"product_identity": "Fund X"}})
    plan = _synthetic_rule_plan()
    plan["comparison"]["context_checks"] = [{
        "label": "产品身份",
        "target_path": "module.scope.product_identity",
        "reference_path": "module.scope.product_identity",
        "operation": "equals",
        "required": True,
    }]

    result = compare_documents(left, right, {"synthetic_distribution_metric": plan})

    module = next(item for item in result["modules"] if item["rule_id"] == "synthetic_distribution_metric")
    assert module["status"] == "MATCH"


def test_generic_identity_group_allows_a_missing_identifier_when_another_matches():
    left, right = document(), document()
    left["document_info"]["fund_code"] = None
    right["document_info"]["fund_code"] = "050001"
    row = {"instrument_id": "fund-x", "label": "A 类分红",
           "fields": {"distribution_amount": value("0.25")}}
    left["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                            "rows": [row], "scope": {"disclosure_scope": "all"}})
    right["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                             "rows": [row.copy()], "scope": {"disclosure_scope": "all"}})
    plan = _synthetic_rule_plan()
    plan["comparison"]["context_check_groups"] = [{
        "label": "基金身份",
        "mode": "all_available_match",
        "minimum_matches": 1,
        "checks": [
            {"label": "基金名称", "target_path": "document.document_info.fund_name",
             "reference_path": "document.document_info.fund_name", "operation": "text"},
            {"label": "基金代码", "target_path": "document.document_info.fund_code",
             "reference_path": "document.document_info.fund_code", "operation": "identifier"},
        ],
    }]

    result = compare_documents(left, right, {"synthetic_distribution_metric": plan})

    module = next(item for item in result["modules"] if item["rule_id"] == "synthetic_distribution_metric")
    assert module["status"] == "MATCH"


def test_generic_identity_group_blocks_conflicting_available_identifiers():
    left, right = document(), document()
    left["document_info"]["fund_code"] = None
    right["document_info"]["fund_code"] = None
    left["document_info"]["alternate_code"] = "050001"
    right["document_info"]["alternate_code"] = "050002"
    row = {"instrument_id": "fund-x", "label": "A 类分红",
           "fields": {"distribution_amount": value("0.25")}}
    left["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                            "rows": [row], "scope": {"disclosure_scope": "all"}})
    right["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                             "rows": [row.copy()], "scope": {"disclosure_scope": "all"}})
    plan = _synthetic_rule_plan()
    plan["comparison"]["context_check_groups"] = [{
        "label": "基金身份", "mode": "all_available_match", "minimum_matches": 1,
        "checks": [
            {"label": "基金名称", "target_path": "document.document_info.fund_name",
             "reference_path": "document.document_info.fund_name", "operation": "text"},
            {"label": "补充身份代码", "target_path": "document.document_info.alternate_code",
             "reference_path": "document.document_info.alternate_code", "operation": "identifier"},
        ],
    }]

    result = compare_documents(left, right, {"synthetic_distribution_metric": plan})

    module = next(item for item in result["modules"] if item["rule_id"] == "synthetic_distribution_metric")
    assert module["status"] == "UNRESOLVED_STRUCTURE"
    assert module["differences"] == []


def test_generic_required_scope_field_stays_unresolved_when_both_sides_are_unknown():
    left, right = document(), document()
    row = {"industry_code": "B", "label": "采矿业", "market_scope": "unknown",
           "fields": {"distribution_amount": value("10")}}
    left["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                            "rows": [row], "scope": {"disclosure_scope": "all"}})
    right["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                             "rows": [row.copy()], "scope": {"disclosure_scope": "all"}})
    plan = _synthetic_rule_plan()
    plan["row_matching"].update(identity_fields=["industry_code"], scope_fields=["market_scope"],
                                required_scope_fields=["market_scope"])

    result = compare_documents(left, right, {"synthetic_distribution_metric": plan})

    module = next(item for item in result["modules"] if item["rule_id"] == "synthetic_distribution_metric")
    assert module["status"] == "UNRESOLVED_STRUCTURE"
    assert module["differences"] == []


def test_rule_declared_identity_prefix_normalization_preserves_hierarchy_and_original_labels():
    left, right = document(), document()
    parent_left = {"row_key": "target_parent", "label": "权益投资",
                   "fields": {"distribution_amount": value("200")}}
    parent_right = {"row_key": "reference_parent", "label": "权益投资",
                    "fields": {"distribution_amount": value("200.00")}}
    child_left = {"row_key": "target_child", "label": "其中：股票", "parent_key": "target_parent",
                  "fields": {"distribution_amount": value("100")}}
    child_right = {"row_key": "reference_child", "label": "股票", "parent_key": "reference_parent",
                   "fields": {"distribution_amount": value("100.00")}}
    left["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                            "rows": [parent_left, child_left], "scope": {"disclosure_scope": "all"}})
    right["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                             "rows": [parent_right, child_right], "scope": {"disclosure_scope": "all"}})
    plan = _synthetic_rule_plan()
    plan["row_matching"].update(
        identity_fields=["row_key"], fallback_identity_fields=["label"], hierarchy_fields=["parent_key"],
        identity_prefixes_to_ignore=["其中"],
    )

    result = compare_documents(left, right, {"synthetic_distribution_metric": plan})

    module = next(item for item in result["modules"] if item["rule_id"] == "synthetic_distribution_metric")
    assert module["status"] == "MATCH"
    assert module["prospectus_rows"][1]["label"] == "其中：股票"
    assert module["periodic_rows"][1]["label"] == "股票"


def test_rule_without_execution_plan_fails_closed_instead_of_using_other_rule_semantics():
    left, right = document(), document()
    custom_module = {"rule_id": "synthetic_new_chapter", "title": "新章节", "status": "EXTRACTED", "rows": []}
    left["modules"].append(custom_module)
    right["modules"].append(custom_module.copy())

    result = compare_documents(left, right)

    module = next(item for item in result["modules"] if item["rule_id"] == "synthetic_new_chapter")
    assert module["status"] == "UNRESOLVED_STRUCTURE"
    assert "未套用其他规则" in module["review_message"]


def test_split_decimal_digits_are_normalized_as_the_same_number():
    assert normalize_numeric("6,316,294,115.6\n0") == normalize_numeric("6,316,294,115.60")


def test_rmb_yuan_unit_aliases_compare_equal_but_different_scales_do_not():
    left_row = asset_row("4,722.00", "100.00")
    right_row = asset_row("4722", "100.00")
    right_row["fields"]["amount"]["unit"] = "人民币元"
    result = compare_documents(document(asset_rows=[left_row]), document(asset_rows=[right_row]))
    assert result["status"] == "MATCH"
    assert result["difference_count"] == 0

    right_row["fields"]["amount"]["unit"] = "万元"
    result = compare_documents(document(asset_rows=[left_row]), document(asset_rows=[right_row]))
    assert result["status"] == "UNRESOLVED"
    assert result["modules"][0]["differences"][0]["status"] == "UNRESOLVED"


def test_unique_source_backed_unmapped_asset_rows_match_by_label():
    def unmapped_asset_row(amount: str):
        row = asset_row(amount, "-")
        row.update(row_key="", parent_key=None, label="基金投资")
        return row

    result = compare_documents(
        document(asset_rows=[unmapped_asset_row("-")]),
        document(asset_rows=[unmapped_asset_row("-")]),
    )

    assert result["status"] == "MATCH"
    assert result["difference_count"] == 0
    assert result["modules"][0]["status"] == "MATCH"


def test_model_semantic_asset_key_aligns_equivalent_source_labels():
    left_row = asset_row("405,540,438.99", "0.11")
    left_row.update(row_key="other_assets", label="其他资产")
    right_row = asset_row("405,540,438.99", "0.11")
    right_row.update(row_key="other_assets", label="其他各项资产")

    result = compare_documents(
        document(asset_rows=[left_row]),
        document(asset_rows=[right_row]),
    )

    assert result["status"] == "MATCH"
    assert result["difference_count"] == 0


def test_asset_rows_with_different_model_keys_align_by_unique_source_label_and_parent():
    parent_left = asset_row("100", "100")
    parent_left.update(row_key="top_level_left", parent_key=None, label="权益投资")
    child_left = asset_row("100", "100")
    child_left.update(row_key="equity_detail_left", parent_key="top_level_left", label="其中：股票")
    parent_right = asset_row("100", "100")
    parent_right.update(row_key="top_level_right", parent_key=None, label="权益投资")
    child_right = asset_row("100", "100")
    child_right.update(row_key="equity_detail_right", parent_key="top_level_right", label="其中：股票")

    result = compare_documents(
        document(asset_rows=[parent_left, child_left]),
        document(asset_rows=[parent_right, child_right]),
    )

    assert result["status"] == "MATCH"
    assert result["difference_count"] == 0


def test_asset_child_parent_label_aligns_when_reference_parent_key_is_missing():
    parent_left = asset_row("100", "100")
    parent_left.update(row_key="equity_investments", parent_key=None, label="权益投资")
    child_left = asset_row("100", "100")
    child_left.update(row_key="equity_investments_stocks", parent_key="equity_investments", label="其中：股票")
    parent_right = asset_row("100", "100")
    parent_right.update(row_key="", parent_key=None, label="权益投资")
    child_right = asset_row("100", "100")
    child_right.update(row_key="", parent_key="权益投资", label="其中：股票")

    result = compare_documents(
        document(asset_rows=[parent_left, child_left]),
        document(asset_rows=[parent_right, child_right]),
    )

    assert result["status"] == "MATCH"
    assert result["difference_count"] == 0


def test_declared_fallback_identity_aligns_document_local_keys_and_partial_parent_refs():
    parent_left = asset_row("100", "100")
    parent_left.update(row_key="equity_investment", parent_key=None, label="权益投资")
    child_left = asset_row("100", "100")
    child_left.update(row_key="stock", parent_key="equity_investment", label="其中：股票")

    parent_right = asset_row("100", "100")
    parent_right.update(row_key="权益投资", parent_key=None, label="权益投资")
    child_right = asset_row("100", "100")
    # The right extractor retained a parent pointer from another identity
    # namespace. Its unique source label is still a valid declared fallback.
    child_right.update(row_key="其中：股票", parent_key="equity_investment", label="其中：股票")

    result = compare_documents(
        document(asset_rows=[parent_left, child_left]),
        document(asset_rows=[parent_right, child_right]),
    )

    assert result["status"] == "MATCH"
    assert result["difference_count"] == 0

    child_right["fields"]["amount"] = value("99")
    mismatch = compare_documents(
        document(asset_rows=[parent_left, child_left]),
        document(asset_rows=[parent_right, child_right]),
    )
    assert mismatch["status"] == "MISMATCH"
    assert any(
        difference.get("row_label") == "其中：股票"
        and difference.get("field_key") == "amount"
        and difference.get("status") == "MISMATCH"
        for module in mismatch["modules"]
        for difference in module.get("differences", [])
    )


def test_unresolved_document_local_parent_references_do_not_block_unique_row_identity():
    left_row = asset_row("250.00", "1.00")
    left_row.update(row_key="same_subrow", parent_key="resale_financial_assets", label="子项目")
    right_row = asset_row("250.00", "1.00")
    right_row.update(row_key="same_subrow", parent_key="resale_agreements", label="子项目")

    result = compare_documents(
        document(asset_rows=[left_row]),
        document(asset_rows=[right_row]),
    )

    assert result["status"] == "MATCH"
    assert result["difference_count"] == 0


def test_ambiguous_asset_source_labels_do_not_get_fallback_matched():
    def duplicate(key: str):
        row = asset_row("10", "1")
        row.update(row_key=key, parent_key=None, label="补充项目")
        return row

    result = compare_documents(
        document(asset_rows=[duplicate("left_a"), duplicate("left_b")]),
        document(asset_rows=[duplicate("right_a"), duplicate("right_b")]),
    )

    assert result["status"] == "UNRESOLVED"
    assert result["modules"][0]["status"] == "UNRESOLVED_STRUCTURE"


def test_unique_declared_fallback_identity_can_disambiguate_repeated_primary_key():
    def duplicate(label: str):
        row = asset_row("10", "1")
        row.update(row_key="other_assets", label=label)
        return row

    result = compare_documents(
        document(asset_rows=[duplicate("其他资产"), duplicate("其他项目")]),
        document(asset_rows=[duplicate("其他资产"), duplicate("其他项目")]),
    )

    assert result["status"] == "MATCH"
    assert result["modules"][0]["status"] == "MATCH"


def test_duplicate_unmapped_asset_labels_remain_unresolved():
    def unmapped_asset_row():
        row = asset_row("10", "1")
        row.update(row_key="", parent_key=None, label="补充项目")
        return row

    result = compare_documents(
        document(asset_rows=[unmapped_asset_row(), unmapped_asset_row()]),
        document(asset_rows=[unmapped_asset_row(), unmapped_asset_row()]),
    )

    assert result["status"] == "UNRESOLVED"
    assert result["modules"][0]["status"] == "UNRESOLVED_STRUCTURE"


def test_matching_verified_empty_disclosures_compare_as_match():
    left, right = document(), document()
    disclosure = {
        "status": "NO_DATA", "period_end": "2025年12月31日",
        "scope": {"market": "domestic", "investment": "equity"},
        "page": 48, "quote": "本基金本报告期末未持有股票。",
    }
    for item in (left, right):
        module = next(m for m in item["modules"] if m["rule_id"] == "investment.stock_holdings")
        module["disclosures"] = [disclosure]
    result = compare_documents(left, right)
    module = next(m for m in result["modules"] if m["rule_id"] == "investment.stock_holdings")
    assert module["status"] == "MATCH"


def test_empty_disclosure_checks_pair_matching_scopes_and_keep_both_evidences():
    rule_id = "investment.industry_stock_portfolio"
    left, right = document(), document()

    def disclosure(scope: str, quote: str, page: int) -> dict:
        return {
            "status": "NO_DATA", "scope": {"market_scope": scope},
            "quote": quote, "evidence": {"page": page, "status": "LOCATED"},
        }

    module_result(left, rule_id)["disclosures"] = [
        disclosure("domestic", "招募书境内披露", 48), disclosure("hk_connect", "招募书港股通披露", 49),
    ]
    module_result(right, rule_id)["disclosures"] = [
        disclosure("hk_connect", "季报港股通披露", 9), disclosure("domestic", "季报境内披露", 8),
    ]
    module = module_result(compare_documents(left, right), rule_id)
    assert module["status"] == "MATCH"
    assert module["differences"] == []
    assert [
        (check["prospectus"]["raw_text"], check["periodic_report"]["raw_text"],
         check["prospectus"]["evidence"]["page"], check["periodic_report"]["evidence"]["page"])
        for check in module["checks"]
    ] == [
        ("招募书境内披露", "季报境内披露", 48, 8),
        ("招募书港股通披露", "季报港股通披露", 49, 9),
    ]


def test_empty_disclosures_with_different_scopes_do_not_match():
    left, right = document(), document()
    for item, market in ((left, "domestic"), (right, "hk_connect")):
        module = next(m for m in item["modules"] if m["rule_id"] == "investment.stock_holdings")
        module["disclosures"] = [{
            "status": "NO_DATA", "period_end": "2025-12-31",
            "scope": {"market": market}, "page": 1, "quote": "原文依据",
        }]
    result = compare_documents(left, right)
    module = next(m for m in result["modules"] if m["rule_id"] == "investment.stock_holdings")
    assert module["status"] == "UNRESOLVED_STRUCTURE"


def test_empty_disclosures_missing_period_or_scope_never_fall_through_to_match():
    for claim in ({'status': 'NO_DATA', 'scope': {'market': 'unknown'}},
                  {'status': 'NO_DATA', 'period_end': '2025-12-31', 'scope': {}}, {}):
        left, right = document(), document()
        for doc in (left, right):
            doc['document_info']['period_end'] = None
            m = next(m for m in doc['modules'] if m['rule_id'] == 'investment.stock_holdings')
            m['disclosures'] = [claim] if claim else []
        m = module_result(compare_documents(left, right), 'investment.stock_holdings')
        assert m['status'] == 'UNRESOLVED_STRUCTURE'
        assert m['review_message']


def test_explicit_no_data_disclosure_conflicts_with_rows_on_other_side():
    left, right = document(), document(stock_rows=[{
        "stock_code": "600519", "stock_name": "贵州茅台", "rank": 1,
        "market_scope": "domestic", "investment_scope": "active", "label": "贵州茅台",
        "fields": {"quantity": value("100", "股"), "fair_value": value("10000"),
                   "ratio_of_net_assets": value("1", "%")},
    }])
    module = next(m for m in left["modules"] if m["rule_id"] == "investment.stock_holdings")
    module["disclosures"] = [{"status": "NO_DATA", "period_end": "2025-12-31",
                              "scope": {"market_scope": "domestic", "investment_scope": "active"},
                              "page": 1, "quote": "无持仓"}]
    result = compare_documents(left, right)
    module = next(m for m in result["modules"] if m["rule_id"] == "investment.stock_holdings")
    assert module["status"] == "MISMATCH"


def test_dash_and_zero_are_not_treated_as_equal():
    result = compare_documents(
        document(asset_rows=[asset_row("-", "100.00")]),
        document(asset_rows=[asset_row("0", "100.00")]),
    )

    assert result["status"] == "MISMATCH"
    difference = result["modules"][0]["differences"][0]
    assert difference["field_key"] == "amount"
    assert difference["status"] == "MISMATCH"


def test_rule_required_period_mismatch_does_not_become_field_difference():
    result = compare_documents(
        document(period="2025-12-31", asset_rows=[asset_row("1")]),
        document(period="2026-09-30", asset_rows=[asset_row("2")]),
    )

    assert result["status"] == "UNRESOLVED"
    assert result["difference_count"] == 0
    assert result["modules"][0]["status"] == "UNRESOLVED_STRUCTURE"
    assert result["modules"][0]["differences"] == []
    assert result["warnings"] == []


def test_same_period_report_is_compared_when_sent_after_prospectus():
    result = compare_documents(
        document(disclosure="2026-01-30", asset_rows=[asset_row("1")]),
        document(disclosure="2026-02-01", asset_rows=[asset_row("2")]),
    )

    assert result["status"] == "MISMATCH"
    assert result["difference_count"] == 1
    module = module_result(result, "investment.asset_allocation")
    assert module["differences"][0]["field_key"] == "amount"

def test_missing_row_shows_the_side_where_it_was_found():
    common = {**asset_row(), "row_key": "cash", "label": "现金"}
    result = compare_documents(
        document(asset_rows=[asset_row(), common]),
        document(asset_rows=[common]),
    )

    difference = result["modules"][0]["differences"][0]
    assert difference["status"] == "MISSING_ROW"
    assert difference["prospectus"]["raw_text"] == "权益投资"
    assert difference["periodic_report"] is None


def test_prospectus_top_n_is_compared_against_superset_report_without_report_only_rows():
    row = {'label': '样本', 'stock_name': '样本', 'stock_code': '600001',
           'market_scope': 'domestic', 'investment_scope': 'all',
           'fields': {'fair_value': value('10'), 'quantity': value('2', '股'), 'ratio_of_net_assets': value('1', '%')}}
    left, right = document(stock_rows=[row]), document(stock_rows=[row, {**row, 'stock_code': '600002'}])
    module_result(left, 'investment.stock_holdings')['scope'].update(disclosure_scope='top_n', limit=5)
    compared = module_result(compare_documents(left, right), 'investment.stock_holdings')
    assert compared['status'] == 'MATCH'
    assert compared['differences'] == []
    assert compared['disclosure_ranges'] == {
        'prospectus': ('top_n', 5), 'periodic_report': ('all', None),
    }


def test_unknown_aggregate_scope_still_compares_target_rows_and_ignores_report_extras():
    def stock(code: str, *, investment_scope: str, amount: str = '10'):
        return {
            'label': f'证券{code}', 'stock_name': f'证券{code}', 'stock_code': code,
            'market_scope': 'domestic', 'investment_scope': investment_scope,
            'fields': {
                'fair_value': value(amount), 'quantity': value('2', '股'),
                'ratio_of_net_assets': value('1', '%'),
            },
        }

    target_rows = [stock('600001', investment_scope='index'), stock('600002', investment_scope='active')]
    left, right = document(stock_rows=target_rows), document(stock_rows=[
        *target_rows, stock('600003', investment_scope='index'),
    ])
    module_result(left, 'investment.stock_holdings')['scope'].update(disclosure_scope='unknown', limit=None)
    module_result(right, 'investment.stock_holdings')['scope'].update(disclosure_scope='all', limit=None)

    compared = module_result(compare_documents(left, right), 'investment.stock_holdings')

    assert compared['status'] == 'MATCH'
    assert compared['differences'] == []
    assert {row['stock_code'] for row in compared['periodic_rows']} == {'600001', '600002'}


def test_complete_reference_can_confirm_a_target_row_missing_even_when_target_scope_is_unknown():
    target = {
        'label': '目标证券', 'stock_name': '目标证券', 'stock_code': '600001',
        'market_scope': 'domestic', 'investment_scope': 'index',
        'fields': {
            'fair_value': value('10'), 'quantity': value('2', '股'),
            'ratio_of_net_assets': value('1', '%'),
        },
    }
    left, right = document(stock_rows=[target]), document(stock_rows=[])
    module_result(left, 'investment.stock_holdings')['scope'].update(disclosure_scope='unknown', limit=None)
    module_result(right, 'investment.stock_holdings')['scope'].update(disclosure_scope='all', limit=None)

    compared = module_result(compare_documents(left, right), 'investment.stock_holdings')

    assert compared['status'] == 'MISMATCH'
    assert compared['differences'][0]['status'] == 'MISSING_ROW'


def test_prospectus_target_rows_are_compared_even_when_a_report_has_extra_rows():
    target = {'label': '目标证券', 'stock_name': '目标证券', 'stock_code': '600001',
              'market_scope': 'domestic', 'investment_scope': 'all',
              'fields': {'fair_value': value('10'), 'quantity': value('2', '股'), 'ratio_of_net_assets': value('1', '%')}}
    extra = {'label': '报告额外证券', 'stock_name': '报告额外证券', 'stock_code': '600002',
             'market_scope': 'domestic', 'investment_scope': 'all',
             'fields': {'fair_value': value('20'), 'quantity': value('3', '股'), 'ratio_of_net_assets': value('2', '%')}}
    left, right = document(stock_rows=[target]), document(stock_rows=[{**target, 'fields': {
        'fair_value': value('11'), 'quantity': value('2', '股'), 'ratio_of_net_assets': value('1', '%')}} , extra])
    module_result(left, 'investment.stock_holdings')['scope'].update(disclosure_scope='top_n', limit=1)
    compared = module_result(compare_documents(left, right), 'investment.stock_holdings')
    assert compared['status'] == 'MISMATCH'
    assert {item['field_key'] for item in compared['differences']} == {'fair_value'}
    assert all(item['row_label'] != '报告额外证券' for item in compared['differences'])


def test_report_top_n_smaller_than_prospectus_target_remains_unresolved():
    rows = [
        {'label': f'证券{i}', 'stock_name': f'证券{i}', 'stock_code': f'60000{i}',
         'market_scope': 'domestic', 'investment_scope': 'all',
         'fields': {'fair_value': value('10'), 'quantity': value('2', '股'), 'ratio_of_net_assets': value('1', '%')}}
        for i in range(1, 6)
    ]
    left, right = document(stock_rows=rows), document(stock_rows=rows[:3])
    module_result(left, 'investment.stock_holdings')['scope'].update(disclosure_scope='top_n', limit=5)
    module_result(right, 'investment.stock_holdings')['scope'].update(disclosure_scope='top_n', limit=3)
    compared = module_result(compare_documents(left, right), 'investment.stock_holdings')
    assert compared['status'] == 'UNRESOLVED_STRUCTURE'
    assert compared['differences'] == []
    assert '来源范围' in compared['review_message']


def test_unique_stock_with_unknown_market_matches_by_unique_code_without_conflict():
    row = {"label": "示例股票", "stock_code": "600001", "stock_name": "示例股票", "market_scope": "domestic",
           "fields": {"fair_value": value("10"), "quantity": value("2", "股"), "ratio_of_net_assets": value("1", "%")}}
    result = compare_documents(document(stock_rows=[row]), document(stock_rows=[{**row, "market_scope": "unknown"}]))
    assert result["status"] == "MATCH"
    assert result["difference_count"] == 0
    conflict = compare_documents(document(stock_rows=[row]), document(stock_rows=[{**row, "market_scope": "hk_connect"}]))
    assert conflict["status"] == "UNRESOLVED"
    assert conflict["difference_count"] == 0


def test_unidentified_industry_rows_cannot_silently_pass_or_become_single_sided():
    row = {"label": "采矿业", "industry_code": "B", "market_scope": "unknown",
           "fields": {"fair_value": value("10"), "ratio_of_net_assets": value("1", "%")}}
    result = compare_documents(document(industry_rows=[row]), document(industry_rows=[row]))
    assert result["status"] == "UNRESOLVED"
    assert result["difference_count"] == 0
    complete = document(asset_rows=[asset_row()])
    incomplete = document()
    incomplete["modules"][0]["status"] = "UNRESOLVED_STRUCTURE"
    result = compare_documents(complete, incomplete)
    assert result["status"] == "UNRESOLVED"
    assert not result["modules"][0]["differences"]


def test_changed_rank_is_not_compared_when_the_plan_does_not_declare_it_a_fact():
    prospectus_stock = {
        "stock_code": "600519",
        "stock_name": "贵州茅台",
        "market_scope": "domestic",
        "rank": 1,
        "rank_evidence": {"status": "LOCATED"},
        "fields": {"fair_value": value("10"), "ratio_of_net_assets": value("1", "%"), "quantity": value("2", "股")},
    }
    report_stock = {**prospectus_stock, "rank": 2}
    result = compare_documents(
        document(stock_rows=[prospectus_stock]),
        document(stock_rows=[report_stock]),
    )

    stock_module = module_result(result, "investment.stock_holdings")
    assert result["status"] == "MATCH"
    assert stock_module["status"] == "MATCH"
    assert stock_module["differences"] == []



def test_ordinal_fields_not_in_metric_rules_are_not_compared():
    prospectus_row = asset_row()
    prospectus_row["fields"]["display_order"] = value("1", "序号")
    result = compare_documents(
        document(asset_rows=[prospectus_row]),
        document(asset_rows=[asset_row()]),
    )

    assert result["status"] == "MATCH"
    assert result["difference_count"] == 0



def test_optional_stock_rank_field_is_not_required_metric_data():
    stock = {
        "stock_code": "600519",
        "stock_name": "贵州茅台",
        "market_scope": "domestic",
        "fields": {
            "quantity": value("2", "股"),
            "fair_value": value("10"),
            "ratio_of_net_assets": value("1", "%"),
        },
    }
    prospectus_stock = {**stock, "fields": {**stock["fields"], "rank": value("1", "序号")}}
    result = compare_documents(
        document(stock_rows=[prospectus_stock]),
        document(stock_rows=[stock]),
    )

    assert result["status"] == "MATCH"
    assert result["difference_count"] == 0

def test_industry_total_rows_without_code_are_matched_as_summary_rows():
    total_row = {
        "label": "合计",
        "industry_name": "合计",
        "market_scope": "domestic",
        "investment_scope": "index",
        "fields": {
            "fair_value": value("4,722,395,708.64"),
            "ratio_of_net_assets": value("99.21", "%"),
                "nav_ratio": value("99.21", "%"),
                "nav_percentage": value("99.21", "%"),
                "total_fair_value": value("4,722,395,708.64"),
                "total_nav_ratio": value("99.21", "%"),
                "total_nav_percentage": value("99.21", "%"),
        },
    }
    result = compare_documents(
        document(industry_rows=[total_row]),
        document(industry_rows=[total_row]),
    )

    industry_module = module_result(result, "investment.industry_stock_portfolio")
    assert result["status"] == "MATCH"
    assert industry_module["status"] == "MATCH"
    assert industry_module["differences"] == []


def test_industry_identity_keeps_investment_scope_separate():
    def industry(scope, amount):
        return {
            "label": "制造业", "industry_code": "C", "industry_name": "制造业",
            "market_scope": "domestic", "investment_scope": scope,
            "fields": {"fair_value": value(amount), "ratio_of_net_assets": value("1", "%")},
        }

    left, right = document(), document()
    rows = [industry("index", "100"), industry("active", "20")]
    left["modules"].append({"rule_id": "synthetic_scoped_rows", "status": "EXTRACTED", "rows": rows, "scope": {}})
    right["modules"].append({"rule_id": "synthetic_scoped_rows", "status": "EXTRACTED", "rows": rows, "scope": {}})
    plan = _synthetic_rule_plan()
    plan["rule_identity"] = "synthetic_scoped_rows"
    plan["row_matching"].update(identity_fields=["industry_code"], scope_fields=["market_scope", "investment_scope"],
                                 fallback_identity_fields=["industry_name"])
    plan["comparison"]["fields"] = [
        {"field": "fair_value", "label": "公允价值", "operation": "decimal", "required": True},
        {"field": "nav_ratio", "label": "占净值比例", "operation": "decimal", "required": True},
    ]
    for row in rows:
        row["industry_code"] = "C"
        row["fields"]["nav_ratio"] = value("1", "%")
    result = compare_documents(left, right, {"synthetic_scoped_rows": plan})
    module = next(item for item in result["modules"] if item["rule_id"] == "synthetic_scoped_rows")
    assert module["status"] == "MATCH"
    assert module["differences"] == []


def test_stock_identity_keeps_index_and_active_scope_separate():
    def stock(scope, amount):
        return {
            "label": "样例公司", "stock_code": "600001", "stock_name": "样例公司",
            "market_scope": "domestic", "investment_scope": scope, "investment_subtable": scope,
            "fields": {"quantity": value("10", "股"), "fair_value": value(amount),
                       "ratio_of_net_assets": value("1", "%")},
        }

    result = compare_documents(
        document(stock_rows=[stock("index", "100"), stock("active", "20")]),
        document(stock_rows=[stock("index", "100"), stock("active", "20")]),
    )
    assert result["status"] == "MATCH"
    assert result["difference_count"] == 0


def test_generic_row_alignment_can_pair_an_unspecified_scope_by_unique_identity():
    left, right = document(), document()
    target_row = {
        "instrument_id": "600001", "label": "样例公司",
        "fields": {"distribution_amount": value("100")},
    }
    reference_row = {
        **target_row, "market_scope": "domestic",
        "fields": {"distribution_amount": value("100.00")},
    }
    left["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                            "rows": [target_row], "scope": {"disclosure_scope": "all"}})
    right["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                             "rows": [reference_row], "scope": {"disclosure_scope": "all"}})
    plan = _synthetic_rule_plan()
    plan["row_matching"].update(identity_fields=["instrument_id"], scope_fields=["market_scope"],
                                target_population="both_documents", reference_superset_allowed=False)

    result = compare_documents(left, right, {"synthetic_distribution_metric": plan})

    module = next(item for item in result["modules"] if item["rule_id"] == "synthetic_distribution_metric")
    assert module["status"] == "MATCH"
    assert module["differences"] == []


def test_generic_row_alignment_does_not_bridge_conflicting_or_ambiguous_scopes():
    left, right = document(), document()
    target_row = {
        "instrument_id": "600001", "market_scope": "domestic", "label": "样例公司",
        "fields": {"distribution_amount": value("100")},
    }
    target_unspecified = {**target_row, "market_scope": None}
    other_scopes = [
        (target_row, [{**target_row, "market_scope": "overseas"}]),
        (target_unspecified, [{**target_row, "market_scope": "domestic"},
                              {**target_row, "market_scope": "overseas"}]),
    ]
    plan = _synthetic_rule_plan()
    plan["row_matching"].update(identity_fields=["instrument_id"], scope_fields=["market_scope"],
                                target_population="both_documents", reference_superset_allowed=False)
    expected_statuses = ["UNRESOLVED_STRUCTURE", "UNRESOLVED_STRUCTURE"]
    for (target, reference_rows), expected_status in zip(other_scopes, expected_statuses):
        left_copy, right_copy = document(), document()
        left_copy["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                                     "rows": [target],
                                     "scope": {"disclosure_scope": "all"}})
        right_copy["modules"].append({"rule_id": "synthetic_distribution_metric", "status": "EXTRACTED",
                                      "rows": reference_rows,
                                      "scope": {"disclosure_scope": "all"}})

        result = compare_documents(left_copy, right_copy, {"synthetic_distribution_metric": plan})

        module = next(item for item in result["modules"] if item["rule_id"] == "synthetic_distribution_metric")
        assert module["status"] == expected_status


def test_declared_scope_aliases_preserve_meaning_and_parent_hierarchy():
    plan = _synthetic_rule_plan()
    plan["row_matching"].update(
        identity_fields=["label"],
        hierarchy_fields=["parent_key"],
        scope_fields=["market_scope"],
        required_scope_fields=["market_scope"],
        scope_equivalence_groups={"market_scope": [
            {"canonical_identity": "境内", "equivalent_labels": ["domestic"]},
        ]},
    )

    def scoped_document(scope, parent_label, prefix):
        rows = [
            {"label": parent_label, "row_key": prefix + "-parent", "parent_key": None},
            {"label": "子项目", "row_key": prefix + "-child", "parent_key": prefix + "-parent"},
        ]
        for row in rows:
            row.update(market_scope=scope, fields={"distribution_amount": value("100")})
        return {"modules": [{"rule_id": plan["rule_identity"], "status": "EXTRACTED", "rows": rows}]}

    left = scoped_document("境内", "上级甲", "left")
    result = _generic_compare_module(plan, left, scoped_document("domestic", "上级甲", "right"), None)
    assert result["status"] == "MATCH"
    assert len(result["checks"]) == 2
    assert result["periodic_rows"][0]["market_scope"] == "domestic"
    for scope, label in [("境外", "上级甲"), (None, "上级甲"), ("domestic", "上级乙")]:
        result = _generic_compare_module(plan, left, scoped_document(scope, label, "right"), None)
        assert result["status"] == "UNRESOLVED_STRUCTURE"
        assert not any(check["row_label"] == "子项目" for check in result["checks"])


def test_prose_pairs_use_verified_evidence_and_ignore_single_sided_facts():
    plan = _synthetic_rule_plan()
    plan["row_matching"].update(target_population="common_rows", identity_fields=["row_key"])
    plan["comparison"]["fields"] = [
        {"field": "disclosure_fact", "label": "披露事实", "operation": "semantic", "required": True},
    ]

    def doc(*phrases):
        return {"modules": [{
            "rule_id": plan["rule_identity"], "status": "EXTRACTED", "rows": [
                {"row_key": phrase, "label": phrase, "fields": {"disclosure_fact": value(phrase, "")}}
                for phrase in phrases
            ],
        }]}

    left, right = doc("明确说明不参与", "仅目标披露"), doc("合同禁止参与", "仅参考披露")
    result = _generic_compare_module(plan, left, right, None, [(0, 0, "MATCH")])
    assert result["status"] == "MATCH" and len(result["checks"]) == 1
    assert _generic_compare_module(plan, left, right, None, [])["status"] == "UNRESOLVED_STRUCTURE"
    assert _generic_compare_module(plan, left, right, None, [(0, 0, "MISMATCH")])["status"] == "MISMATCH"
    right["modules"][0]["rows"][0]["fields"]["disclosure_fact"]["evidence"] = {"status": "QUOTE_ONLY"}
    assert _generic_compare_module(plan, left, right, None, [(0, 0, "MATCH")])["status"] == "UNRESOLVED_STRUCTURE"


def test_one_sided_placeholder_row_is_not_silently_equated_with_absence():
    placeholder = {
        "label": "农、林、牧、渔业",
        "industry_code": "A",
        "industry_name": "农、林、牧、渔业",
        "market_scope": "domestic",
        "investment_scope": "index",
        "fields": {
            "fair_value": value("-"),
            "ratio_of_net_assets": value("-", "%"),
        },
    }
    result = compare_documents(
        document(industry_rows=[placeholder]),
        document(industry_rows=[]),
    )

    assert result["status"] == "MISMATCH"
    assert result["difference_count"] == 1
    assert module_result(result, "investment.industry_stock_portfolio")["differences"][0]["status"] == "MISSING_ROW"


def test_within_days_and_warn_allow_comparison_within_half_year():
    import copy
    _, plans, _ = load_investment_rule_definitions()
    plan = copy.deepcopy(plans["investment.asset_allocation"])
    plan["comparison"]["context_checks"] = [
        {
            "label": "定期报告披露日期不晚于招募说明书披露日期",
            "target_path": "document.document_info.disclosure_date",
            "reference_path": "document.document_info.disclosure_date",
            "operation": "reference_before_or_equal",
            "required": True,
        },
        {
            "label": "双方报告期末相距不超过183天",
            "target_path": "document.document_info.period_end",
            "reference_path": "document.document_info.period_end",
            "operation": "within_days",
            "max_days": 183,
            "required": True,
        },
        {
            "label": "双方报告期末不一致提示",
            "target_path": "document.document_info.period_end",
            "reference_path": "document.document_info.period_end",
            "operation": "date",
            "required": False,
            "on_mismatch": "warn",
        },
    ]
    left = document(disclosure="2025-11-24", period="2025-06-30", asset_rows=[asset_row("100")])
    right = document(disclosure="2025-10-28", period="2025-09-30", asset_rows=[asset_row("200")])

    result = compare_documents(left, right, {"investment.asset_allocation": plan})

    assert result["status"] == "MISMATCH"
    assert result["difference_count"] == 1
    assert any("2025-06-30" in w and "2025-09-30" in w for w in result["warnings"])

    far_right = document(disclosure="2025-10-28", period="2026-03-31", asset_rows=[asset_row("200")])
    blocked = compare_documents(left, far_right, {"investment.asset_allocation": plan})
    assert blocked["status"] == "UNRESOLVED"
    assert blocked["modules"][0]["status"] == "UNRESOLVED_STRUCTURE"


def test_hydrate_investment_document_dates_fills_prospectus_cover_month_and_version_date():
    from app.runtime import _hydrate_investment_document_dates

    left, right = _hydrate_investment_document_dates(
        {"document_info": {"fund_name": "样本基金", "disclosure_date": None, "period_end": "2025-06-30"}},
        {"document_info": {"fund_name": "样本基金", "disclosure_date": "2025-10-28", "period_end": "2025-09-30"}},
        {
            "prospectus": {
                "version_date_interval": None,
                "date_interval": {"start": "2025-11-01", "end": "2025-11-30"},
                "date_quote": "二〇二五年十一月",
            },
            "periodic_report": {},
        },
    )
    assert left["document_info"]["disclosure_date"] == "2025-11-01"
    assert right["document_info"]["disclosure_date"] == "2025-10-28"


def test_compiled_investment_rules_require_exact_period_end_match():
    _, plans, _ = load_investment_rule_definitions()
    assert plans
    for plan in plans.values():
        checks = plan["comparison"]["context_checks"]
        assert all(check.get("operation") != "within_days" for check in checks)
        assert any(
            check.get("operation") in {"date", "equals", "matches_target"}
            and check.get("required") is True
            and check.get("target_path") == "document.document_info.period_end"
            and check.get("reference_path") == "document.document_info.period_end"
            for check in checks
        )

    left = document(disclosure="2025-11-24", period="2025-06-30", asset_rows=[asset_row("100")])
    right_diff_period = document(disclosure="2025-10-28", period="2025-09-30", asset_rows=[asset_row("200")])
    blocked = compare_documents(left, right_diff_period, plans)
    assert blocked["status"] == "UNRESOLVED"
    assert blocked["difference_count"] == 0
    assert all(module["status"] == "UNRESOLVED_STRUCTURE" for module in blocked["modules"])
    assert any("2025-06-30" in module["review_message"] and "2025-09-30" in module["review_message"] for module in blocked["modules"])

    right_same_period = document(disclosure="2025-10-28", period="2025-06-30", asset_rows=[asset_row("200")])
    compared = compare_documents(left, right_same_period, plans)
    assert compared["status"] == "MISMATCH"
    assert compared["difference_count"] == 1


def test_hydrate_investment_document_dates_backfills_period_end_from_portfolio_period():
    from app.runtime import _hydrate_investment_document_dates

    left, _ = _hydrate_investment_document_dates(
        {"document_info": {"fund_name": "样本基金", "disclosure_date": "2025-11-24", "period_end": None}},
        {"document_info": {"fund_name": "样本基金", "disclosure_date": "2025-07-21", "period_end": "2025-06-30"}},
        {
            "prospectus": {
                "portfolio_period_end_interval": {"start": "2025-06-30", "end": "2025-06-30"},
                "portfolio_period_end_quote": "投资组合报告截止日为2025年06月30日",
            },
            "periodic_report": {},
        },
    )
    assert left["document_info"]["period_end"] == "2025-06-30"


def test_evaluate_declared_context_accepts_same_batch_prospectus_send_date():
    from app.comparison import evaluate_declared_context

    plan = {
        "comparison": {
            "context_checks": [],
            "context_checks_by_reference_role": {
                "prospectus": [
                    {
                        "label": "招募说明书版本日期不晚于产品资料概要披露时点",
                        "target_path": "document.metadata.compiled_date",
                        "reference_path": "document.metadata.version_date",
                        "operation": "reference_before_or_equal",
                        "required": True,
                    }
                ]
            },
            "context_check_groups": [],
        }
    }
    target = {"metadata": {"compiled_date": "2026-09-11", "sent_date": "2026-09-15"}}
    same_batch_ref = {"metadata": {"version_date": "2026-09-15"}}
    later_ref = {"metadata": {"version_date": "2026-09-20"}}

    ok_same, _ = evaluate_declared_context(plan, target, same_batch_ref, reference_role="prospectus")
    ok_later, _ = evaluate_declared_context(plan, target, later_ref, reference_role="prospectus")
    assert ok_same is True
    assert ok_later is False


def test_no_data_matches_across_scope_variants_and_tolerates_accompanying_not_disclosed():
    from app.comparison import _match_empty_disclosures

    left_disclosures = [
        {"status": "NO_DATA", "period_end": "2025-12-31", "scope": {"investment_scope": "all", "disclosure_scope": "all"}, "quote": "本基金本报告期末未持有股票。", "page": 10},
        {"status": "NO_DATA", "period_end": "2025-12-31", "scope": {"investment_scope": "all", "disclosure_scope": "all"}, "quote": "本基金本报告期末未持有股票。", "page": 11},
        {"status": "NOT_DISCLOSED", "period_end": "2025-12-31", "scope": {"investment_scope": "all", "disclosure_scope": "all"}, "quote": "无", "page": 12},
    ]
    right_disclosures = [
        {"status": "NO_DATA", "period_end": "2025-12-31", "scope": {"investment_scope": "all", "disclosure_scope": "top_n", "limit": 10}, "quote": "本基金本报告期末未持有股票。", "page": 20},
    ]
    pairs = _match_empty_disclosures(
        {"status": "EXTRACTED", "disclosures": left_disclosures},
        {"status": "EXTRACTED", "disclosures": right_disclosures},
        {"scope_fields": ["investment_scope"], "period_fields": ["period_end"]},
    )
    assert len(pairs) == 1
    assert pairs[0][0]["status"] == "NO_DATA"
    assert pairs[0][1]["status"] == "NO_DATA"


def test_generic_compare_proceeds_with_rows_when_one_side_unresolved_structure():
    _, plans, _ = load_investment_rule_definitions()
    plan = dict(plans["investment.industry_stock_portfolio"])
    row = lambda qty: {
        "row_key": "C", "row_label": "制造业", "parent_key": None,
        "industry_code": "C", "industry_name": "制造业", "market_scope": "境内", "investment_scope": "指数投资",
        "row_evidence": {"status": "LOCATED", "page": 1, "quote": f"C 制造业 {qty}"},
        "fields": {
            "fair_value": {"raw_text": qty, "normalized_value": qty, "unit": "元", "evidence": {"status": "LOCATED", "page": 1, "quote": qty}},
            "nav_ratio": {"raw_text": "10.00%", "normalized_value": "10.00", "unit": "%", "evidence": {"status": "LOCATED", "page": 1, "quote": "10.00%"}},
        },
    }
    left_doc = document(disclosure="2026-03-01", period="2025-12-31")
    right_doc = document(disclosure="2026-03-31", period="2025-12-31")
    left_doc["modules"] = [{
        "rule_id": "investment.industry_stock_portfolio",
        "title": "行业股票", "status": "UNRESOLVED_STRUCTURE",
        "rows": [row("100.00")], "disclosures": [], "source_warnings": ["部分合计行待确认"],
    }]
    right_doc["modules"] = [{
        "rule_id": "investment.industry_stock_portfolio",
        "title": "行业股票", "status": "EXTRACTED",
        "rows": [row("200.00")], "disclosures": [], "source_warnings": [],
    }]
    result = compare_documents(left_doc, right_doc, {"investment.industry_stock_portfolio": plan})
    module = result["modules"][0]
    assert len(module["checks"]) == 2
    assert any(c["status"] == "MISMATCH" and c["field_key"] == "fair_value" for c in module["checks"])
    assert any(c["status"] == "MATCH" and c["field_key"] == "nav_ratio" for c in module["checks"])


def test_protocol_scope_canonicalization_matches_bilingual_index_active_without_conflating_scopes():
    def stock(code: str, inv: str, mkt: str = "domestic"):
        return {
            "label": f"股票{code}", "stock_name": f"股票{code}", "stock_code": code,
            "market_scope": mkt, "investment_scope": inv,
            "fields": {"fair_value": value("100"), "quantity": value("10", "股"), "ratio_of_net_assets": value("1", "%")},
        }

    left = document(stock_rows=[stock("600519", "index", "unknown"), stock("688775", "active", "unknown")])
    right = document(stock_rows=[stock("600519", "指数投资", "境内"), stock("688775", "积极投资", "境内")])
    matched = module_result(compare_documents(left, right), "investment.stock_holdings")
    assert matched["status"] == "MATCH"
    assert matched["differences"] == []

    conflicting = document(stock_rows=[stock("600519", "积极投资", "境内")])
    unresolved = module_result(compare_documents(document(stock_rows=[stock("600519", "index", "境内")]), conflicting), "investment.stock_holdings")
    assert unresolved["status"] == "UNRESOLVED_STRUCTURE"


def test_empty_disclosures_treat_omitted_scope_and_explicit_all_as_equivalent():
    from app.comparison import _match_empty_disclosures

    left_disclosures = [
        {"status": "NO_DATA", "period_end": "2025-12-31", "scope": {"disclosure_scope": "all"}, "quote": "无。", "page": 52},
    ]
    right_disclosures = [
        {"status": "NO_DATA", "period_end": "2025-12-31", "scope": {"disclosure_scope": "all", "investment_scope": "all", "market_scope": "all"}, "quote": "无。", "page": 86},
    ]
    pairs = _match_empty_disclosures(
        {"status": "EXTRACTED", "disclosures": left_disclosures},
        {"status": "EXTRACTED", "disclosures": right_disclosures},
        {"scope_fields": ["investment_scope", "market_scope"], "period_fields": ["period_end"]},
    )
    assert len(pairs) == 1
    assert pairs[0][0]["status"] == "NO_DATA"
    assert pairs[0][1]["status"] == "NO_DATA"


def test_compare_semantic_facts_matches_unique_normalized_text_without_llm_call():
    import asyncio
    from app.runtime import WorkflowContext, _compare_semantic_facts

    class ForbidProvider:
        async def generate_text(self, *args, **kwargs):
            raise AssertionError("LLM should not be called when unique exact match exhausts one side")

    plan = {
        "row_matching": {"target_population": "common_rows"},
        "comparison": {
            "context_checks": [],
            "context_checks_by_reference_role": {},
            "context_check_groups": [],
            "fields": [{"field": "disclosure_fact", "operation": "semantic", "source_headers": []}],
        },
    }
    prospectus = {
        "document_info": {},
        "modules": [{
            "rule_id": "investment.stock_index_futures",
            "status": "EXTRACTED",
            "rows": [
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": "IF2509 1,800"}}}},
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": "本报告期内，基金投资股指期货的目的是为了提升基金的流动性水平，以及在期货贴\n水时作为现货的替代。"}}}},
            ],
        }],
    }
    periodic = {
        "document_info": {},
        "modules": [{
            "rule_id": "investment.stock_index_futures",
            "status": "EXTRACTED",
            "rows": [
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": "本报告期内，基金投资股指期货的目的是为了提升基金的流动性水平，以及在期货贴水时作\n为现货的替代。"}}}},
            ],
        }],
    }
    pairs = asyncio.run(_compare_semantic_facts(
        WorkflowContext(input_val={}, provider=ForbidProvider()),
        prospectus,
        periodic,
        {"execution_plans": {"investment.stock_index_futures": plan}, "rule_texts": {"investment.stock_index_futures": ""}},
    ))
    assert pairs == {"investment.stock_index_futures": [(1, 0, "MATCH")]}


def test_compare_semantic_facts_retries_once_on_empty_model_results():
    import asyncio
    from app.runtime import WorkflowContext, _compare_semantic_facts

    class RetryProvider:
        def __init__(self):
            self.calls = 0

        async def generate_text(self, system_prompt, user_prompt):
            self.calls += 1
            if self.calls == 1:
                return '{"results": []}'
            return '{"results": [{"target_id": 0, "reference_id": 0, "status": "MATCH"}]}'

    plan = {
        "row_matching": {"target_population": "common_rows"},
        "comparison": {
            "context_checks": [],
            "context_checks_by_reference_role": {},
            "context_check_groups": [],
            "fields": [{"field": "disclosure_fact", "operation": "semantic", "source_headers": []}],
        },
    }
    prospectus = {
        "document_info": {},
        "modules": [{
            "rule_id": "investment.restricted_stock_notes",
            "status": "EXTRACTED",
            "rows": [{"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": "流通受限股票情况说明"}}}}],
        }],
    }
    periodic = {
        "document_info": {},
        "modules": [{
            "rule_id": "investment.restricted_stock_notes",
            "status": "EXTRACTED",
            "rows": [{"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": "本基金期末持有流通受限股票情况"}}}}],
        }],
    }
    provider = RetryProvider()
    pairs = asyncio.run(_compare_semantic_facts(
        WorkflowContext(input_val={}, provider=provider),
        prospectus,
        periodic,
        {"execution_plans": {"investment.restricted_stock_notes": plan}, "rule_texts": {"investment.restricted_stock_notes": ""}},
    ))
    assert provider.calls == 2
    assert pairs == {"investment.restricted_stock_notes": [(0, 0, "MATCH")]}


def test_compare_semantic_facts_matches_equal_count_duplicates_and_delegates_unequal_counts():
    import asyncio
    from app.runtime import WorkflowContext, _compare_semantic_facts

    class CountingProvider:
        def __init__(self):
            self.prompts = []

        async def generate_text(self, system_prompt, user_prompt):
            self.prompts.append(user_prompt)
            return '{"results": [{"target_id": 0, "reference_id": 0, "status": "MATCH"}]}'

    plan = {
        "row_matching": {"target_population": "common_rows"},
        "comparison": {
            "context_checks": [],
            "context_checks_by_reference_role": {},
            "context_check_groups": [],
            "fields": [{"field": "disclosure_fact", "operation": "semantic", "source_headers": []}],
        },
    }
    dup_quote = "报告期内基金投资的前十名证券的其他发行主体，没有被监管部门立案调查的情形。"
    prospectus = {
        "document_info": {},
        "modules": [{
            "rule_id": "investment.portfolio_notes",
            "status": "EXTRACTED",
            "rows": [
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": "唯一事实A"}}}},
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": dup_quote}}}},
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": dup_quote}}}},
            ],
        }],
    }
    periodic_equal = {
        "document_info": {},
        "modules": [{
            "rule_id": "investment.portfolio_notes",
            "status": "EXTRACTED",
            "rows": [
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": "唯一事实A"}}}},
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": dup_quote}}}},
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": dup_quote}}}},
            ],
        }],
    }
    provider = CountingProvider()
    pairs_equal = asyncio.run(_compare_semantic_facts(
        WorkflowContext(input_val={}, provider=provider),
        prospectus,
        periodic_equal,
        {"execution_plans": {"investment.portfolio_notes": plan}, "rule_texts": {"investment.portfolio_notes": ""}},
    ))
    assert provider.prompts == []
    assert sorted(pairs_equal["investment.portfolio_notes"]) == [(0, 0, "MATCH"), (1, 1, "MATCH"), (2, 2, "MATCH")]

    # Unequal duplicate counts (2 vs 1) must still delegate to LLM rather than guessing.
    unequal_left = {
        "document_info": {},
        "modules": [{
            "rule_id": "investment.portfolio_notes",
            "status": "EXTRACTED",
            "rows": [
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": dup_quote}}}},
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": dup_quote}}}},
            ],
        }],
    }
    unequal_right = {
        "document_info": {},
        "modules": [{
            "rule_id": "investment.portfolio_notes",
            "status": "EXTRACTED",
            "rows": [
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": dup_quote}}}},
            ],
        }],
    }
    pairs_unequal = asyncio.run(_compare_semantic_facts(
        WorkflowContext(input_val={}, provider=provider),
        unequal_left,
        unequal_right,
        {"execution_plans": {"investment.portfolio_notes": plan}, "rule_texts": {"investment.portfolio_notes": ""}},
    ))
    assert len(provider.prompts) == 1
    assert pairs_unequal == {"investment.portfolio_notes": [(0, 0, "MATCH")]}


def test_compare_semantic_facts_matches_residual_after_stripping_matched_prefix_and_preserves_context():
    import asyncio, json
    from app.runtime import WorkflowContext, _compare_semantic_facts

    plan = {
        "row_matching": {"target_population": "common_rows"},
        "comparison": {
            "context_checks": [],
            "context_checks_by_reference_role": {},
            "context_check_groups": [],
            "fields": [{"field": "disclosure_fact", "operation": "semantic", "source_headers": []}],
        },
    }
    sent_a = "本基金投资的前十名证券的发行主体中，招商银行（600036）曾受到监管处罚。"
    sent_b = "本基金对上述主体所发行证券的投资决策程序符合相关规定。"

    class ForbidProvider:
        async def generate_text(self, *args, **kwargs):
            raise AssertionError("Residual exact match should resolve without LLM call")

    prospectus = {
        "document_info": {},
        "modules": [{
            "rule_id": "investment.portfolio_notes",
            "status": "EXTRACTED",
            "rows": [
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": sent_a}}}},
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": sent_b}}}},
            ],
        }],
    }
    periodic_compound = {
        "document_info": {},
        "modules": [{
            "rule_id": "investment.portfolio_notes",
            "status": "EXTRACTED",
            "rows": [
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": sent_a}}}},
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": f"{sent_a}\n\n{sent_b}"}}}},
            ],
        }],
    }
    pairs = asyncio.run(_compare_semantic_facts(
        WorkflowContext(input_val={}, provider=ForbidProvider()),
        prospectus,
        periodic_compound,
        {"execution_plans": {"investment.portfolio_notes": plan}, "rule_texts": {"investment.portfolio_notes": ""}},
    ))
    assert sorted(pairs["investment.portfolio_notes"]) == [(0, 0, "MATCH"), (1, 1, "MATCH")]

    # When remaining item differs slightly so LLM is needed, read-only matched context is included.
    captured_prompts = []

    class RecordingProvider:
        async def generate_text(self, system_prompt, user_prompt):
            captured_prompts.append(user_prompt)
            return '{"results": [{"target_id": 1, "reference_id": 1, "status": "MATCH"}]}'

    periodic_paraphrased = {
        "document_info": {},
        "modules": [{
            "rule_id": "investment.portfolio_notes",
            "status": "EXTRACTED",
            "rows": [
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": sent_a}}}},
                {"fields": {"disclosure_fact": {"evidence": {"status": "LOCATED", "quote": "关于上述招商银行的投资决策程序合规。"}}}},
            ],
        }],
    }
    pairs2 = asyncio.run(_compare_semantic_facts(
        WorkflowContext(input_val={}, provider=RecordingProvider()),
        prospectus,
        periodic_paraphrased,
        {"execution_plans": {"investment.portfolio_notes": plan}, "rule_texts": {"investment.portfolio_notes": ""}},
    ))
    assert sorted(pairs2["investment.portfolio_notes"]) == [(0, 0, "MATCH"), (1, 1, "MATCH")]
    assert len(captured_prompts) == 1
    assert "已确认一致的上文参考" in captured_prompts[0]
    assert "招商银行（600036）" in captured_prompts[0]


def test_empty_disclosures_align_all_scope_no_data_with_same_period_sub_scopes_only():
    from app.comparison import _match_empty_disclosures

    left = {
        "status": "EXTRACTED",
        "disclosures": [
            {"status": "NO_DATA", "period_end": "2025-12-31", "scope": {"disclosure_scope": "all"}, "quote": "未持有股票。"},
        ],
    }
    right_same_period = {
        "status": "EXTRACTED",
        "disclosures": [
            {"status": "NO_DATA", "period_end": "2025-12-31", "scope": {"market_scope": "境内"}, "quote": "未持有境内股票。"},
            {"status": "NO_DATA", "period_end": "2025-12-31", "scope": {"market_scope": "港股通"}, "quote": "未持有港股通股票。"},
        ],
    }
    pairs = _match_empty_disclosures(left, right_same_period, {"scope_fields": ["market_scope"], "period_fields": ["period_end"]})
    assert len(pairs) == 2

    # Different period_end must NOT match.
    right_diff_period = {
        "status": "EXTRACTED",
        "disclosures": [
            {"status": "NO_DATA", "period_end": "2024-12-31", "scope": {"market_scope": "境内"}, "quote": "未持有境内股票。"},
        ],
    }
    assert _match_empty_disclosures(left, right_diff_period, {"scope_fields": ["market_scope"], "period_fields": ["period_end"]}) == []

    # Two distinct sub-scopes without an all-scope anchor must NOT match.
    only_hk = {
        "status": "EXTRACTED",
        "disclosures": [
            {"status": "NO_DATA", "period_end": "2025-12-31", "scope": {"market_scope": "港股通"}, "quote": "未持有港股通股票。"},
        ],
    }
    only_dom = {
        "status": "EXTRACTED",
        "disclosures": [
            {"status": "NO_DATA", "period_end": "2025-12-31", "scope": {"market_scope": "境内"}, "quote": "未持有境内股票。"},
        ],
    }
    assert _match_empty_disclosures(only_dom, only_hk, {"scope_fields": ["market_scope"], "period_fields": ["period_end"]}) == []


def test_negative_semantic_row_aligns_with_opposite_side_no_data_disclosure():
    left_doc = document()
    right_doc = document()
    left_doc["modules"] = [{
        "rule_id": "investment.stock_index_futures",
        "status": "EXTRACTED",
        "rows": [],
        "disclosures": [{
            "status": "NO_DATA",
            "period_end": "2025-12-31",
            "scope": {"disclosure_scope": "all"},
            "page": 50,
            "quote": "根据本基金合同规定，本基金不参与股指期货交易。",
        }],
    }]
    right_doc["modules"] = [{
        "rule_id": "investment.stock_index_futures",
        "status": "EXTRACTED",
        "disclosures": [],
        "rows": [{
            "label": "股指期货交易",
            "fields": {
                "disclosure_fact": {
                    "raw_text": "根据本基金合同规定，本基金不参与股指期货交易。",
                    "evidence": {"status": "LOCATED", "page": 10, "quote": "根据本基金合同规定，本基金不参与股指期货交易。"},
                },
            },
        }],
    }]
    matched = module_result(compare_documents(left_doc, right_doc), "investment.stock_index_futures")
    assert matched["status"] == "MATCH"

    # Positive holding row on right must NOT collapse as NO_DATA / MATCH.
    right_positive = document()
    right_positive["modules"] = [{
        "rule_id": "investment.stock_index_futures",
        "status": "EXTRACTED",
        "disclosures": [],
        "rows": [{
            "label": "IF2512",
            "fields": {
                "disclosure_fact": {
                    "raw_text": "IF2512 1,000 1,156,980,000.00",
                    "evidence": {"status": "LOCATED", "page": 10, "quote": "IF2512 1,000 1,156,980,000.00"},
                },
            },
        }],
    }]
    mismatched = module_result(compare_documents(left_doc, right_positive), "investment.stock_index_futures")
    assert mismatched["status"] == "UNRESOLVED_STRUCTURE"


def test_common_rows_semantic_partial_unresolved_invariant_and_runtime_pairing():
    import asyncio
    from app.comparison import _load_active_investment_plans
    from app.runtime import WorkflowContext, _compare_semantic_facts

    policy_text = "本报告期内，基金投资股指期货的目的是为了提升基金的流动性水平，以及在期货贴水时作为现货的替代。"

    class ForbidProvider:
        async def generate_text(self, *args, **kwargs):
            raise AssertionError("LLM should not be called for unique verbatim substantive sentence")

    left_doc = document()
    left_doc["modules"] = [{
        "rule_id": "investment.stock_index_futures",
        "status": "UNRESOLVED_STRUCTURE",
        "rows": [
            {
                "label": "IF2509",
                "fields": {"disclosure_fact": {"raw_text": "1800", "evidence": {"status": "UNVERIFIED", "quote": "IF2509 1800"}}},
            },
            {
                "label": "本基金投资股指期货的投资政策",
                "row_evidence": {"status": "LOCATED", "page": 62, "quote": policy_text},
                "fields": {"disclosure_fact": {"raw_text": policy_text, "evidence": {"status": "LOCATED", "page": 62, "quote": policy_text}}},
            },
        ],
    }]
    right_doc = document()
    right_doc["modules"] = [{
        "rule_id": "investment.stock_index_futures",
        "status": "EXTRACTED",
        "rows": [{
            "label": "投资政策",
            "row_evidence": {"status": "LOCATED", "page": 56, "quote": f"7.10 本基金投资股指期货的投资政策 {policy_text}"},
            "fields": {"disclosure_fact": {"raw_text": policy_text, "evidence": {"status": "LOCATED", "page": 56, "quote": policy_text}}},
        }],
    }]

    plans = _load_active_investment_plans()
    pairs = asyncio.run(_compare_semantic_facts(
        WorkflowContext(input_val={}, provider=ForbidProvider()),
        left_doc,
        right_doc,
        {"execution_plans": plans, "rule_texts": {}},
    ))
    assert pairs["investment.stock_index_futures"] == [(1, 0, "MATCH")]

    # Opposite side EXTRACTED and all its rows paired -> MATCH.
    matched = module_result(
        compare_documents(left_doc, right_doc, semantic_pairs=pairs),
        "investment.stock_index_futures",
    )
    assert matched["status"] == "MATCH"

    # Anti-false-MATCH: opposite side EXTRACTED has an unmatched second row -> MUST stay UNRESOLVED_STRUCTURE.
    right_two_rows = document()
    right_two_rows["modules"] = [{
        "rule_id": "investment.stock_index_futures",
        "status": "EXTRACTED",
        "rows": [
            {"label": "投资政策", "fields": {"disclosure_fact": {"raw_text": policy_text, "evidence": {"status": "LOCATED", "page": 56, "quote": policy_text}}}},
            {"label": "IF2509", "fields": {"disclosure_fact": {"raw_text": "1800", "evidence": {"status": "LOCATED", "page": 21, "quote": "IF2509 1800"}}}},
        ],
    }]
    kept_unresolved = module_result(
        compare_documents(left_doc, right_two_rows, semantic_pairs=pairs),
        "investment.stock_index_futures",
    )
    assert kept_unresolved["status"] == "UNRESOLVED_STRUCTURE"


def test_canonical_unit_strips_explanatory_parentheses_while_preserving_scale_and_currency():
    from app.comparison import _canonical_unit, _numeric_equal

    assert _canonical_unit("元（摊余成本）") == "元"
    assert _canonical_unit("%（占基金资产净值比例）") == "%"
    assert _canonical_unit("人民币元（公允价值）") == "元"
    assert _canonical_unit("万元") == "万元"
    assert _canonical_unit("美元") == "美元"

    assert _numeric_equal(
        {"normalized_value": "937523163.73", "unit": "元（摊余成本）"},
        {"normalized_value": "937523163.73", "unit": "元"},
    ) is True
    assert _numeric_equal(
        {"normalized_value": "5.15", "unit": "%（占基金资产净值比例）"},
        {"normalized_value": "5.15", "unit": "%"},
    ) is True
    assert _numeric_equal(
        {"normalized_value": "100", "unit": "万元"},
        {"normalized_value": "100", "unit": "元"},
    ) is None
    assert _numeric_equal(
        {"normalized_value": "100", "unit": "美元"},
        {"normalized_value": "100", "unit": "元"},
    ) is None


def test_quote_only_numeric_cell_matches_when_row_is_located_and_contains_quote():
    row = lambda row_status, row_quote, cell_status, cell_quote: {
        "row_key": "112505373",
        "row_label": "112505373",
        "security_code": "112505373",
        "security_name": "25兴业银行CD053",
        "market_scope": "all",
        "investment_scope": "all",
        "row_evidence": {"status": row_status, "page": 11, "quote": row_quote},
        "fields": {
            "holding_quantity": {
                "raw_text": "3,000,000", "normalized_value": "3000000", "unit": "张",
                "evidence": {"status": cell_status, "page": 11, "quote": cell_quote},
            },
            "fair_value": {
                "raw_text": "299,000,000.00", "normalized_value": "299000000.00", "unit": "元",
                "evidence": {"status": "LOCATED", "page": 11, "quote": "299,000,000.00"},
            },
            "nav_ratio": {
                "raw_text": "1.64", "normalized_value": "1.64", "unit": "%",
                "evidence": {"status": "LOCATED", "page": 11, "quote": "1.64"},
            },
        },
    }
    left_doc = document(disclosure="2025-12-16", period="2025-09-30")
    right_doc = document(disclosure="2025-10-28", period="2025-09-30")
    left_doc["modules"] = [{
        "rule_id": "investment.top_bond_holdings",
        "status": "EXTRACTED",
        "rows": [row("LOCATED", "5 112505373 25兴业银行CD053 3,000,000 299,000,000.00 1.64", "LOCATED", "3,000,000")],
    }]
    right_doc["modules"] = [{
        "rule_id": "investment.top_bond_holdings",
        "status": "EXTRACTED",
        "rows": [row("LOCATED", "5 112505373 25兴业银行CD053 3,000,000 299,000,000.00 1.64", "QUOTE_ONLY", "3,000,000")],
    }]
    assert module_result(compare_documents(left_doc, right_doc), "investment.top_bond_holdings")["status"] == "MATCH"

    # Cell quote missing from row_evidence.quote must stay UNRESOLVED_STRUCTURE.
    right_doc["modules"][0]["rows"][0]["row_evidence"]["quote"] = "5 112505373 25兴业银行CD053 299,000,000.00 1.64"
    assert module_result(compare_documents(left_doc, right_doc), "investment.top_bond_holdings")["status"] == "UNRESOLVED_STRUCTURE"

    # Unlocated parent row must stay UNRESOLVED_STRUCTURE.
    right_doc["modules"][0]["rows"][0]["row_evidence"] = {"status": "QUOTE_ONLY", "page": 11, "quote": "3,000,000"}
    assert module_result(compare_documents(left_doc, right_doc), "investment.top_bond_holdings")["status"] == "UNRESOLVED_STRUCTURE"


def test_generic_compare_marks_both_sides_not_disclosed_as_not_applicable():
    left_doc = document(disclosure="2025-12-16", period="2025-09-30")
    right_doc = document(disclosure="2025-10-28", period="2025-09-30")
    mod = lambda: {
        "rule_id": "investment.treasury_futures",
        "status": "EXTRACTED",
        "rows": [],
        "disclosures": [{"status": "NOT_DISCLOSED", "period_end": "2025-09-30", "scope": {"disclosure_scope": "all"}, "page": None, "quote": "", "evidence": None}],
    }
    left_doc["modules"] = [mod()]
    right_doc["modules"] = [mod()]
    res = module_result(compare_documents(left_doc, right_doc), "investment.treasury_futures")
    assert res["status"] == "NOT_APPLICABLE"
    assert res["differences"] == []


def test_qdii_scope_aliases_and_wrapped_security_codes_align_cleanly():
    left_stock = {
        "row_key": "MSFT US", "label": "MICROSOFT CORP",
        "security_code": "MSFT US", "security_name": "MICROSOFT CORP",
        "market_scope": "US", "investment_scope": "index",
        "fields": {
            "security_name": value("MICROSOFT CORP"),
            "holding_quantity": value("100", "股"),
            "fair_value": value("1000.00", "元"),
            "nav_ratio": value("1.50", "%"),
        },
    }
    right_stock = {
        **left_stock,
        "row_key": "US MSFT",
        "security_code": "US MSFT",
        "market_scope": "美国",
        "investment_scope": "指数投资",
    }
    res_stock = module_result(
        compare_documents(document(stock_rows=[left_stock]), document(stock_rows=[right_stock])),
        "investment.stock_holdings",
    )
    assert res_stock["status"] == "MATCH"

    # Unsplit single GICS industry table with market_scope="all" and 合计 label aligns cleanly,
    # while market_scope="unknown" still stays UNRESOLVED and domestic vs hk_connect stay separate.
    left_ind = [
        {"row_key": "total", "label": "合计", "market_scope": "all", "investment_scope": "index",
         "fields": {"fair_value": value("9000.00", "元"), "nav_ratio": value("92.39", "%")}},
        {"row_key": "it", "label": "信息技术", "industry_name": "信息技术", "market_scope": "all", "investment_scope": "index",
         "fields": {"fair_value": value("4000.00", "元"), "nav_ratio": value("48.96", "%")}},
    ]
    right_ind = [
        {"row_key": "sum", "label": "合计", "market_scope": "all", "investment_scope": "指数投资",
         "fields": {"fair_value": value("9000.00", "元"), "nav_ratio": value("92.39", "%")}},
        {"row_key": "信息技术", "label": "信息技术", "industry_name": "信息技术", "market_scope": "all", "investment_scope": "指数投资",
         "fields": {"fair_value": value("4000.00", "元"), "nav_ratio": value("48.96", "%")}},
    ]
    res_ind = module_result(
        compare_documents(document(industry_rows=left_ind), document(industry_rows=right_ind)),
        "investment.industry_stock_portfolio",
    )
    assert res_ind["status"] == "MATCH"


def test_compare_semantic_facts_handles_one_to_many_duplicate_entries():
    import asyncio
    import json
    from app.runtime import WorkflowContext, _compare_semantic_facts

    class DuplicatePairProvider:
        def __init__(self, second_status: str):
            self.second_status = second_status

        async def generate_text(self, *args, **kwargs):
            return json.dumps({
                "results": [
                    {"target_id": 0, "reference_id": 0, "status": "MATCH"},
                    {"target_id": 0, "reference_id": 1, "status": self.second_status},
                ]
            })

    plan = {
        "row_matching": {"target_population": "common_rows"},
        "comparison": {
            "context_checks": [],
            "context_checks_by_reference_role": {},
            "context_check_groups": [],
            "fields": [{"field": "disclosure_fact", "operation": "semantic", "source_headers": []}],
        },
    }
    q0 = "期末净额为零。公允价值变动为-766,058.83元。"
    r0 = "期末公允价值以抵销后净额列报，净额为零。"
    r1 = "期货投资公允价值变动金额为人民币-766,058.83元。"
    left_doc = {
        "document_info": {},
        "modules": [{
            "rule_id": "investment.stock_index_futures",
            "status": "EXTRACTED",
            "rows": [{
                "label": "注",
                "fields": {"disclosure_fact": {"raw_text": q0, "evidence": {"status": "LOCATED", "page": 75, "quote": q0}}},
            }],
        }],
    }
    right_doc = {
        "document_info": {},
        "modules": [{
            "rule_id": "investment.stock_index_futures",
            "status": "EXTRACTED",
            "rows": [
                {"label": "期末净额", "fields": {"disclosure_fact": {"raw_text": r0, "evidence": {"status": "LOCATED", "page": 10, "quote": r0}}}},
                {"label": "公允价值变动", "fields": {"disclosure_fact": {"raw_text": r1, "evidence": {"status": "LOCATED", "page": 10, "quote": r1}}}},
            ],
        }],
    }

    snapshot = {"execution_plans": {"investment.stock_index_futures": plan}, "rule_texts": {"investment.stock_index_futures": ""}}
    pairs_match = asyncio.run(_compare_semantic_facts(
        WorkflowContext(input_val={}, provider=DuplicatePairProvider("MATCH")),
        left_doc,
        right_doc,
        snapshot,
    ))
    assert pairs_match == {"investment.stock_index_futures": [(0, 0, "MATCH")]}

    pairs_mismatch = asyncio.run(_compare_semantic_facts(
        WorkflowContext(input_val={}, provider=DuplicatePairProvider("MISMATCH")),
        left_doc,
        right_doc,
        snapshot,
    ))
    assert pairs_mismatch == {"investment.stock_index_futures": [(0, 0, "MISMATCH")]}


def test_dash_placeholder_rows_with_explicit_no_data_align_with_negative_disclosure():
    plan = {
        "rule_identity": "investment.stock_index_futures",
        "display_title": "股指期货投资",
        "row_matching": {
            "target_population": "common_rows",
            "identity_fields": ["label"],
            "scope_fields": ["disclosure_scope"],
            "required_scope_fields": [],
            "match_mode": "exact",
            "reference_superset_allowed": False,
        },
        "comparison": {
            "fields": [{"field": "amount", "operation": "decimal"}],
            "context_checks": [],
            "context_check_groups": [],
        },
    }
    left_doc = {
        "document_info": {"period_end": "2025-12-31"},
        "modules": [{
            "rule_id": "investment.stock_index_futures",
            "status": "EXTRACTED",
            "rows": [
                {"label": "公允价值变动总额合计(元)", "disclosure_scope": "all", "fields": {"amount": {"raw_text": "－"}}},
                {"label": "股指期货投资本期收益(元)", "disclosure_scope": "all", "fields": {"amount": {"raw_text": "0.00"}}},
            ],
            "disclosures": [{"status": "NO_DATA", "period_end": "2025-12-31", "scope": {"disclosure_scope": "all"}, "quote": "注：本基金本报告期末未投资股指期货。"}],
        }],
    }
    right_doc = {
        "document_info": {"period_end": "2025-12-31"},
        "modules": [{
            "rule_id": "investment.stock_index_futures",
            "status": "EXTRACTED",
            "rows": [],
            "disclosures": [{"status": "NO_DATA", "period_end": "2025-12-31", "scope": {"disclosure_scope": "all"}, "quote": "本基金本报告期末未持有股指期货。"}],
        }],
    }
    result = compare_documents(left_doc, right_doc, execution_plans={"investment.stock_index_futures": plan})
    assert result["status"] == "MATCH"
    assert result["difference_count"] == 0

    # Real non-zero row alongside NO_DATA must still be flagged as MISMATCH
    left_real = {
        "document_info": {"period_end": "2025-12-31"},
        "modules": [{
            "rule_id": "investment.stock_index_futures",
            "status": "EXTRACTED",
            "rows": [{"label": "公允价值变动总额合计(元)", "disclosure_scope": "all", "fields": {"amount": {"raw_text": "12345.67"}}}],
            "disclosures": [{"status": "NO_DATA", "period_end": "2025-12-31", "scope": {"disclosure_scope": "all"}, "quote": "注：本基金本报告期末未投资股指期货。"}],
        }],
    }
    mismatch = compare_documents(left_real, right_doc, execution_plans={"investment.stock_index_futures": plan})
    assert mismatch["status"] == "MISMATCH"

