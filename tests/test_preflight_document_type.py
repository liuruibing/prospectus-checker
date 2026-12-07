import pymupdf as fitz

from app.preflight import (
    _apply_consistent_batch_fund_names,
    _document_metadata,
    _extract_product_name,
    preflight_documents,
    preflight_historical_documents,
    preflight_summary_documents,
)
from app.runtime import _summary_document_metadata


def _pdf_bytes(text: str) -> bytes:
    document = fitz.open()
    page = document.new_page(width=600, height=800)
    page.insert_text((40, 60), text, fontname="china-s", fontsize=12)
    content = document.tobytes()
    document.close()
    return content


def test_prospectus_product_name_returns_none_when_cover_has_no_fund_name():
    assert _extract_product_name("招募说明书", "prospectus") is None


def test_investment_flow_rejects_product_summary_uploaded_as_periodic_report():
    result = preflight_documents({
        "prospectus_filename": "招募说明书.pdf",
        "prospectus_content": _pdf_bytes("易方达上证50交易型开放式指数证券投资基金更新的招募说明书"),
        "periodic_filename": "基金产品资料概要更新.pdf",
        "periodic_content": _pdf_bytes("易方达上证50交易型开放式指数证券投资基金 产品资料概要更新 编制日期：2026年1月26日"),
    })

    assert result["status"] == "WRONG_DOCUMENT_TYPE"
    assert result["blocked"] is True
    assert "产品资料概要核对" in result["message"]


def test_investment_preflight_does_not_reject_by_arbitrary_cover_to_period_gap():
    result = preflight_documents({
        "prospectus_filename": "招募说明书.pdf",
        "prospectus_content": _pdf_bytes(
            "样本债券型证券投资基金更新的招募说明书\n2025年11月\n基金代码：000001"
        ),
        "periodic_filename": "定期报告.pdf",
        "periodic_content": _pdf_bytes(
            "样本债券型证券投资基金2024年年度报告\n报告期末：2024年12月31日\n基金代码：000001"
        ),
    })

    assert result["date_gap_days"] > 183
    assert result["status"] == "READY"
    assert result["blocked"] is False


def test_summary_flow_requires_summary_and_accepts_periodic_report_role():
    result = preflight_summary_documents({"documents": {
        "product_summary": {"filename": "产品资料概要.pdf", "content": _pdf_bytes("易方达上证50交易型开放式指数证券投资基金基金产品资料概要更新\n编制日期：2026年1月26日\n基金代码：510100")},
        "periodic_report": {"filename": "定期报告.pdf", "content": _pdf_bytes("易方达上证50交易型开放式指数证券投资基金2025年第4季度报告\n报告送出日期：2026年1月22日\n基金代码：510100")},
    }})
    assert result["status"] == "READY"
    assert result["blocked"] is False
    assert result["periodic_report"]["fund_code"] == "510100"
    assert result["periodic_report"]["report_quarter"] == "4"
    assert result["periodic_report"]["report_subtype"] == "quarterly"
    assert result["periodic_report"]["report_send_date_interval"] == {"start": "2026-01-22", "end": "2026-01-22"}


def test_historical_preflight_preserves_each_report_and_quarter_metadata():
    result = preflight_historical_documents({"documents": {
        "prospectus": {"filename": "招募说明书.pdf", "content": _pdf_bytes("样本证券投资基金更新的招募说明书 2026年3月")},
        "historical_report_001": {"filename": "2025年4季度报告.pdf", "content": _pdf_bytes("样本证券投资基金2025年第4季度报告\n报告期末：2025年12月31日\n报告送出日期：2026年1月20日")},
    }})
    assert result["status"] == "READY"
    assert result["documents"]["historical_report_001"]["report_subtype"] == "quarterly"
    assert result["documents"]["historical_report_001"]["report_quarter"] == "4"


def test_summary_preflight_collects_identity_facts_without_deciding_business_match():
    result = preflight_summary_documents({"documents": {
        "product_summary": {"filename": "产品资料概要.pdf", "content": _pdf_bytes("易方达上证50交易型开放式指数证券投资基金基金产品资料概要更新\n编制日期：2026年1月26日\n基金代码：510100")},
        "periodic_report": {"filename": "定期报告.pdf", "content": _pdf_bytes("华夏沪深300交易型开放式指数证券投资基金2025年第4季度报告\n报告送出日期：2026年1月22日\n基金代码：510330")},
    }})
    assert result["status"] == "READY"
    assert result["blocked"] is False
    assert result["product_summary"]["fund_code"] == "510100"
    assert result["periodic_report"]["fund_code"] == "510330"
    assert "identity_conflict_diagnostic" not in result


def test_summary_preflight_collects_dates_without_selecting_source():
    result = preflight_summary_documents({"documents": {
        "product_summary": {"filename": "产品资料概要.pdf", "content": _pdf_bytes(
            "易方达上证50交易型开放式指数证券投资基金基金产品资料概要更新\n编制日期：2026年1月10日\n基金代码：510100"
        )},
        "periodic_report": {"filename": "定期报告.pdf", "content": _pdf_bytes(
            "易方达上证50交易型开放式指数证券投资基金2025年第4季度报告\n报告送出日期：2026年1月22日\n基金代码：510100"
        )},
    }})
    assert result["status"] == "READY"
    assert result["blocked"] is False
    assert result["product_summary"]["date_interval"] == {"start": "2026-01-10", "end": "2026-01-10"}
    assert result["periodic_report"]["report_send_date_interval"] == {"start": "2026-01-22", "end": "2026-01-22"}
    assert "report_not_available_at_compilation" not in result


def test_summary_workflow_preserves_filename_date_separately_from_prospectus_pdf_date():
    facts = {
        "date_interval": {"start": "2025-11-01", "end": "2025-11-30"},
        "date_label": "招募说明书封面日期",
        "filename_date_interval": {"start": "2025-11-24", "end": "2025-11-24"},
        "filename_date_quote": "文件名日期前缀：2025-11-24",
        "filename_date_precision": "day",
        "version_date_interval": {"start": "2025-11-24", "end": "2025-11-24"},
        "version_date_quote": "文件名日期前缀：2025-11-24",
        "version_date_source": "filename",
        "version_date_precision": "day",
        "fund_name": "样本基金",
        "fund_code": None,
        "fund_codes": [],
    }

    metadata = _summary_document_metadata("prospectus", facts)

    assert metadata["date_interval"] == facts["date_interval"]
    assert metadata["filename_date_interval"] == facts["filename_date_interval"]
    assert metadata["filename_date_quote"] == facts["filename_date_quote"]
    assert metadata["version_date"] == "2025-11-24"
    assert metadata["version_date_interval"] == facts["version_date_interval"]
    assert metadata["version_date_source"] == "filename"


def test_prospectus_version_date_uses_compatible_filename_day_when_cover_has_only_month():
    facts = _document_metadata(
        "2025-11-24_样本基金招募说明书.pdf",
        _pdf_bytes("样本基金更新的招募说明书\n2025年11月"),
        "prospectus",
    )

    assert facts["date_interval"] == {"start": "2025-11-01", "end": "2025-11-30"}
    assert facts["version_date_interval"] == {"start": "2025-11-24", "end": "2025-11-24"}
    assert facts["version_date_source"] == "filename"


def test_prospectus_version_date_does_not_use_filename_day_outside_cover_month():
    facts = _document_metadata(
        "2025-12-01_样本基金招募说明书.pdf",
        _pdf_bytes("样本基金更新的招募说明书\n2025年11月"),
        "prospectus",
    )

    assert facts["filename_date_interval"] == {"start": "2025-12-01", "end": "2025-12-01"}
    assert facts["version_date_interval"] is None


def test_summary_a_share_codes_match_report_master_and_front_back_codes():
    summary_path = "assets/华夏成长证券投资基金/2026-07-27_产品资料概要更新_A份额.pdf"
    report_path = "assets/华夏成长证券投资基金/2026-07-21_2026年第2季度报告.pdf"
    result = preflight_summary_documents({"documents": {
        "product_summary": {"filename": summary_path.rsplit("/", 1)[-1], "content": open(summary_path, "rb").read()},
        "periodic_report": {"filename": report_path.rsplit("/", 1)[-1], "content": open(report_path, "rb").read()},
    }})
    assert result["status"] == "READY"
    assert result["blocked"] is False
    assert result["product_summary"]["fund_code"] == "000001"
    assert {"000001", "000002"}.issubset(set(result["product_summary"]["fund_codes"]))
    assert {"000001", "000002"}.issubset(set(result["periodic_report"]["fund_codes"]))


def test_summary_fallback_accepts_same_fund_with_parenthesized_share_alias():
    summary_path = "assets/华夏成长证券投资基金/2026-07-27_产品资料概要更新_A份额.pdf"
    report_path = "assets/华夏成长证券投资基金/2026-07-21_2026年第2季度报告.pdf"
    prospectus_path = "assets/华夏成长证券投资基金/2026-07-27_招募说明书更新.pdf"
    result = preflight_summary_documents({"documents": {
        "product_summary": {"filename": summary_path.rsplit("/", 1)[-1], "content": open(summary_path, "rb").read()},
        "periodic_report": {"filename": report_path.rsplit("/", 1)[-1], "content": open(report_path, "rb").read()},
        "prospectus": {"filename": prospectus_path.rsplit("/", 1)[-1], "content": open(prospectus_path, "rb").read()},
    }})
    assert result["status"] == "READY"
    assert result["blocked"] is False


def test_510300_prospectus_identity_ignores_unrelated_later_sample_market_code():
    product_dir = "assets/华泰柏瑞沪深300交易型开放式指数证券投资基金"
    summary_path = f"{product_dir}/2025-11-24_产品资料概要更新.pdf"
    report_path = f"{product_dir}/2025-10-28_2025年第3季度报告.pdf"
    prospectus_path = f"{product_dir}/2025-11-24_招募说明书更新_2025年第3号.pdf"
    result = preflight_summary_documents({"documents": {
        "product_summary": {"filename": summary_path.rsplit("/", 1)[-1], "content": open(summary_path, "rb").read()},
        "periodic_report": {"filename": report_path.rsplit("/", 1)[-1], "content": open(report_path, "rb").read()},
        "prospectus": {"filename": prospectus_path.rsplit("/", 1)[-1], "content": open(prospectus_path, "rb").read()},
    }})

    assert result["status"] == "READY"
    assert result["blocked"] is False
    assert result["product_summary"]["fund_code"] == "510300"
    assert result["periodic_report"]["fund_code"] == "510300"
    assert result["prospectus"]["fund_name"] == result["product_summary"]["fund_name"]
    assert result["prospectus"]["fund_code"] is None
def test_wrapped_prospectus_title_and_summary_share_class_keep_product_identity():
    from app.preflight import _extract_fund_code, _extract_product_name
    assert _extract_product_name('样本债券型证券投资基金更新的招募\n说明书', 'prospectus') == '样本债券型证券投资基金'
    assert _extract_product_name('样本债券型证券投资基金（C类份额）基金产品资料概要', 'product_summary') == '样本债券型证券投资基金'
    assert _extract_product_name('华夏成长证券投资基金（华夏成长混合A）基金产品资料概要更新', 'product_summary') == '华夏成长证券投资基金'
    summary_table = (
        "000001\n000001（前端）\n基金简称\n华夏成长混合\n基金代码\n000002（后端）\n"
        "下属基金简称\n华夏成长混合A\n下属基金代码\n000001\n"
    )
    assert _extract_fund_code(summary_table) == '000001'


def test_periodic_report_distinguishes_report_period_from_short_send_date_label():
    metadata = _document_metadata(
        "基金2025年第4季度报告.pdf",
        _pdf_bytes(
            "样本债券型证券投资基金2025年第4季度报告\n"
            "报告期末：2025年12月31日\n送出日期：2026年1月21日\n"
            "基金代码：000001"
        ),
        "periodic_report",
    )

    assert metadata["date_interval"] == {"start": "2025-12-31", "end": "2025-12-31"}
    assert metadata["report_send_date_interval"] == {"start": "2026-01-21", "end": "2026-01-21"}


def test_periodic_report_identity_codes_are_found_after_front_matter():
    pdf = fitz.open()
    cover = pdf.new_page(width=600, height=800)
    cover.insert_text((40, 60), "博时信用债券投资基金2026年中期报告", fontname="china-s", fontsize=12)
    for _ in range(3):
        pdf.new_page(width=600, height=800)
    identity_page = pdf.new_page(width=600, height=800)
    identity_page.insert_text(
        (40, 60),
        "基金主代码\n050011\n下属分级基金的交易代码\n050011\n050111",
        fontname="china-s", fontsize=12,
    )
    content = pdf.tobytes()
    pdf.close()

    metadata = _document_metadata("2026年中期报告.pdf", content, "periodic_report")

    assert metadata["fund_code"] == "050011"
    assert "050011" in metadata["fund_codes"]


def test_periodic_report_does_not_guess_send_date_from_unlabelled_cover_dates():
    pdf = fitz.open()
    cover = pdf.new_page(width=600, height=800)
    cover.insert_text((40, 60), "样本债券型证券投资基金2025年第4季度报告\n报告期末：2025年12月31日", fontname="china-s", fontsize=12)
    later = pdf.new_page(width=600, height=800)
    later.insert_text((40, 60), "注：C类份额自2015年9月30日起存续。", fontname="china-s", fontsize=12)
    content = pdf.tobytes()
    pdf.close()
    metadata = _document_metadata(
        "基金2025年第4季度报告.pdf",
        content,
        "periodic_report",
    )

    assert metadata["date_interval"] == {"start": "2025-12-31", "end": "2025-12-31"}
    assert metadata["report_send_date_interval"] is None


def test_filename_iso_date_is_exposed_as_separate_candidate_not_pdf_date():
    metadata = _document_metadata(
        "2025-11-24_招募说明书更新.pdf",
        _pdf_bytes("样本债券型证券投资基金更新的招募说明书\n2025年11月"),
        "prospectus",
    )

    assert metadata["date_interval"] == {"start": "2025-11-01", "end": "2025-11-30"}
    assert metadata["filename_date_interval"] == {"start": "2025-11-24", "end": "2025-11-24"}
    assert metadata["filename_date_quote"] == "文件名日期前缀：2025-11-24"
    assert metadata["filename_date_precision"] == "day"


def test_filename_date_candidate_requires_a_valid_iso_prefix():
    for filename in ("说明书_2025-11-24.pdf", "2025-13-40_说明书.pdf", "2025年11月说明书.pdf"):
        metadata = _document_metadata(filename, _pdf_bytes("样本债券型证券投资基金更新的招募说明书"), "prospectus")
        assert metadata["filename_date_interval"] is None
        assert metadata["filename_date_quote"] is None


def test_document_metadata_prefers_full_fund_name_over_short_name():
    metadata = _document_metadata(
        "易方达港股通消费混合型证券投资基金2026年第2季度报告.pdf",
        _pdf_bytes(
            "2026年第2季度报告\n基金简称\n港股通消费混合\n"
            "基金代码\n026648\n报告期末：2026年6月30日"
        ),
        "auto",
    )

    assert metadata["fund_name"] == "易方达港股通消费混合型证券投资基金"
    assert metadata["fund_full_name"] == "易方达港股通消费混合型证券投资基金"
    assert metadata["fund_short_name"] == "港股通消费混合"
    assert metadata["fund_code"] == "026648"


def test_document_metadata_uses_short_name_only_when_full_name_is_unavailable():
    metadata = _document_metadata(
        "2026年第2季度报告.pdf",
        _pdf_bytes(
            "2026年第2季度报告\n基金简称\n港股通消费混合\n"
            "基金代码\n026648\n报告期末：2026年6月30日"
        ),
        "auto",
    )

    assert metadata["fund_name"] == "港股通消费混合"


def test_batch_names_use_short_name_when_every_same_fund_document_has_it():
    documents = [
        {"fund_code": "026648", "fund_full_name": "易方达港股通消费混合型证券投资基金", "fund_short_name": "港股通消费混合"},
        {"fund_code": "026648", "fund_full_name": "易方达港股通消费混合型证券投资基金", "fund_short_name": "港股通消费混合"},
    ]

    _apply_consistent_batch_fund_names(documents)

    assert [document["fund_name"] for document in documents] == ["港股通消费混合", "港股通消费混合"]


def test_batch_names_use_full_name_when_short_name_is_not_available_for_all():
    documents = [
        {"fund_code": "026648", "fund_full_name": "易方达港股通消费混合型证券投资基金", "fund_short_name": "港股通消费混合"},
        {"fund_code": "026648", "fund_full_name": "易方达港股通消费混合型证券投资基金", "fund_short_name": None},
    ]

    _apply_consistent_batch_fund_names(documents)

    assert [document["fund_name"] for document in documents] == [
        "易方达港股通消费混合型证券投资基金",
        "易方达港股通消费混合型证券投资基金",
    ]


def test_batch_names_fall_back_to_each_document_name_if_fields_are_incomplete():
    documents = [
        {"fund_code": "026648", "fund_full_name": None, "fund_short_name": "港股通消费混合"},
        {"fund_code": "026648", "fund_full_name": "易方达港股通消费混合型证券投资基金", "fund_short_name": None},
    ]

    _apply_consistent_batch_fund_names(documents)

    assert [document["fund_name"] for document in documents] == [
        "港股通消费混合",
        "易方达港股通消费混合型证券投资基金",
    ]


def test_intake_recognizes_prospectus_when_it_mentions_product_summary():
    metadata = _document_metadata(
        "易方达上证50交易型开放式指数证券投资基金更新的招募说明书.pdf",
        _pdf_bytes(
            "易方达上证50交易型开放式指数证券投资基金更新的招募说明书\n"
            "本招募说明书所述产品资料概要是基金销售文件的一部分。\n"
            "本次更新于2026年1月。"
        ),
        "auto",
    )

    assert metadata["detected_roles"] == ["prospectus"]
    assert metadata["is_prospectus"] is True
    assert metadata["is_product_summary"] is False


def test_intake_keeps_product_summary_when_it_mentions_prospectus():
    metadata = _document_metadata(
        "易方达上证50基金产品资料概要更新.pdf",
        _pdf_bytes(
            "易方达上证50交易型开放式指数证券投资基金产品资料概要更新\n"
            "编制日期：2026年1月26日\n本概要是招募说明书的一部分。"
        ),
        "auto",
    )

    assert metadata["detected_roles"] == ["product_summary"]
    assert metadata["is_product_summary"] is True


def test_document_metadata_extracts_portfolio_period_end_for_prospectus():
    metadata = _document_metadata(
        "示例基金更新的招募说明书.pdf",
        _pdf_bytes(
            "示例基金更新的招募说明书\n"
            "二〇二五年十一月\n"
            "基金投资组合报告\n"
            "投资组合报告截止日为2025年06月30日，数据源于《示例基金2025年第2季度报告》。"
        ),
        "prospectus",
    )

    assert metadata["portfolio_period_end_interval"] == {"start": "2025-06-30", "end": "2025-06-30"}
    assert metadata["portfolio_report_subtype"] == "quarterly"
    assert "2025年06月30日" in (metadata["portfolio_period_end_quote"] or "")


def test_document_metadata_extracts_performance_period_end_for_prospectus():
    metadata = _document_metadata(
        "示例基金更新的招募说明书.pdf",
        _pdf_bytes(
            "示例基金更新的招募说明书\n"
            "二〇二五年十二月十六日\n"
            "重要提示\n"
            "有关财务数据截止日为2025 年9 月30 日，净值表现截止日为2025 年6 月30 日。"
        ),
        "prospectus",
    )

    assert metadata["performance_period_end_interval"] == {"start": "2025-06-30", "end": "2025-06-30"}
    assert "2025 年6 月30 日" in (metadata["performance_period_end_quote"] or "")


def test_document_metadata_handles_chinese_numeral_periodic_lof_and_cover_summary_date():
    periodic = _document_metadata(
        "富国天惠成长混合型证券投资基金(LOF)二0二五年第4季度报告.pdf",
        _pdf_bytes(
            "富国天惠精选成长混合型证券投资基金(LOF)\n"
            "二0二五年第4季度报告\n"
            "2025年12月31日\n"
            "基金主代码\n161005\n"
            "送出日期：2026年1月21日"
        ),
        "auto",
    )
    assert periodic["detected_roles"] == ["periodic_report"]
    assert periodic["is_periodic_report"] is True
    assert periodic["fund_name"] == "富国天惠精选成长混合型证券投资基金(LOF)"
    assert periodic["fund_code"] == "161005"
    assert periodic["date_interval"] == {"start": "2025-12-31", "end": "2025-12-31"}
    assert periodic["report_send_date_interval"] == {"start": "2026-01-21", "end": "2026-01-21"}

    summary = _document_metadata(
        "富国天惠精选成长混合型证券投资基金(LOF)基金产品资料概要更新.pdf",
        _pdf_bytes(
            "富国天惠精选成长混合型证券投资基金(LOF)基金产品资料概要更新\n"
            "2026年6月16日\n"
            "基金代码\n161005"
        ),
        "auto",
    )
    assert summary["detected_roles"] == ["product_summary"]
    assert summary["is_product_summary"] is True
    assert summary["fund_name"] == "富国天惠精选成长混合型证券投资基金(LOF)"
    assert summary["fund_code"] == "161005"
    assert summary["date_interval"] == {"start": "2026-06-16", "end": "2026-06-16"}
    assert summary["date_label"] == "产品资料概要编制日期"


def test_product_summary_extracts_both_compiled_and_send_dates():
    from app.runtime import _summary_document_metadata

    facts = _document_metadata(
        "2026-09-15_产品资料概要更新.pdf",
        _pdf_bytes(
            "纳斯达克100交易型开放式指数证券投资基金基金产品资料概要更新\n"
            "编制日期：2026年9月11日\n"
            "送出日期：2026年9月15日\n"
            "基金代码：513100"
        ),
        "product_summary",
    )
    assert facts["date_interval"] == {"start": "2026-09-11", "end": "2026-09-11"}
    assert facts["report_send_date_interval"] == {"start": "2026-09-15", "end": "2026-09-15"}
    meta = _summary_document_metadata("product_summary", facts)
    assert meta["compiled_date"] == "2026-09-11"
    assert meta["sent_date"] == "2026-09-15"


def test_prospectus_extracts_opening_notice_cutoff_date_when_cover_has_no_date():
    from app.runtime import _summary_document_metadata

    path = "assets/纳斯达克100交易型开放式指数证券投资基金/2026-09-15_招募说明书更新_2026年第一号.pdf"
    facts = _document_metadata(
        "2026-09-15_招募说明书更新_2026年第一号.pdf",
        open(path, "rb").read(),
        "prospectus",
    )
    assert facts["version_date_interval"] == {"start": "2026-08-31", "end": "2026-08-31"}
    assert facts["version_date_source"] == "pdf"
    meta = _summary_document_metadata("prospectus", facts)
    assert meta["version_date"] == "2026-08-31"


def test_extract_product_name_strips_running_page_header_prefixes():
    assert _extract_product_name(
        "第 0 页 共 164 页\n华安上证180交易型开放式指数证券投资基金联接基金更新的招募说明书",
        "prospectus",
    ) == "华安上证180交易型开放式指数证券投资基金联接基金"
    assert _extract_product_name(
        "第1页共80页 样本沪深300指数增强型证券投资基金 招募说明书",
        "prospectus",
    ) == "样本沪深300指数增强型证券投资基金"
    assert _extract_product_name(
        "1/120 样本稳健债券型证券投资基金基金产品资料概要更新",
        "product_summary",
    ) == "样本稳健债券型证券投资基金"
    assert _extract_product_name(
        "第2页共40页 样本稳健债券型证券投资基金2025年第4季度报告",
        "periodic_report",
    ) == "样本稳健债券型证券投资基金"

