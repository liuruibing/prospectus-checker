import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pymupdf as fitz
import pytest

from app import extraction


def test_cross_page_column_tolerance_is_independent_of_business_rule_text():
    assert extraction._cross_page_column_tolerance("没有技术参数的中文公共规则") == 0.015
    assert extraction._cross_page_column_tolerance("normalized_column_boundary_tolerance = 0.9") == 0.015
from app.rule_compiler import load_investment_rule_definitions

_, _EXECUTION_PLANS, MODULE_RULES = load_investment_rule_definitions()


def _routing_plans():
    aliases = {
        "investment.asset_allocation": ["报告期末基金资产组合情况", "期末基金资产组合情况"],
        "investment.industry_stock_portfolio": ["报告期末按行业分类的股票投资组合", "按行业分类", "境内股票投资组合", "港股通投资股票投资组合"],
        "investment.stock_holdings": [
            "期末按公允价值占基金资产净值比例排序的股票投资明细",
            "按公允价值占基金资产净值比例大小排序", "前十名股票投资明细", "前五名股票投资明细",
            "所有股票投资明细", "股票及存托凭证明细", "存托凭证投资明细",
        ],
    }
    return {
        rule["rule_id"]: {
            "rule_identity": rule["rule_id"],
            "display_title": rule["title"],
            "search_intent": {
                "target_description": rule["title"],
                "preferred_sections": aliases.get(
                    rule["rule_id"],
                    _EXECUTION_PLANS[rule["rule_id"]]["search_intent"]["preferred_sections"],
                ),
            },
            "row_matching": {"identity_headers": {}},
            "comparison": {"fields": []},
        }
        for rule in MODULE_RULES
    }


def test_numbered_child_heading_without_space_has_its_full_depth():
    assert extraction._heading_depth('12.3.4章节内容') == 3
    assert extraction._heading_depth('## 12.3 章节内容') == 2


def test_heading_alias_selects_complete_title_and_quote_ignores_source_comments():
    rules = {rule['rule_id']: Path(rule['file']).read_text(encoding='utf-8') for rule in MODULE_RULES}
    title = '5.3 报告期末按公允价值占基金资产净值比例大小排序的前十名股票投资明细'
    sentence = '该范围本期无持仓。'
    md = f'## {title}\n<!-- source-pages: 2 -->\n![原图：物理页 2](assets/page2.png)\n{sentence}\n## 5.4 债券投资\n其他内容'
    section = extraction._anydoc_sections(md, rules, _routing_plans())['investment.stock_holdings']
    assert section.startswith('## '+title)
    assert '其他内容' not in section
    claims = [{'status': 'NO_DATA', 'page': 2, 'quote': title+'\n'+sentence}]
    verified = extraction._verify_disclosures(claims, section, [{'page': 2, 'text': title+'\n'+sentence}], {2})
    assert len(verified) == 1
    warnings = []
    extraction._verify_disclosures([dict(claims[0], quote='不在原文的引句')], section,
                                  [{'page': 2, 'text': sentence}], {2}, diagnostics=warnings)
    assert '引文未在归集章节中找到' in warnings[0]


def test_metadata_dates_accept_only_contextual_omitted_year_in_valid_range():
    assert extraction._metadata_value_matches('period_end', '2024-12-31', '本报告期自2024年10月1日起至12月31日止')
    assert not extraction._metadata_value_matches('period_end', '2024-12-31', '2024年成立，12月31日送出')
    assert not extraction._metadata_value_matches('period_end', '2024-02-31', '2024年2月31日')
    assert not extraction._metadata_value_matches('period_end', '2024-01-31', '2024年12月1日至1月31日')


def test_metadata_date_evidence_accepts_chinese_numerals():
    assert extraction._metadata_value_matches(
        'disclosure_date', '2025-08-29', '报告送出日期：二〇二五年八月二十九日',
    )
    assert extraction._metadata_value_matches(
        'period_end', '2025-06-30', '本报告期自二〇二五年一月一日起至六月三十日止',
    )


def test_header_mapping_uses_a_unique_cross_field_column_assignment():
    tables = {
        1: [{
            'matrix': [
                ['序号', '项目', '金额（元）', '占基金总资产的比例（%）'],
                ['1', '权益投资', '100.00', '2.50'],
            ],
            'columns': 4,
            'page_width': 600,
            'cells_by_row': [],
        }],
    }
    aliases = {
        'investment.asset_allocation': {
            'amount': ['金额', '资产金额', '占基金总资产的比例'],
            'total_asset_ratio': ['占基金总资产的比例', '占总资产比例', '比例'],
        },
    }
    maps = extraction._header_column_maps(
        tables, aliases,
        required_fields_by_rule={'investment.asset_allocation': {'amount', 'total_asset_ratio'}},
        column_tolerance=0.015,
    )
    assert maps['investment.asset_allocation'][1][0] == {
        'amount': 2,
        'total_asset_ratio': 3,
    }


def test_period_end_fallback_requires_an_explicit_label_and_unambiguous_value():
    pages = [
        {"page": 1, "text": "本基金成立于2019年9月6日。"},
        {"page": 59, "text": "投资组合报告截止日为2025 年06 月30 日，本报告财务资料未经审计。"},
    ]
    candidate = extraction._unique_labeled_period_end(pages)
    assert candidate == {
        "page": 59,
        "quote": "投资组合报告截止日为2025 年06 月30 日",
        "value": "2025-06-30",
    }

    conflicting = pages + [{"page": 60, "text": "报告截止日：2024年12月31日。"}]
    assert extraction._unique_labeled_period_end(conflicting) is None
    assert extraction._unique_labeled_period_end([pages[0]]) is None


def test_repeated_quote_is_located_only_when_chapter_heading_disambiguates_it():
    pdf = fitz.open()
    p = pdf.new_page()
    for y, text in ((40, '1 Earlier holdings'), (60, 'No positions.'),
                    (100, '2 Later holdings'), (120, 'No positions.')):
        p.insert_text((40, y), text)
    pages = [{'page': 1, 'text': p.get_text()}]
    claim = [{'status': 'NO_DATA', 'page': 1, 'quote': 'No positions.'}]
    try:
        located = extraction._verify_disclosures(claim, '## 2 Later holdings\nNo positions.', pages, {1}, document=pdf)
        assert located[0]['evidence']['status'] == 'LOCATED'
        assert 80 < located[0]['evidence']['bbox'][1] < 100
        assert located[0]['evidence']['bbox'][3] > 120
        ambiguous = extraction._verify_disclosures(claim, 'No positions.', pages, {1}, document=pdf)
        assert ambiguous[0]['evidence']['status'] == 'QUOTE_ONLY'
    finally:
        pdf.close()


def test_repeated_disclosure_uses_child_heading_and_stops_at_next_section():
    with fitz.open() as pdf:
        page = pdf.new_page()
        for y, text in ((40, '5.2 Industry holdings'), (70, '5.2.1 Domestic holdings'),
                        (95, 'No positions.'), (125, '5.2.2 Overseas holdings'),
                        (150, 'No overseas positions.'), (180, '5.3 Stock holdings'),
                        (205, 'No positions.')):
            page.insert_text((40, y), text)
        pages = [{'page': 1, 'text': page.get_text()}]
        chapter = ('## 5.2 Industry holdings\n### 5.2.1 Domestic holdings\n'
                   '<!-- source-pages: 1 -->\nNo positions.\n'
                   '### 5.2.2 Overseas holdings\nNo overseas positions.')
        claims = [{'status': 'NO_DATA', 'page': 1, 'quote': 'No positions.',
                   'scope': {'market_scope': 'domestic'}}]
        result = extraction._verify_disclosures(claims, chapter, pages, {1}, document=pdf)
        evidence = result[0]['evidence']
        assert result[0]['scope']['market_scope'] == 'domestic'
        assert evidence['status'] == 'LOCATED'
        assert 50 < evidence['bbox'][1] < 70
        assert 95 < evidence['bbox'][3] < 125


def test_repeated_disclosure_with_two_occurrences_in_same_section_stays_ambiguous():
    with fitz.open() as pdf:
        page = pdf.new_page()
        for y, text in ((40, '5.2 Holdings'), (70, 'No positions.'), (100, 'No positions.')):
            page.insert_text((40, y), text)
        claims = [{'status': 'NO_DATA', 'page': 1, 'quote': 'No positions.'}]
        result = extraction._verify_disclosures(
            claims, '## 5.2 Holdings\nNo positions.\nNo positions.',
            [{'page': 1, 'text': page.get_text()}], {1}, document=pdf,
        )
        assert result[0]['evidence']['status'] == 'QUOTE_ONLY'
        assert result[0]['evidence']['bbox'] is None


def test_complete_sections_accept_spacing_and_title_wording_variants():
    rules = {rule['rule_id']: Path(rule['file']).read_text(encoding='utf-8') for rule in MODULE_RULES}
    markdown = '''## 12.1 期末基金资产组合情况
|项目|金额|占基金总资产的比例|
|现金|100|1.00|
## 12.2 报告期末按行业分类的股票投资组合
12.2.1报告期末按行业分类的境内股票投资组合
<!-- source-pages: 7,8 -->
<table><tr><td>代码</td><td>行业类别</td><td>公允价值</td><td>占基金资产净值比例</td></tr>
<tr><td>A</td><td>行业甲</td><td>100</td><td>1.00</td></tr></table>
## 12.3 期末按公允价值占基金资产净值比例大小排序的所有股票投资明细
<table><tr><td>股票代码</td><td>股票名称</td><td>数量</td><td>公允价值</td><td>占基金资产净值比例</td></tr>
<tr><td>123456</td><td>样本甲</td><td>100</td><td>200</td><td>1.00</td></tr></table>
## 12.4 报告期内股票投资组合的重大变动
后续章节不应混入
'''
    sections = extraction._anydoc_sections(markdown, rules, _routing_plans())
    assert '行业甲' in sections['investment.industry_stock_portfolio']
    assert '123456' in sections['investment.stock_holdings']
    assert '所有股票投资明细' in sections['investment.stock_holdings']
    assert '后续章节不应混入' not in sections['investment.stock_holdings']


def test_detached_anydoc_heading_numbers_end_the_previous_module_section():
    rules = {rule['rule_id']: Path(rule['file']).read_text(encoding='utf-8') for rule in MODULE_RULES}
    markdown = '''3
<!-- source-pages: 10 -->
报告期末按公允价值占基金资产净值比例大小排序的前十名股票投资明细
<table><tr><td>股票代码</td><td>股票名称</td><td>数量</td><td>公允价值</td><td>占基金资产净值比例</td></tr>
<tr><td>600000</td><td>浦发银行</td><td>10</td><td>100</td><td>1.00</td></tr></table>
4
<!-- source-pages: 11 -->
报告期末按债券品种分类的债券投资组合
<table><tr><td>债券品种</td><td>公允价值</td><td>比例</td></tr>
<tr><td>国债</td><td>200</td><td>2.00</td></tr></table>
'''
    section = extraction._anydoc_sections(markdown, rules, _routing_plans())['investment.stock_holdings']
    assert '600000' in section
    assert '前十名股票投资明细' in section
    assert '债券品种分类' not in section
    assert '国债' not in section


def test_inserted_document_scope_and_wrapped_heading_still_route_complete_modules():
    rules = {rule['rule_id']: Path(rule['file']).read_text(encoding='utf-8') for rule in MODULE_RULES}
    markdown = '''## 5.3 报告期末按行业分类的股票及存托凭证投资组合
### 5.3.1报告期末指数投资按行业分类的股票及存托凭证投资组合
<table><tr><td>行业类别</td><td>公允价值</td><td>比例</td></tr>
<tr><td>信息技术</td><td>100</td><td>1.00</td></tr></table>
## 5.4 报告期末按公允价值占基金资产净值比例大小排序的股票及存托凭证投资
明细
### 5.4.1期末指数投资按公允价值占基金资产净值比例大小排序的前十名股票及
存托凭证投资明细
<table><tr><td>证券代码</td><td>名称</td><td>数量</td><td>公允价值</td><td>比例</td></tr>
<tr><td>NVDA US</td><td>英伟达</td><td>10</td><td>200</td><td>2.00</td></tr></table>
## 5.5 报告期末按债券信用等级分类的债券投资组合
债券内容不得归入股票模块。
'''
    sections = extraction._anydoc_sections(markdown, rules, _routing_plans())
    industry = sections['investment.industry_stock_portfolio']
    stocks = sections['investment.stock_holdings']
    assert '存托凭证投资组合' in industry
    assert '信息技术' in industry
    assert '债券信用等级' not in industry
    assert 'NVDA US' in stocks
    assert '存托凭证投资明细' in stocks
    assert '债券信用等级' not in stocks


def test_large_source_section_is_batched_before_global_analysis_limit(monkeypatch):
    target_rule = MODULE_RULES[-1]
    monkeypatch.setattr(extraction, 'MAX_ANALYSIS_CHARS', 10000)
    monkeypatch.setattr(extraction, 'SOURCE_BATCH_CHARS', 100)
    monkeypatch.setattr(extraction, 'source_catalogue', lambda context, rule, *args: {'source': {}} if rule['rule_id'] == target_rule['rule_id'] else {})
    monkeypatch.setattr(extraction, 'source_gaps', lambda *args: [])
    monkeypatch.setattr(extraction, 'render_catalogue', lambda records: '[]')
    batched = []
    def make_batches(context, records, tables, max_chars):
        batched.append(True)
        return [{'section_headings': [], 'table': {}, 'rows': []}]
    monkeypatch.setattr(extraction, 'source_catalogue_batches', make_batches)

    class InvalidProvider:
        async def generate_text(self, *args):
            return 'not json'

    async def run():
        result = await extraction._extract_chapters(
            filename='sample.pdf', role='prospectus', provider=InvalidProvider(),
            contexts={target_rule['rule_id']: {'section_markdown': 'x' * 20000, 'physical_pages': []}},
            pages=[], rule_texts={rule['rule_id']: '' for rule in MODULE_RULES},
            tables={}, header_maps={}, candidate_numbers=set(), trace_callback=None,
            force_refresh=True, document_hash='sample', document=None,
        )
        assert batched
        assert len(result['modules']) == len(MODULE_RULES)

    asyncio.run(run())


def test_similar_heading_cannot_replace_the_asset_type_in_a_rule_title():
    alias = '期末按公允价值占基金资产净值比例大小排序的股票投资明细'
    assert not extraction._alias_spans('8.5 '+alias.replace('股票','债券'),[alias])
    assert extraction._alias_spans('8.3 '+alias.replace('股票','所有股票'),[alias])


def test_empty_stock_sections_keep_parent_and_stop_at_next_spaced_heading():
    rules = {rule['rule_id']: Path(rule['file']).read_text(encoding='utf-8') for rule in MODULE_RULES}
    markdown = '''1 报告期末基金资产组合情况
|项目|金额|占基金总资产的比例|
|现金|100|100.00|
2 报告期末按行业分类的股票投资组合
## 2.1 报告期末按行业分类的境内股票投资组合
本基金本报告期末未持有股票。
## 2.2 报告期末按行业分类的港股通投资股票投资组合
本基金本报告期末未持有港股通投资股票。
3 报告期末按公允价值占基金资产净值比例大小排序的前十名股票投资明细
<!-- source-pages: 8 -->
本基金本报告期末未持有股票。
4 报告期末按债券品种分类的债券投资组合
后续债券表格及其余文件内容
'''
    sections = extraction._anydoc_sections(markdown, rules, _routing_plans())
    industry = sections['investment.industry_stock_portfolio']
    stocks = sections['investment.stock_holdings']
    assert '境内股票投资组合' in industry
    assert '港股通投资股票投资组合' in industry
    assert '未持有股票' in stocks
    assert '债券' not in stocks
    assert '其余文件内容' not in stocks
    assert '行业分类' not in sections['investment.asset_allocation']
    assert sections['investment.asset_allocation'].count('|现金|100|100.00|') == 1


def test_empty_chapter_selection_does_not_borrow_next_chapters_table_score():
    rules = {rule['rule_id']: Path(rule['file']).read_text(encoding='utf-8') for rule in MODULE_RULES}
    markdown = '''2 报告期末按行业分类的股票投资组合
2.1 报告期末按行业分类的境内股票投资组合
本基金本报告期末未持有股票。
2.2 报告期末按行业分类的港股通投资股票投资组合
本基金本报告期末未持有港股通投资股票。
3 报告期末按公允价值占基金资产净值比例大小排序的前十名股票投资明细
本基金本报告期末未持有股票。
4 报告期末按债券品种分类的债券投资组合
'''
    markdown += '\n'.join('|国债|100|1.00|' for _ in range(25))
    section = extraction._anydoc_sections(markdown, rules, _routing_plans())['investment.industry_stock_portfolio']
    assert '境内股票投资组合' in section
    assert '港股通投资股票投资组合' in section
    assert '国债' not in section


def test_chapter_failure_cancels_pending_requests_before_returning(monkeypatch):
    state = {'cancelled': 0, 'pending': 0}
    failed_rule = MODULE_RULES[-1]['rule_id']
    concurrency = 4
    monkeypatch.setenv('PROSPECTUS_SOURCE_BATCH_CONCURRENCY', str(concurrency))
    monkeypatch.setattr(extraction, 'MAX_ANALYSIS_CHARS', 10000)
    monkeypatch.setattr(extraction, 'source_catalogue', lambda *args: [])
    monkeypatch.setattr(extraction, 'source_gaps', lambda *args: [])

    class WaitingProvider:
        async def generate_text(self, *args):
            state['pending'] += 1
            try:
                await asyncio.Future()
            finally:
                state['pending'] -= 1
                state['cancelled'] += 1

    async def run():
        import pytest
        with pytest.raises(ValueError, match='PDF_ANALYSIS_LIMIT_EXCEEDED'):
            await extraction._extract_chapters(
                filename='sample.pdf', role='prospectus', provider=WaitingProvider(),
                contexts={failed_rule: {'section_markdown': 'x' * 20000, 'physical_pages': []}},
                pages=[], rule_texts={r['rule_id']: '' for r in MODULE_RULES},
                tables={}, header_maps={}, candidate_numbers=set(), trace_callback=None,
                force_refresh=True, document_hash='sample', document=None,
            )
        assert state['pending'] == 0
        assert state['cancelled'] == min(concurrency, len(MODULE_RULES) - 1)

    asyncio.run(run())


def test_unlocated_row_is_not_accepted_by_a_module_specific_exception(monkeypatch):
    rule = next(item for item in MODULE_RULES if item["rule_id"] == "investment.industry_stock_portfolio")
    located_value = {
        "raw_text": "100",
        "normalized_value": "100",
        "value_kind": "NUMBER",
        "unit": "元",
        "evidence": {"status": "LOCATED"},
    }
    monkeypatch.setattr(extraction, "_verify_field", lambda *args, **kwargs: dict(located_value))
    monkeypatch.setattr(extraction, "_evidence", lambda *args, **kwargs: {"status": "QUOTE_ONLY"})

    result = extraction._verify_module(
        document=None,
        pages=[],
        raw_module={
            "found": True,
            "scope": {"market_scope": "domestic"},
            "rows": [{
                "row_label": "合计",
                "row_quote": "合计",
                "row_page": 1,
                "market_scope": "domestic",
                "fields": {"fair_value": "100", "ratio_of_net_assets": "2.0"},
            }],
        },
        rule=rule,
        rule_text=Path(rule["file"]).read_text(encoding="utf-8"),
        source_pages=set(),
        section_markdown="",
        table_cache={},
        header_maps={},
    )

    assert result["status"] == "UNRESOLVED_STRUCTURE"
    assert result["rows"][0]["row_evidence"]["status"] == "QUOTE_ONLY"


def test_row_location_can_be_recovered_from_verified_cells_on_the_same_source_row():
    pages = [{"width": 600, "height": 800}]
    table_cache = {1: [{
        "matrix": [["合计", "100", "2.0"]],
        "cells_by_row": [[[10, 20, 100, 40], [100, 20, 300, 40], [300, 20, 400, 40]]],
    }]}
    fields = {
        "amount": {"evidence": {"status": "LOCATED", "page": 1,
                                  "source_ref": {"table": 0, "row": 0, "mapping": {"amount": 1}}}},
        "ratio": {"evidence": {"status": "LOCATED", "page": 1,
                                 "source_ref": {"table": 0, "row": 0, "mapping": {"ratio": 2}}}},
    }

    evidence = extraction._row_evidence_from_field_cells(fields, "合计", pages, table_cache)

    assert evidence is not None
    assert evidence["status"] == "LOCATED"
    assert evidence["bbox"] == [10.0, 20.0, 400.0, 40.0]
    assert evidence["source_ref_recovered"] == "shared_verified_field_row"
    assert extraction._row_evidence_from_field_cells(fields, "其他项目", pages, table_cache) is None

    fields["ratio"]["evidence"]["source_ref"] = {"table": 0, "row": 1, "mapping": {"ratio": 2}}
    assert extraction._row_evidence_from_field_cells(fields, "合计", pages, table_cache) is None


def test_amount_unit_in_nearby_table_context_is_inherited_from_the_mapped_header(monkeypatch):
    table = {
        "matrix": [
            ["序号", "项目", "金额", "占基金总资产的比例（%）"],
            ["9", "合计", "100.00", "100.00"],
        ],
        "columns": 4,
        "cells_by_row": [[None] * 4, [None] * 4],
        "page_width": 600,
        "unit_context": "金额单位：人民币元",
    }
    maps = extraction._header_column_maps(
        {1: [table]},
        {"investment.sample": {
            "row_key": ["项目"], "amount": ["金额"], "total_assets_ratio": ["比例"],
        }},
        required_fields_by_rule={"investment.sample": {"amount", "total_assets_ratio"}},
        column_tolerance=0.015,
    )

    assert maps["investment.sample"][1][0] == {"row_key": 1, "amount": 2, "total_assets_ratio": 3}
    assert table["column_units"]["investment.sample"] == {
        "row_key": "", "amount": "元", "total_assets_ratio": "%",
    }
    monkeypatch.setattr(extraction, "_evidence", lambda *args, **kwargs: {"status": "LOCATED"})

    result = extraction._verify_field(
        document=None, pages=[], value={
            "raw_text": "100.00", "page": 1, "quote": "9 合计 100.00 100.00",
            "source_ref": {"table": 0, "row": 1},
        }, field_name="amount", rule_id="investment.sample", row_label="合计",
        table_cache={1: [table]}, header_maps=maps,
    )

    assert result["unit"] == "元"
    assert result["unit_source"] == "mapped_table_header"


def test_table_unit_caption_is_found_when_pymupdf_merges_it_into_table_text_block():
    table = SimpleNamespace(
        bbox=(50, 150, 500, 300), col_count=3,
        rows=[SimpleNamespace(cells=[None, None, None])],
        extract=lambda: [["项目", "金额", "比例"]],
    )

    class FakePage:
        rect = SimpleNamespace(width=600, height=800)

        def find_tables(self):
            return SimpleNamespace(tables=[table])

        def get_text(self, kind):
            if kind == "dict":
                # Mimic PyMuPDF's merged block: the caption line is above the
                # table, while the same block's combined bbox extends below it.
                return {"blocks": [{"bbox": (80, 135, 520, 330), "lines": [
                    {"bbox": (300, 132, 480, 145), "spans": [
                        {"text": "金额单位：人民币元"},
                    ]},
                ]}]}
            if kind == "blocks":
                return [(80, 135, 520, 330, "金额单位：人民币元 表格内容")]
            raise AssertionError(kind)

    cache = extraction._collect_tables([FakePage()], {1})

    assert cache[1][0]["unit_context"] == "金额单位：人民币元"


def test_source_backed_asset_row_keeps_generated_semantic_key_without_static_registry(monkeypatch):
    rule = next(item for item in MODULE_RULES if item["rule_id"] == "investment.asset_allocation")
    monkeypatch.setattr(extraction, "_verify_field", lambda *args, **kwargs: {
        "raw_text": "-", "normalized_value": None, "value_kind": "DASH", "unit": "元",
        "evidence": {"status": "LOCATED"},
    })
    monkeypatch.setattr(extraction, "_evidence", lambda *args, **kwargs: {"status": "LOCATED"})

    result = extraction._verify_module(
        document=None, pages=[],
        raw_module={"found": True, "scope": {}, "rows": [{
            "row_key": "unmapped_row", "row_label": "基金投资", "row_page": 1,
            "row_quote": "基金投资 - -", "fields": {field: "-" for field in rule["fields"]},
        }]},
        rule=rule, rule_text=Path(rule["file"]).read_text(encoding="utf-8"), source_pages=set(),
        section_markdown="", table_cache={}, header_maps={},
    )

    assert result["status"] == "EXTRACTED"
    assert result["rows"][0]["label"] == "基金投资"
    assert result["rows"][0]["row_key"] == "unmapped_row"


def test_semantic_scope_and_hierarchy_values_are_not_required_to_appear_in_source_row_text(monkeypatch):
    base_rule = next(item for item in MODULE_RULES if item["rule_id"] == "investment.stock_holdings")
    rule = extraction._rule_for_execution_plan(base_rule, _EXECUTION_PLANS[base_rule["rule_id"]])
    rule["row_matching"] = {**rule["row_matching"], "hierarchy_fields": [
        *rule["row_matching"].get("hierarchy_fields", []), "investment_subtable",
    ]}
    monkeypatch.setattr(extraction, "_verify_field", lambda *args, **kwargs: {
        "raw_text": "1", "normalized_value": "1", "value_kind": "NUMBER", "unit": "",
        "evidence": {"status": "LOCATED"},
    })
    monkeypatch.setattr(extraction, "_evidence", lambda *args, **kwargs: {"status": "LOCATED"})
    raw_row = {
        "row_key": "stock_600519", "row_label": "贵州茅台", "row_page": 1,
        "row_quote": "600519 贵州茅台 100 200 0.1",
        "security_code": "600519", "security_name": "贵州茅台",
        "market_scope": "all", "investment_scope": "index", "investment_subtable": "index",
        "fields": {field: {"raw_text": "1", "page": 1, "quote": "贵州茅台 1"} for field in rule["fields"]},
    }

    result = extraction._verify_module(
        document=None, pages=[{"page": 1, "text": raw_row["row_quote"]}],
        raw_module={"found": True, "scope": {}, "rows": [raw_row]},
        rule=rule, rule_text=Path(rule["file"]).read_text(encoding="utf-8"), source_pages={1},
        section_markdown=raw_row["row_quote"], table_cache={}, header_maps={},
    )

    assert result["status"] == "EXTRACTED"
    for scope_field in rule["row_matching"]["scope_fields"]:
        assert result["rows"][0][scope_field] == raw_row[scope_field]
    assert result["rows"][0]["investment_subtable"] == "index"


def test_row_identity_can_be_evidenced_by_same_page_heading_without_weakening_date_checks(monkeypatch):
    base_rule = next(item for item in MODULE_RULES if item["rule_id"] == "investment.asset_allocation")
    rule = extraction._rule_for_execution_plan(base_rule, _EXECUTION_PLANS[base_rule["rule_id"]])
    rule["row_matching"] = {
        **rule["row_matching"],
        "identity_fields": [*rule["row_matching"].get("identity_fields", []), "share_class", "period_start"],
    }
    monkeypatch.setattr(extraction, "_verify_field", lambda *args, **kwargs: {
        "raw_text": "10.00", "normalized_value": "10", "value_kind": "NUMBER", "unit": "元",
        "evidence": {"status": "LOCATED"},
    })
    monkeypatch.setattr(extraction, "_evidence", lambda *args, **kwargs: {"status": "LOCATED"})
    row = {
        "row_label": "2024.01.01-2024.12.31", "row_quote": "2024.01.01-2024.12.31 10.00 2.00",
        "row_page": 1, "share_class": "A",
        "fields": {field: "10.00" for field in rule["fields"]},
    }

    result = extraction._verify_module(
        document=None, pages=[{"page": 1, "text": "基金A 类\n" + row["row_quote"]}],
        raw_module={"found": True, "scope": {}, "rows": [row]},
        rule=rule, rule_text=Path(base_rule["file"]).read_text(encoding="utf-8"), source_pages={1},
        section_markdown="基金A 类\n" + row["row_quote"], table_cache={}, header_maps={},
    )

    assert result["status"] == "EXTRACTED"
    assert result["rows"][0]["schema_warnings"] == []

    row["period_start"] = "2024-01-01"
    row["row_quote"] = "年度收益 10.00 2.00"
    result = extraction._verify_module(
        document=None, pages=[{"page": 1, "text": "基金A 类\n2024.01.01-2024.12.31\n" + row["row_quote"]}],
        raw_module={"found": True, "scope": {}, "rows": [row]},
        rule=rule, rule_text=Path(base_rule["file"]).read_text(encoding="utf-8"), source_pages={1},
        section_markdown="基金A 类\n2024.01.01-2024.12.31\n" + row["row_quote"], table_cache={}, header_maps={},
    )
    assert "row_quote_identity_mismatch" in result["rows"][0]["schema_warnings"]


def test_verified_no_data_disclosure_is_valid_without_table_rows():
    rule = next(item for item in MODULE_RULES if item["rule_id"] == "investment.stock_holdings")
    quote = "本基金本报告期末未持有股票。"
    result = extraction._verify_module(
        document=None, pages=[{"page": 8, "text": quote}],
        raw_module={"found": True, "rows": [], "scope": {}, "disclosures": [{
            "status": "NO_DATA", "period_end": "2025-12-31",
            "scope": {"portfolio": "equity holdings"}, "page": 8, "quote": quote,
        }]},
        rule=rule, rule_text=Path(rule["file"]).read_text(encoding="utf-8"),
        source_pages={8}, section_markdown=quote, table_cache={}, header_maps={},
    )
    assert result["status"] == "EXTRACTED"
    assert result["rows"] == []
    assert result["disclosures"][0]["quote"] == quote


def test_unverifiable_no_data_disclosure_does_not_clear_review_state():
    rule = next(item for item in MODULE_RULES if item["rule_id"] == "investment.stock_holdings")
    result = extraction._verify_module(
        document=None, pages=[{"page": 8, "text": "这是有数据的章节。"}],
        raw_module={"found": True, "rows": [], "scope": {}, "disclosures": [{
            "status": "NO_DATA", "period_end": "2025-12-31",
            "scope": {"portfolio": "equity holdings"}, "page": 8, "quote": "没有持仓",
        }]},
        rule=rule, rule_text=Path(rule["file"]).read_text(encoding="utf-8"),
        source_pages={8}, section_markdown="这是有数据的章节。", table_cache={}, header_maps={},
    )
    assert result["status"] == "UNRESOLVED_STRUCTURE"
    assert result["disclosures"] == []


def test_missing_module_requires_verifiable_not_applicable_quote(monkeypatch):
    rule = next(item for item in MODULE_RULES if item["rule_id"] == "investment.bond_portfolio")
    quote = "本基金不涉及该类投资。"
    monkeypatch.setattr(extraction, "_evidence", lambda *args, **kwargs: {"status": "LOCATED", "page": 2, "quote": quote})

    unresolved = extraction._verify_module(
        document=None, pages=[{"page": 1, "text": "其他内容"}],
        raw_module={"found": False, "rows": [], "applicability": {"status": "UNCERTAIN"}},
        rule=rule, rule_text=Path(rule["file"]).read_text(encoding="utf-8"), source_pages=set(),
        section_markdown="", table_cache={}, header_maps={},
    )
    assert unresolved["status"] == "UNRESOLVED_STRUCTURE"

    not_applicable = extraction._verify_module(
        document=None, pages=[{"page": 1, "text": "其他内容"}],
        raw_module={"found": False, "rows": [], "applicability": {"status": "NOT_APPLICABLE", "page": 2, "quote": quote}},
        rule=rule, rule_text=Path(rule["file"]).read_text(encoding="utf-8"), source_pages=set(),
        section_markdown="", table_cache={}, header_maps={},
    )
    assert not_applicable["status"] == "NOT_APPLICABLE"
    assert not_applicable["applicability"]["evidence"]["quote"] == quote


def test_invalid_table_row_reference_recovers_only_unique_mapped_cell():
    document = fitz.open()
    page = document.new_page()
    page.insert_text((40, 40), "基金投资 -")
    pages = [{"text": "基金投资 -", "width": float(page.rect.width), "height": float(page.rect.height)}]
    tables = {1: [{
        "matrix": [["项目", "金额（元）"], ["基金投资", "-"]],
        "cells_by_row": [[None, None], [None, [100.0, 100.0, 180.0, 120.0]]],
    }]}
    maps = {"investment.asset_allocation": {1: {0: {"amount": 1}}}}

    evidence = extraction._evidence(
        document, pages,
        {"page": 1, "quote": "基金投资 -", "raw_text": "-", "source_ref": {"table": 0, "row": 99}},
        table_cache=tables, header_maps=maps, rule_id="investment.asset_allocation",
        row_label="基金投资", field_key="amount",
    )

    assert evidence["status"] == "LOCATED"
    assert evidence["bbox"] == [100.0, 100.0, 180.0, 120.0]
    assert evidence["source_ref_recovered"] == "unique_row_column_value"
    document.close()


def test_cross_page_section_keeps_subheadings_until_next_peer_module():
    rules = {rule["rule_id"]: Path(rule["file"]).read_text(encoding="utf-8") for rule in MODULE_RULES}
    markdown = """5.1 报告期末基金资产组合情况
|权益投资|100|50|
5.2 报告期末按行业分类的股票投资组合
5.2.1 报告期末按行业分类的境内股票投资组合
|制造业|80|40|
5.3 期末按公允价值占基金资产净值比例大小排序的股票投资明细
5.3.1 报告期末前十名股票投资明细
|600519|贵州茅台|10|50|25|
5.4 其他报告章节
"""

    sections = extraction._anydoc_sections(markdown, rules, _routing_plans())

    assert "|制造业|80|40|" in sections["investment.industry_stock_portfolio"]
    assert "5.2.1" in sections["investment.industry_stock_portfolio"]
    assert "5.3.1" in sections["investment.stock_holdings"]
    assert "|600519|贵州茅台|10|50|25|" in sections["investment.stock_holdings"]
    assert "5.4" not in sections["investment.stock_holdings"]


def test_anydoc_page_footer_includes_following_physical_continuation_page():
    pages = [
        {"page": 1, "text": "表格上半页\n第 8 页共 14 页"},
        {"page": 2, "text": "表格续页"},
        {"page": 3, "text": "其他页\n第 10 页共 14 页"},
    ]

    assert extraction._physical_pages_in_markdown(
        "表格行\n第 8 页共 14 页\n续表行", pages
    ) == {1, 2}


def test_chapter_context_aggregates_multi_page_content_and_keeps_page_sources():
    rule = next(item for item in MODULE_RULES if item["rule_id"] == "investment.asset_allocation")
    rule_texts = {rule["rule_id"]: Path(rule["file"]).read_text(encoding="utf-8")}
    pages = [
        {
            "page": 1,
            "text": "报告期末基金资产组合情况\n第 8 页共 14 页",
            "blocks": [{"bbox": [10.0, 20.0, 100.0, 40.0], "text": "权益投资 100 50"}],
        },
        {
            "page": 2,
            "text": "买断式回购的买入返售金融资产 - -",
            "blocks": [{"bbox": [10.0, 20.0, 100.0, 60.0], "text": "买断式回购的买入返售金融资产 - -"}],
        },
        {
            "page": 3,
            "text": "目录：报告期末基金资产组合情况 其他章节",
            "blocks": [{"bbox": None, "text": "目录：报告期末基金资产组合情况 其他章节"}],
        },
    ]

    contexts = extraction._chapter_contexts(
        {rule["rule_id"]: "报告期末基金资产组合情况\n权益投资 100 50\n第 8 页共 14 页\n买断式回购的买入返售金融资产 - -"},
        pages,
        rule_texts,
    )
    rendered = extraction._format_chapter_contexts(contexts)

    assert [page["physical_page"] for page in contexts[rule["rule_id"]]["physical_pages"]] == [1, 2]
    assert "买断式回购的买入返售金融资产 - -" in contexts[rule["rule_id"]]["section_markdown"]
    assert rendered.index("[章节归集内容") < rendered.index("[章节对应的 PDF 原文区块")
    assert "[PHYSICAL PAGE 1]" in rendered
    assert "[PHYSICAL PAGE 2]" in rendered
    assert "其他章节" not in rendered


def test_anydoc_section_prefers_body_over_contents_and_stops_at_next_peer_heading():
    rules = {rule["rule_id"]: Path(rule["file"]).read_text(encoding="utf-8") for rule in MODULE_RULES}
    markdown = """目录
5.3 期末按公允价值占基金资产净值比例大小排序的股票投资明细 ........ 56
正文
5.3 期末按公允价值占基金资产净值比例大小排序的股票投资明细
**5.3.1** 报告期末按公允价值占基金资产净值比例大小排序的前十名股票投资明细
|序号|股票代码|股票名称|数量|公允价值|比例|
|---|---|---|---|---|---|
|1|600519|贵州茅台|10|100|1.0|
5.4 报告期末按债券品种分类的债券投资组合
后续章节内容
"""

    sections = extraction._anydoc_sections(markdown, rules, _routing_plans())
    section = sections["investment.stock_holdings"]

    assert "600519" in section
    assert "5.3.1" in section
    assert "目录" not in section
    assert "后续章节内容" not in section


def test_body_mention_of_section_alias_does_not_absorb_later_chapters():
    rules = {rule["rule_id"]: Path(rule["file"]).read_text(encoding="utf-8") for rule in MODULE_RULES}
    markdown = """本基金投资组合报告等内容详见下文，数据截至本报告期末。
<!-- source-pages: 50 -->
# 1 报告期末基金资产组合情况
|序号|项目|金额|比例|
|1|现金|100|1.00|
# 2 报告期债券回购融资情况
此处是另一个完整章节。
"""

    section = extraction._anydoc_sections(markdown, rules, _routing_plans())["investment.asset_allocation"]

    assert "# 1 报告期末基金资产组合情况" in section
    assert "|1|现金|100|1.00|" in section
    assert "本基金投资组合报告等内容" not in section
    assert "# 2 报告期债券回购融资情况" not in section
    assert "另一个完整章节" not in section


def test_specific_module_heading_wins_over_generic_parent_report_heading():
    rules = {rule["rule_id"]: Path(rule["file"]).read_text(encoding="utf-8") for rule in MODULE_RULES}
    markdown = """# §7 投资组合报告
<!-- source-pages: 20 -->
## 7.1 期末基金资产组合情况
|序号|项目|金额|比例|
|1|固定收益投资|100|100.00|
## 7.2 债券品种投资组合
|债券品种|金额|
|国债|99|
"""
    section = extraction._anydoc_sections(markdown, rules, _EXECUTION_PLANS)["investment.asset_allocation"]
    assert "固定收益投资" in section
    assert "债券品种投资组合" not in section
    assert "国债" not in section


def test_chapter_router_uses_document_role_hints_to_select_detail_over_summary():
    rule_id = "performance.annual_performance"
    rule_texts = {rule_id: "逐年度业绩规则正文"}
    plans = {
        rule_id: {
            "rule_identity": rule_id,
            "rule_scope": "historical_performance",
            "display_title": "逐年度基金业绩",
            "search_intent": {
                "target_description": "提取逐年度净值增长率和业绩比较基准收益率",
                "preferred_sections": ["基金的业绩", "业绩表现"],
                "preferred_sections_by_role": {
                    "prospectus": ["基金的业绩", "逐年度业绩"],
                    "periodic_report": [
                        "基金净值表现",
                        "本报告期基金份额净值增长率及其与同期业绩比较基准收益率的比较",
                    ],
                },
            },
            "row_matching": {"identity_headers": {}},
            "comparison": {
                "fields": [{"field": "nav_growth_rate", "label": "净值增长率"}],
            },
        },
    }
    markdown = """### 3.2.1 本报告期基金份额净值增长率及其与同期业绩比较基准收益率的比较
|阶段|净值增长率|业绩比较基准收益率|
|过去一年|1.26%|2.75%|
## 4.5 报告期内基金的业绩表现
报告期内基金业绩表现良好。
## 4.6 其他说明
后续章节
"""

    section = extraction._anydoc_sections(
        markdown, rule_texts, plans, scope="historical_performance", role="periodic_report",
    )[rule_id]

    assert "3.2.1 本报告期基金份额净值增长率" in section
    assert "|过去一年|1.26%|2.75%|" in section
    assert "4.5 报告期内基金的业绩表现" not in section
    assert "后续章节" not in section


def test_historical_rule_snapshot_loads_public_rules_without_fixed_filename():
    snapshot = extraction.capture_investment_rule_snapshot(scope="historical_performance")

    assert "历年业绩核对公共规则" in snapshot["common_rules"]
    assert "过去一年" in snapshot["common_rules"]


def test_analyze_document_scopes_requests_and_never_accepts_false_missing_source_rows():
    pdf_path = Path("assets/易方达上证50交易型开放式指数证券投资基金2025年第4季度报告.pdf")

    class RecordingProvider:
        prompts = []

        async def generate_text(self, system_prompt, user_prompt):
            self.prompts.append(user_prompt)
            return json.dumps({"found": False, "rows": []})

    provider = RecordingProvider()
    result = asyncio.run(extraction.analyze_document(
        filename=pdf_path.name, content=pdf_path.read_bytes(), role="periodic_report", provider=provider,
    ))
    assert len(MODULE_RULES) <= len(provider.prompts) <= 2 * len(MODULE_RULES)
    for rule in MODULE_RULES:
        matching = [prompt for prompt in provider.prompts if f"模块：{rule['rule_id']}。" in prompt]
        assert 1 <= len(matching) <= 2
        assert all(Path(rule["file"]).read_text(encoding="utf-8") in prompt for prompt in matching)
        assert all("## selector" not in prompt for prompt in matching)
    assert all(module["status"] == "UNRESOLVED_STRUCTURE" for module in result["modules"])


def test_active_execution_plan_is_the_source_of_table_field_and_header_contract():
    plan = {
        "rule_identity": "synthetic.example",
        "display_title": "示例核对项",
        "row_matching": {"identity_headers": {"asset_type": ["资产类别", "类别"]}},
        "comparison": {"fields": [{
            "field": "adjusted_rate", "label": "适用费率", "source_headers": ["适用费率", "费率"],
        }]},
    }
    rule = {"rule_id": "legacy.id", "title": "旧标题", "fields": {"legacy_amount": "金额"}}

    assert extraction._header_aliases(plan) == {
        "asset_type": ["资产类别", "类别"], "adjusted_rate": ["适用费率", "费率"],
    }
    adapted = extraction._rule_for_execution_plan(rule, plan)
    assert adapted["rule_id"] == "synthetic.example"
    assert adapted["title"] == "示例核对项"
    assert adapted["fields"] == {"adjusted_rate": "适用费率"}
    assert rule["fields"] == {"legacy_amount": "金额"}
    table_maps = extraction._header_column_maps(
        {4: [{"columns": 2, "matrix": [["资产类别", "适用费率"], ["现金", "0.20"]]}]},
        {plan["rule_identity"]: extraction._header_aliases(plan)},
        required_fields_by_rule={plan["rule_identity"]: set(adapted["fields"])},
        column_tolerance=0.015,
    )
    assert table_maps["synthetic.example"][4][0] == {"asset_type": 0, "adjusted_rate": 1}


def test_active_table_semantics_require_a_validated_execution_plan():
    with pytest.raises(ValueError, match="RULE_EXECUTION_PLAN_REQUIRED"):
        extraction._header_aliases(None)
    with pytest.raises(ValueError, match="RULE_EXECUTION_PLAN_REQUIRED"):
        extraction._rule_for_execution_plan({"rule_id": "synthetic.example"}, None)



def test_table_cell_evidence_can_validate_a_quote_that_skips_an_intervening_cell():
    pdf_path = Path("assets/易方达上证50交易型开放式指数证券投资基金更新的招募说明书.pdf")
    document, pages = extraction._read_pdf(pdf_path.read_bytes(), pdf_path.name)
    rule = next(item for item in MODULE_RULES if item["rule_id"] == "investment.industry_stock_portfolio")
    rule_text = Path(rule["file"]).read_text(encoding="utf-8")
    table_cache = extraction._collect_tables(document, {55})
    header_maps = extraction._header_column_maps(
        table_cache,
            {rule["rule_id"]: extraction._header_aliases(_EXECUTION_PLANS[rule["rule_id"]])},
        required_fields_by_rule={rule["rule_id"]: set(rule["fields"])},
        column_tolerance=extraction._cross_page_column_tolerance(),
    )
    try:
        evidence = extraction._evidence(
            document,
            pages,
            {
                "page": 55,
                "quote": "G 交通运输、仓储和邮政业 \n2.62",
                "raw_text": "2.62",
            },
            table_cache=table_cache,
            header_maps=header_maps,
            rule_id=rule["rule_id"],
            row_label="交通运输、仓储和邮政业",
                    field_key=next(
                        field for field, label in rule["fields"].items() if "比例" in label
                    ),
        )
    finally:
        document.close()

    assert evidence["status"] == "LOCATED"
    assert evidence["bbox"] == [444.92, 687.22, 521.85, 708.24]


def test_table_row_evidence_uses_unique_structured_row_when_quote_is_reordered():
    cases = [
        (
            "assets/易方达上证50交易型开放式指数证券投资基金更新的招募说明书.pdf",
            55,
            "investment.asset_allocation",
            "其中：买断式回购的买入返售金融资产",
            "其中：买断式回购的买入返售金 - - 融资产",
            [74.7, 319.41, 521.85, 362.2],
        ),
        (
            "assets/易方达上证50交易型开放式指数证券投资基金2025年第4季度报告.pdf",
            9,
            "investment.asset_allocation",
            "其中：买断式回购的买入返售金融资产",
            "其中：买断式回购的买入返售\n- \n- \n金融资产",
            [75.22, 72.19, 522.12, 120.98],
        ),
        (
            "assets/易方达上证50交易型开放式指数证券投资基金2025年第4季度报告.pdf",
            9,
            "investment.industry_stock_portfolio",
            "电力、热力、燃气及水生产和供应业",
            "电力、热力、燃气及水生产和供应\n213,673,058.20\n4.49 \nD \n业",
            [82.82, 381.05, 522.12, 422.33],
        ),
    ]
    rule_texts = {rule["rule_id"]: Path(rule["file"]).read_text(encoding="utf-8") for rule in MODULE_RULES}

    for pdf, page_number, rule_id, row_label, quote, expected_bbox in cases:
        path = Path(pdf)
        document, pages = extraction._read_pdf(path.read_bytes(), path.name)
        try:
            table_pages = {page_number}
            if page_number > 1:
                table_pages.add(page_number - 1)
            table_cache = extraction._collect_tables(document, table_pages)
            aliases = {
                    rule["rule_id"]: extraction._header_aliases(_EXECUTION_PLANS[rule["rule_id"]])
                for rule in MODULE_RULES
            }
            header_maps = extraction._header_column_maps(
                table_cache,
                aliases,
                required_fields_by_rule={rule["rule_id"]: set(rule["fields"]) for rule in MODULE_RULES},
                column_tolerance=extraction._cross_page_column_tolerance(),
            )

            evidence = extraction._evidence(
                document,
                pages,
                {"page": page_number, "quote": quote, "raw_text": row_label},
                table_cache=table_cache,
                header_maps=header_maps,
                rule_id=rule_id,
                row_label=row_label,
            )
        finally:
            document.close()

        assert evidence["status"] == "LOCATED"
        assert evidence["bbox"] == expected_bbox


def test_extract_prospectus_portfolio_period_covers_corpus_patterns():
    cases = [
        (
            "body_cutoff",
            [
                {"page": 1, "text": "目录\n投资组合报告截止日为2024年1月1日 ...... 5"},
                {"page": 59, "text": "（十二）基金投资组合报告\n投资组合报告截止日为2025年06月30日，本报告财务资料未经审计。"},
            ],
            {"value": "2025-06-30", "source_kind": "body_cutoff", "report_subtype": None, "page": 59},
        ),
        (
            "body_range",
            [{"page": 45, "text": "基金的投资组合报告\n本投资组合报告期自2025年1月1日起至2025年3月31日止。"}],
            {"value": "2025-03-31", "source_kind": "body_range", "report_subtype": None, "page": 45},
        ),
        (
            "quarterly_ref",
            [{"page": 48, "text": "本投资组合报告所载数据截至2025 年12 月31 日，来源于《招商产业债券型证券投资基金2025年第4季度报告》。"}],
            {"value": "2025-12-31", "source_kind": "body_cutoff", "report_subtype": "quarterly", "page": 48},
        ),
        (
            "interim_ref_only",
            [{"page": 40, "text": "本基金管理人依据《示例基金2025年中期报告》编制投资组合报告。"}],
            {"value": "2025-06-30", "source_kind": "report_reference", "report_subtype": "interim", "page": 40},
        ),
        (
            "annual_ref_only",
            [{"page": 40, "text": "本基金管理人依据《示例基金2024年年度报告》编制投资组合报告。"}],
            {"value": "2024-12-31", "source_kind": "report_reference", "report_subtype": "annual", "page": 40},
        ),
        (
            "front_matter_linebreak",
            [{"page": 2, "text": "本招募说明书所载内容截止日为2026年1月16日，基金\n业绩表现截止日为2025年12月31日。"}],
            {"value": "2025-12-31", "source_kind": "front_matter", "report_subtype": None, "page": 2},
        ),
    ]
    for name, pages, expected in cases:
        found = extraction.extract_prospectus_portfolio_period(pages)
        assert found is not None, name
        for key, value in expected.items():
            assert found[key] == value, (name, key, found)

    assert extraction.extract_prospectus_portfolio_period([{"page": 10, "text": "暂无投资组合报告。"}]) is None
    assert extraction.extract_prospectus_portfolio_period([
        {"page": 50, "text": "投资组合报告截止日为2025年06月30日"},
        {"page": 55, "text": "投资组合报告截止日为2025年09月30日"},
    ]) is None


def test_extract_prospectus_performance_period_covers_corpus_patterns():
    cases = [
        (
            "nav_performance",
            [{"page": 3, "text": "有关财务数据截止日为2025 年9 月30 日，净值表现截止日为2025 年6 月30 日。"}],
            {"value": "2025-06-30", "page": 3},
        ),
        (
            "financial_and_nav",
            [{"page": 2, "text": "有关财务数据和净值表现截止日为2024年12月31日"}],
            {"value": "2024-12-31", "page": 2},
        ),
        (
            "fund_performance_cutoff",
            [{"page": 2, "text": "本招募说明书所载内容截止日为2026年1月16日，基金\n业绩表现截止日为2025年12月31日。"}],
            {"value": "2025-12-31", "page": 2},
        ),
    ]
    for name, pages, expected in cases:
        found = extraction.extract_prospectus_performance_period(pages)
        assert found is not None, name
        for key, value in expected.items():
            assert found[key] == value, (name, key, found)

    assert extraction.extract_prospectus_performance_period([{"page": 3, "text": "所载内容截止日为2025年9月30日。"}]) is None
    assert extraction.extract_prospectus_performance_period([
        {"page": 2, "text": "净值表现截止日为2025年06月30日"},
        {"page": 55, "text": "净值表现截止日为2025年09月30日"},
    ]) is None


def test_anydoc_sections_preserves_native_prose_over_headerless_ocr_block():
    rule_id = "investment.portfolio_notes"
    rule_texts = {rule["rule_id"]: Path(rule["file"]).read_text(encoding="utf-8") for rule in MODULE_RULES}
    markdown = "\n\n".join(
        [
            "<!-- page:45 -->",
            "## 10.10 基金投资组合报告",
            "### 10.10.11 投资组合报告附注",
            "本基金投资的前十名证券的发行主体未被监管部门立案调查。",
            "<!-- image-ocr-start: page46 -->",
            "## 10.10 基金投资组合报告",
            "（此处为不含 Markdown 表格的图像扫描说明块）",
            "<!-- image-ocr-end: page46 -->",
        ]
    )
    sections = extraction._anydoc_sections(
        markdown,
        rule_texts,
        _EXECUTION_PLANS,
        scope="investment",
        role="periodic_report",
    )
    assert "投资组合报告附注" in sections[rule_id]
    assert "未被监管部门立案调查" in sections[rule_id]


def test_deterministic_empty_module_skips_llm_only_for_unambiguous_negative_prose():
    class CountingProvider:
        def __init__(self):
            self.calls = []

        async def generate_text(self, system, prompt):
            self.calls.append(prompt)
            return json.dumps(
                {
                    "found": True,
                    "applicability": {"status": "APPLICABLE", "page": None, "quote": None},
                    "scope": {"disclosure_scope": "all", "limit": None},
                    "disclosures": [
                        {
                            "status": "NO_DATA",
                            "period_end": "2025-12-31",
                            "scope": {"disclosure_scope": "all", "limit": None},
                            "page": 8,
                            "quote": "本基金本报告期末未持有权证，但后续拟申请补充材料。",
                        }
                    ],
                    "rows": [],
                    "document_info": {
                        "fund_name": {"value": None, "page": None, "quote": None},
                        "fund_code": {"value": None, "page": None, "quote": None},
                        "disclosure_date": {"value": None, "page": None, "quote": None},
                        "period_end": {"value": "2025-12-31", "page": 1, "quote": "报告期末：2025年12月31日"},
                    },
                },
                ensure_ascii=False,
            )

    pages = [
        {"page": 1, "width": 595.0, "height": 842.0, "text": "报告期末：2025年12月31日\n本报告期自2025年10月1日起至12月31日止。"},
        *[
            {"page": idx, "width": 595.0, "height": 842.0, "text": ""}
            for idx in range(2, 8)
        ],
        {
            "page": 8,
            "width": 595.0,
            "height": 842.0,
            "text": (
                "5.3 报告期末按公允价值占基金资产净值比例大小排序的前十名股票投资明细\n"
                "本基金本报告期末未持有股票。\n"
                "5.7 报告期末按公允价值占基金资产净值比例大小排序的前五名贵金属投资明细\n"
                "本基金本报告期末未持有贵金属。\n"
                "5.8 报告期末按公允价值占基金资产净值比例大小排名的前五名权证投资明细\n"
                "本基金本报告期末未持有权证，但后续拟申请补充材料。\n"
            ),
        },
    ]
    contexts = {
        "investment.stock_holdings": {
            "physical_pages": [{"physical_page": 8, "blocks": [{"text": "本基金本报告期末未持有股票。"}]}],
            "section_markdown": (
                "## 5.3 报告期末按公允价值占基金资产净值比例大小排序的前十名股票投资明细\n"
                "<!-- source-pages: 8 -->\n本基金本报告期末未持有股票。\n"
            ),
        },
        "investment.precious_metal_holdings": {
            "physical_pages": [{"physical_page": 8, "blocks": [{"text": "本基金本报告期末未持有贵金属。"}]}],
            "section_markdown": (
                "## 5.7 报告期末按公允价值占基金资产净值比例大小排序的前五名贵金属投资明\n"
                "<!-- source-pages: 8 -->\n细\n\n本基金本报告期末未持有贵金属。\n"
            ),
        },
        # Contains contrastive "但...", so deterministic fast-path MUST fall back to LLM.
        "investment.warrant_holdings": {
            "physical_pages": [{"physical_page": 8, "blocks": [{"text": "本基金本报告期末未持有权证，但后续拟申请补充材料。"}]}],
            "section_markdown": (
                "## 5.8 报告期末按公允价值占基金资产净值比例大小排名的前五名权证投资明细\n"
                "<!-- source-pages: 8 -->\n本基金本报告期末未持有权证，但后续拟申请补充材料。\n"
            ),
        },
    }
    selected_rules = [
        r for r in MODULE_RULES
        if r["rule_id"] in {"investment.stock_holdings", "investment.precious_metal_holdings", "investment.warrant_holdings"}
    ]
    provider = CountingProvider()
    rule_texts = {r["rule_id"]: Path(r["file"]).read_text(encoding="utf-8") for r in selected_rules}
    selected_plans = {r["rule_id"]: _EXECUTION_PLANS[r["rule_id"]] for r in selected_rules}
    events = []
    with fitz.open() as document:
        for _ in range(8):
            document.new_page()
        res = asyncio.run(
            extraction._extract_chapters(
                "q4.pdf",
                "periodic_report",
                provider,
                contexts,
                pages,
                rule_texts,
                {},
                {},
                {8},
                events.append,
                False,
                "q4",
                document,
                selected_plans,
                "investment",
            )
        )
    by_id = {m["rule_id"]: m for m in res["modules"]}
    assert by_id["investment.stock_holdings"]["disclosures"][0]["status"] == "NO_DATA"
    assert by_id["investment.precious_metal_holdings"]["disclosures"][0]["status"] == "NO_DATA"
    assert any(ev.get("event") == "chapter_fast_path_completed" and ev["details"]["rule_id"] == "investment.stock_holdings" for ev in events)
    # Only the contrastive warrant_holdings section triggered an LLM call; stock + precious metal skipped LLM.
    assert len(provider.calls) == 1
    assert "investment.warrant_holdings" in provider.calls[0]
    assert res["document_info"]["period_end"]["value"] == "2025-12-31"


def test_header_column_maps_strips_trailing_column_indices_only_after_labels():
    assert extraction._table_header_text("净值增长率（1）") == "净值增长率"
    assert extraction._table_header_text("业绩比较基准收益率（3）") == "业绩比较基准收益率"
    assert extraction._table_header_text("（1）-（3）") == "(1)-(3)"

    tables = {
        1: [{
            "columns": 7,
            "matrix": [[
                "阶段",
                "净值增长率（1）",
                "净值增长率标准差（2）",
                "业绩比较基准收益率（3）",
                "业绩比较基准收益率标准差（4）",
                "（1）-（3）",
                "（2）-（4）",
            ]],
            "cells_by_row": [[]],
            "page_width": 595.0,
        }]
    }
    aliases = {
        "performance.annual_performance": {
            "nav_growth_rate": ["净值增长率"],
            "benchmark_return_rate": ["业绩比较基准收益率"],
        }
    }
    mapped = extraction._header_column_maps(
        tables,
        aliases,
        required_fields_by_rule={"performance.annual_performance": {"nav_growth_rate", "benchmark_return_rate"}},
        column_tolerance=0.015,
    )
    assert mapped["performance.annual_performance"][1][0] == {
        "nav_growth_rate": 1,
        "benchmark_return_rate": 3,
    }


def test_sections_from_markdown_prefers_specific_bond_and_parenthesized_subsections():
    rule_texts = {r["rule_id"]: Path(r["file"]).read_text(encoding="utf-8") for r in MODULE_RULES}
    markdown = "\n".join([
        "# §8 投资组合报告",
        "## 8.1 期末基金资产组合情况",
        "| 项目 | 金额 |",
        "| --- | --- |",
        "| 股票 | 100 |",
        "## 8.5 期末按债券品种分类的债券投资组合",
        "本基金本报告期末未持有债券。",
        "# 9、报告期末本基金投资的股指期货交易情况说明",
        "（1）报告期末本基金投资的股指期货持仓和损益明细",
        "| 代码 | 名称 | 持仓量 |",
        "| --- | --- | --- |",
        "| IH2603 | IH2603 | 35 |",
        "（2）本基金投资股指期货的投资政策",
        "本基金可投资股指期货和其他经中国证监会允许的衍生金融产品。",
        "# 11、投资组合报告附注",
        "（1）本基金投资的前十名证券的发行主体中，某银行曾受到处罚。",
        "（4）报告期末持有的处于转股期的可转换债券明细",
        "本基金本报告期末未持有处于转股期的可转换债券。",
        "（5）报告期末前十名股票中存在流通受限情况的说明",
        "| 序号 | 股票代码 | 股票名称 | 流通受限情况说明 |",
        "| --- | --- | --- | --- |",
        "| 1 | 688256 | 寒武纪 | 非公开发行流通受限 |",
        "# 十二、基金的业绩",
        "后续章节正文不应被上一附注小节吞并。",
    ])
    sections = extraction._anydoc_sections(
        markdown, rule_texts, _EXECUTION_PLANS, scope="investment", role="periodic_report",
    )
    assert "8.5 期末按债券品种分类的债券投资组合" in sections["investment.bond_portfolio"]
    assert "未持有债券" in sections["investment.bond_portfolio"]
    assert "IH2603" in sections["investment.stock_index_futures"]
    assert "本基金可投资股指期货和其他经中国证监会允许的衍生金融产品" in sections["investment.stock_index_futures"]
    assert "未持有处于转股期的可转换债券" in sections["investment.convertible_bonds_in_conversion"]
    assert "非公开发行流通受限" in sections["investment.restricted_stock_notes"]
    assert "十二、基金的业绩" not in sections["investment.restricted_stock_notes"]


def test_verify_prose_fact_resolves_wrapped_table_row_and_cross_page_footer():
    table_cache = {
        1: [{
            "columns": 3,
            "matrix": [
                ["股票代码", "股票名称", "流通受限情况说明"],
                ["688256", "寒武纪", "非公开发行流通受限"],
                ["600000", "示例B", "非公开发行流通受限"],
            ],
            "cells_by_row": [
                [[40, 40, 120, 60], [130, 40, 210, 60], [220, 40, 340, 60]],
                [[40, 70, 120, 95], [130, 70, 210, 95], [220, 70, 340, 95]],
                [[40, 100, 120, 125], [130, 100, 210, 125], [220, 100, 340, 125]],
            ],
        }]
    }
    section_md = (
        "（5）报告期末前十名股票中存在流通受限情况的说明\n"
        "<!-- source-pages: 1 -->\n"
        "股票代码 股票名称 流通受限情况说明\n"
        "688256 寒武纪 非公开发行流通受限\n"
        "600000 示例B 非公开发行流通受限\n"
        "<!-- source-pages: 2 -->\n"
        "Except above issuers, no investigation or penalty occurred during the reporting period."
    )
    raw_pdf = fitz.open()
    p1 = raw_pdf.new_page()
    p1.insert_text((40, 700), "Except above issuers, no investigation or penalty")
    p1.insert_text((280, 780), "52")
    p2 = raw_pdf.new_page()
    p2.insert_text((40, 60), "occurred during the reporting period.")
    pdf_bytes = raw_pdf.tobytes()
    raw_pdf.close()

    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        pages = [
            {
                "page": 1,
                "width": doc[0].rect.width,
                "height": doc[0].rect.height,
                "text": "非公开发行\n688256 寒武纪\n流通受限\nExcept above issuers, no investigation or penalty\n\n52\n",
            },
            {
                "page": 2,
                "width": doc[1].rect.width,
                "height": doc[1].rect.height,
                "text": doc[1].get_text(),
            },
        ]
        table_ev = extraction._verify_prose_fact(
            doc,
            pages,
            section_md,
            {1, 2},
            1,
            "非公开发行流通受限",
            "非公开发行流通受限",
            anchor="688256 寒武纪",
            table_cache=table_cache,
        )
        assert table_ev["status"] == "LOCATED"
        assert table_ev["page"] == 1
        assert table_ev["bbox"] == [40.0, 70.0, 340.0, 95.0]

        header_prefixed_ev = extraction._verify_prose_fact(
            doc,
            pages,
            section_md,
            {1, 2},
            1,
            "股票代码 股票名称 流通受限情况说明 688256 寒武纪 非公开发行流通受限",
            "非公开发行流通受限",
            anchor="688256 寒武纪",
            table_cache=table_cache,
        )
        assert header_prefixed_ev["status"] == "LOCATED"
        assert header_prefixed_ev["page"] == 1
        assert header_prefixed_ev["bbox"] == [40.0, 70.0, 340.0, 95.0]

        cross_ev = extraction._verify_prose_fact(
            doc,
            pages,
            section_md,
            {1, 2},
            1,
            "Except above issuers, no investigation or penalty occurred during the reporting period.",
            "Except above issuers, no investigation or penalty occurred during the reporting period.",
        )
        assert cross_ev["status"] == "LOCATED"
        assert cross_ev["page"] == 1
        assert cross_ev["bbox"] is not None


def test_row_evidence_from_field_cells_locates_transposed_column_header():
    table_cache = {
        6: [{
            "columns": 4,
            "matrix": [
                ["3.1.1 期间数据和指标", "2024 年", "2023 年", "2022 年"],
                ["本期基金份额净值增长率", "17.38%", "-9.65%", "-20.32%"],
            ],
            "cells_by_row": [
                [[40, 100, 180, 120], [190, 100, 300, 120], [310, 100, 420, 120], [430, 100, 540, 120]],
                [[40, 200, 180, 220], [190, 200, 300, 220], [310, 200, 420, 220], [430, 200, 540, 220]],
            ],
        }]
    }
    pages = [{"page": idx, "width": 595.0, "height": 842.0, "text": "2023 年 -9.65%" if idx == 6 else "", "words": []} for idx in range(1, 7)]
    fields = {
        "nav_growth_rate": {
            "raw_text": "-9.65%",
            "value_kind": "NUMBER",
            "evidence": {"status": "LOCATED", "page": 6, "bbox": [350.0, 204.0, 390.0, 216.0], "quote": "-9.65%"},
        }
    }
    ev = extraction._row_evidence_from_field_cells(fields, "2023 年", pages, table_cache)
    assert ev is not None
    assert ev["status"] == "LOCATED"
    assert ev["page"] == 6
    assert ev["bbox"] == [310.0, 100.0, 420.0, 120.0]


def test_verify_module_locates_table_row_and_keeps_auxiliary_not_disclosed_warning():
    table_cache = {
        6: [{
            "columns": 4,
            "matrix": [
                ["3.1.1 期间数据和指标", "2024 年", "2023 年", "2022 年"],
                ["本期基金份额净值增长率", "17.38%", "-9.65%", "-20.32%"],
            ],
            "cells_by_row": [
                [[40, 100, 180, 120], [190, 100, 300, 120], [310, 100, 420, 120], [430, 100, 540, 120]],
                [[40, 200, 180, 220], [190, 200, 300, 220], [310, 200, 420, 220], [430, 200, 540, 220]],
            ],
        }]
    }
    pages = [
        {
            "page": idx,
            "width": 595.0,
            "height": 842.0,
            "text": "3.1.1 期间数据和指标\n2024 年 2023 年 2022 年\n-9.65%" if idx == 6 else "",
            "words": [],
        }
        for idx in range(1, 7)
    ]
    section_md = (
        "<!-- source-pages: 6 -->\n"
        "<table><tr><td>3.1.1 期间数据和指标</td><td>2024 年</td><td>2023 年</td><td>2022 年</td></tr>"
        "<tr><td>本期基金份额净值增长率</td><td>17.38%</td><td>-9.65%</td><td>-20.32%</td></tr></table>"
    )

    class StubPage:
        rect = type("Rect", (), {"width": 595.0, "height": 842.0})()
        def search_for(self, query, **kwargs):
            return []

    class StubDoc:
        def __getitem__(self, idx):
            return StubPage()

    rule = {
        "rule_id": "performance.annual_performance",
        "title": "逐年度基金业绩",
        "fields": ["nav_growth_rate"],
        "row_matching": {"identity_fields": ["row_key"], "scope_fields": [], "hierarchy_fields": []},
    }
    raw_module = {
        "rule_id": "performance.annual_performance",
        "found": True,
        "scope": {},
        "rows": [{
            "row_label": "本期基金份额净值增长率",
            "row_key": "single_share|2023-01-01|2023-12-31",
            "row_page": 6,
            "row_quote": "本期基金份额净值增长率 17.38% -9.65% -20.32%",
            "start_date": "2023-01-01",
            "end_date": "2023-12-31",
            "fields": {
                "nav_growth_rate": {
                    "raw_text": "-9.65%",
                    "unit": "%",
                    "page": 6,
                    "quote": "本期基金份额净值增长率 17.38% -9.65% -20.32%",
                }
            },
        }],
        "disclosures": [
            {"status": "NOT_DISCLOSED", "period_end": "2024-12-31", "scope": {}, "page": 6, "quote": "本期基金份额净值增长率 17.38% -9.65% -20.32%"},
            {"status": "NOT_DISCLOSED", "period_end": "2024-12-31", "scope": {}, "page": 8, "quote": "未归集小节标题"},
            {"status": "UNCERTAIN", "period_end": "2023-12-31", "scope": {}, "page": 8, "quote": "未归集图表小节标题"},
        ],
    }
    verified = extraction._verify_module(StubDoc(), pages, raw_module, rule, "", {6}, section_md, table_cache, {})
    assert verified["status"] == "EXTRACTED"
    assert verified["completeness_warnings"] == []
    assert len(verified["auxiliary_warnings"]) == 2
    assert verified["rows"][0]["fields"]["nav_growth_rate"]["evidence"]["status"] == "LOCATED"
    assert verified["rows"][0]["fields"]["nav_growth_rate"]["evidence"]["bbox"] == [310.0, 200.0, 420.0, 220.0]
    assert verified["disclosures"][0]["evidence"]["status"] == "LOCATED"


def test_sections_from_markdown_keeps_span_parent_over_longer_child_alias():
    markdown = (
        '<!-- source-pages: 62 -->\n'
        '# <span data-source="p62-s2354" data-page="62">9、报告期末本基金投资的股指期货交易情况说明</span>\n\n'
        '## <span data-source="p62-s2355" data-page="62">9.1 报告期末本基金投资的股指期货持仓和损益明细</span>\n\n'
        '|代码|名称|\n|---|---|\n|IF2509|沪深300|\n\n'
        '## <span data-source="p62-s2359" data-page="62">9.2 本基金投资股指期货的投资政策</span>\n\n'
        '<span data-source="p62-s2360" data-page="62">本报告期内，基金投资股指期货的目的是为了提升基金的流动性水平。</span>\n\n'
        '# <span data-source="p62-s2362" data-page="62">10、报告期末本基金投资的国债期货交易情况说明</span>\n'
    )
    rule_texts, execution_plans, _ = load_investment_rule_definitions()
    sections = extraction._anydoc_sections(markdown, rule_texts, execution_plans, scope="investment", role="prospectus")
    sif = sections["investment.stock_index_futures"]
    assert "9.1 报告期末本基金投资的股指期货持仓和损益明细" in sif
    assert "9.2 本基金投资股指期货的投资政策" in sif
    assert "本报告期内，基金投资股指期货的目的是为了提升基金的流动性水平。" in sif
    assert "10、报告期末本基金投资的国债期货交易情况说明" not in sif


def test_sections_from_markdown_does_not_let_shared_container_suppress_child_note():
    markdown = (
        '<!-- source-pages: 47 -->\n'
        '## <span data-source="p47-s1375" data-page="47">10.10 基金投资组合报告</span>\n\n'
        '<span data-source="p47-s1376" data-page="47">序言文字。</span>\n\n'
        '### <span data-source="p47-s1385" data-page="47">10.10.1 报告期末基金资产组合情况</span>\n\n'
        '|资产|金额|\n|---|---|\n|股票|100|\n\n'
        '<!-- source-pages: 53 -->\n'
        '### <span data-source="p53-s1879" data-page="53">10.10.11 投资组合报告附注</span>\n\n'
        '<span data-source="p53-s1883" data-page="53">附注说明。</span>\n'
    )
    rule_texts, execution_plans, _ = load_investment_rule_definitions()
    sections = extraction._anydoc_sections(markdown, rule_texts, execution_plans, scope="investment", role="prospectus")
    notes = sections["investment.portfolio_notes"]
    assert "10.10.11 投资组合报告附注" in notes
    assert "附注说明。" in notes


def test_verify_module_accepts_year_label_when_row_quote_contains_exact_year_range():
    rule = {
        "rule_id": "performance.annual_performance",
        "title": "逐年度基金业绩",
        "fields": ["nav_growth_rate"],
        "row_matching": {"identity_fields": ["label"], "scope_fields": ["start_date", "end_date"], "hierarchy_fields": []},
    }
    pages = [{"page": 1, "width": 595.0, "height": 842.0, "text": "2015.01.01-2015.12.31 7.10%", "words": []}]
    section_md = "<!-- source-pages: 1 -->\n2015.01.01-2015.12.31 7.10%\n"
    raw_module = {
        "rule_id": "performance.annual_performance",
        "found": True,
        "scope": {},
        "rows": [{
            "row_label": "2015.01.01-2015.12.31",
            "label": "2015年",
            "row_key": "annual_performance|2015",
            "row_page": 1,
            "row_quote": "2015.01.01-2015.12.31 7.10%",
            "start_date": "2015-01-01",
            "end_date": "2015-12-31",
            "fields": {"nav_growth_rate": {"raw_text": "7.10%", "unit": "%", "page": 1, "quote": "2015.01.01-2015.12.31 7.10%"}},
        }],
    }
    class StubPage:
        rect = type("Rect", (), {"width": 595.0, "height": 842.0})()
        def search_for(self, q, **kw):
            return [fitz.Rect(10, 10, 80, 20)]
    class StubDoc:
        def __getitem__(self, idx):
            return StubPage()

    verified = extraction._verify_module(StubDoc(), pages, raw_module, rule, "", {1}, section_md, {}, {})
    assert verified["status"] == "EXTRACTED"
    assert verified["rows"][0]["schema_warnings"] == []


def test_read_pdf_reuses_pages_cache_with_independent_fitz_documents(monkeypatch):
    doc_bytes = fitz.open()
    page = doc_bytes.new_page(width=595, height=842)
    page.insert_text((72, 72), "Fund Report 2025-06-30")
    pdf_bytes = doc_bytes.tobytes()
    doc_bytes.close()

    real_open = fitz.open
    get_text_calls = 0

    class CountingPage:
        def __init__(self, inner):
            self._inner = inner
            self.rect = inner.rect

        def get_text(self, *args, **kwargs):
            nonlocal get_text_calls
            get_text_calls += 1
            return self._inner.get_text(*args, **kwargs)

    class CountingDoc:
        def __init__(self, inner):
            self._inner = inner
            self.is_encrypted = inner.is_encrypted
            self.page_count = inner.page_count
            self.is_closed = False

        def __iter__(self):
            for idx in range(self.page_count):
                yield CountingPage(self._inner[idx])

        def __getitem__(self, idx):
            return self._inner[idx]

        def close(self):
            self.is_closed = True
            self._inner.close()

    monkeypatch.setattr(extraction.fitz, "open", lambda *args, **kwargs: CountingDoc(real_open(*args, **kwargs)))
    cache: dict[str, list[dict]] = {}
    doc1, pages1 = extraction._read_pdf(pdf_bytes, "sample.pdf", pages_cache=cache)
    first_calls = get_text_calls
    assert first_calls == 2
    assert len(pages1) == 1

    doc2, pages2 = extraction._read_pdf(pdf_bytes, "sample.pdf", pages_cache=cache)
    assert get_text_calls == first_calls
    assert pages2 == pages1
    doc1.close()
    assert doc1.is_closed is True
    assert doc2.is_closed is False
    assert doc2.page_count == 1
    assert "Fund Report" in doc2[0].get_text("text")
    doc2.close()


def test_value_supported_by_quote_handles_delimited_composite_values_strictly():
    quote = "1 688775 影石创新 71,143.68 0.00 新股锁定期内"
    assert extraction._value_supported_by_quote(quote, "71,143.68；0.00；新股锁定期内") is True
    assert extraction._value_supported_by_quote(quote, "71,143.68; 0.00; 新股锁定期内") is True
    # Reversed order or fabricated numbers must be rejected.
    assert extraction._value_supported_by_quote(quote, "新股锁定期内；71,143.68") is False
    assert extraction._value_supported_by_quote(quote, "71,143.68；99.99；新股锁定期内") is False

    table_cache = {
        1: [{
            "matrix": [["1", "688775", "影石创新", "71,143.68", "0.00", "新股锁定期内"]],
            "cells_by_row": [[[10, 10, 30, 20], [35, 10, 80, 20], [85, 10, 140, 20], [145, 10, 200, 20], [205, 10, 235, 20], [240, 10, 320, 20]]],
        }]
    }
    bbox = extraction._table_quote_bbox(table_cache, 1, quote, "影石创新", "71,143.68；0.00；新股锁定期内", "disclosure_fact")
    assert bbox == [145.0, 10.0, 320.0, 20.0]

    class StubPage:
        rect = type("Rect", (), {"width": 595.0, "height": 842.0})()
        def search_for(self, q, **kw):
            return []

    class StubDoc:
        def __getitem__(self, idx):
            return StubPage()

    pages = [{"page": 1, "width": 595.0, "height": 842.0, "text": quote, "blocks": []}]
    ev = extraction._evidence(
        StubDoc(), pages,
        {"page": 1, "quote": quote, "raw_text": "71,143.68；0.00；新股锁定期内"},
        table_cache=table_cache, row_label="影石创新", field_key="disclosure_fact",
    )
    assert ev["status"] == "LOCATED"
    assert ev["bbox"] == [145.0, 10.0, 320.0, 20.0]


def test_table_quote_bbox_recovers_wrapped_reordered_table_quotes():
    horiz_table = {
        6: [{
            "matrix": [
                ["期间数据和指标", "2024年", "2023年", "2022年"],
                ["本期基金份额净值增长率", "17.38%", "-9.65%", "-20.32%"],
            ],
            "cells_by_row": [
                [[10, 10, 90, 25], [100, 10, 150, 25], [160, 10, 210, 25], [220, 10, 270, 25]],
                [[10, 30, 90, 50], [100, 30, 150, 50], [160, 30, 210, 50], [220, 30, 270, 50]],
            ],
        }],
        50: [{
            "matrix": [
                ["代码", "名称", "持仓市值", "合约乘数", "公允价值", "公允价值变动"],
                ["IF2509", "沪深300股指期货2509", "1,800", "2,098,980,000.00", "106,985,400.00", "-"],
            ],
            "cells_by_row": [
                [[10, 10, 50, 25], [60, 10, 140, 25], [150, 10, 190, 25], [200, 10, 280, 25], [290, 10, 360, 25], [370, 10, 400, 25]],
                [[10, 30, 50, 55], [60, 30, 140, 55], [150, 30, 190, 55], [200, 30, 280, 55], [290, 30, 360, 55], [370, 30, 400, 55]],
            ],
        }],
    }
    rev_quote = "17.38%\n-9.65%\n-20.32%\n本期基金\n份额净值\n增长率"
    assert extraction._table_quote_bbox(horiz_table, 6, rev_quote, "2023", "-9.65%", "nav_growth_rate") == [160.0, 30.0, 210.0, 50.0]
    assert extraction._table_quote_bbox(horiz_table, 6, rev_quote, "2023", "", None) == [10.0, 30.0, 270.0, 50.0]
    assert extraction._table_quote_bbox(horiz_table, 6, "17.38% 99.99% 本期基金份额净值增长率", "2023", "-9.65%", "nav_growth_rate") is None

    wrap_quote = "IF2509 \n沪深300\n股指期货\n\n1,800 2,098,980,000\n.00 \n\n2509"
    assert extraction._table_quote_bbox(horiz_table, 50, wrap_quote, "IF2509", wrap_quote, "disclosure_fact") == [10.0, 30.0, 360.0, 55.0]
    assert extraction._table_quote_bbox(horiz_table, 50, wrap_quote, "IF2509", "", None) == [10.0, 30.0, 400.0, 55.0]


def test_verify_prose_fact_supports_kv_table_summaries_with_header_checks():
    row_quote = "IF2509 沪深300股指期货2509 1,800 2,098,980,000.00 106,985,400.00 -"
    table_cache = {
        1: [{
            "matrix": [
                ["", "", "持仓量（买/", "", "公允价值变动", ""],
                ["代码", "名称", None, "合约市值(元)", None, "风险说明"],
                [None, None, "卖）", None, "（元）", None],
                ["", "", None, "", None, ""],
                ["IF2509", "沪深300股指期货2509", "1,800", "2,098,980,000.00", "106,985,400.00", "-"],
            ],
            "cells_by_row": [
                [[10, 5, 50, 10], [60, 5, 140, 10], [150, 5, 190, 10], [200, 5, 280, 10], [290, 5, 360, 10], [370, 5, 400, 10]],
                [[10, 10, 50, 18], [60, 10, 140, 18], [150, 10, 190, 18], [200, 10, 280, 18], [290, 10, 360, 18], [370, 10, 400, 18]],
                [[10, 18, 50, 24], [60, 18, 140, 24], [150, 18, 190, 24], [200, 18, 280, 24], [290, 18, 360, 24], [370, 18, 400, 24]],
                [[10, 24, 50, 28], [60, 24, 140, 28], [150, 24, 190, 28], [200, 24, 280, 28], [290, 24, 360, 28], [370, 24, 400, 28]],
                [[10, 30, 50, 55], [60, 30, 140, 55], [150, 30, 190, 55], [200, 30, 280, 55], [290, 30, 360, 55], [370, 30, 400, 55]],
            ],
        }],
    }

    class StubPage:
        rect = type("Rect", (), {"width": 595.0, "height": 842.0})()
        def search_for(self, q, **kw):
            return []
        def get_text(self, *args, **kwargs):
            return {"blocks": []}

    class StubDoc:
        def __getitem__(self, idx):
            return StubPage()

    pages = [{"page": 1, "width": 595.0, "height": 842.0, "text": row_quote, "blocks": []}]
    section = f"# Section\n\n{row_quote}\n"
    literal_ok = "持仓量（买/卖）：1,800；合约市值(元)：2,098,980,000.00；公允价值变动（元）：106,985,400.00；风险说明：-"
    ev_ok = extraction._verify_prose_fact(
        StubDoc(), pages, section, {1}, 1, row_quote, literal_ok, table_cache=table_cache,
    )
    assert ev_ok["status"] == "LOCATED"
    assert ev_ok["page"] == 1

    # Key not in table header must be rejected.
    ev_bad_key = extraction._verify_prose_fact(
        StubDoc(), pages, section, {1}, 1, row_quote,
        "持仓量（买/卖）：1,800；虚构列名：2,098,980,000.00",
        table_cache=table_cache,
    )
    assert ev_bad_key["status"] == "UNVERIFIED"

    # Value not in row quote (or altered number) must be rejected.
    ev_bad_val = extraction._verify_prose_fact(
        StubDoc(), pages, section, {1}, 1, row_quote,
        "持仓量（买/卖）：9,999；合约市值(元)：2,098,980,000.00",
        table_cache=table_cache,
    )
    assert ev_bad_val["status"] == "UNVERIFIED"


def test_matching_table_rows_short_numeric_tokens_does_not_raise_name_error():
    cache = {
        1: [{
            "matrix": [["代码", "名称", "占比"], ["010001", "国债A", "12.50"]],
            "cells_by_row": [[], []],
        }]
    }
    matches = extraction._matching_table_rows(cache, 1, "1 2 3")
    assert matches == []


def test_verify_module_accepts_empty_rows_not_disclosed_without_physical_page():
    rule = {
        "rule_id": "investment.treasury_futures",
        "title": "国债期货投资",
        "module_name": "国债期货投资",
        "identity_fields": [],
        "scope_fields": [],
        "required_scope_fields": [],
        "hierarchy_fields": [],
        "fields": [],
        "field_operations": {},
    }

    class StubDoc:
        def __getitem__(self, idx):
            raise AssertionError("should not inspect PDF pages for page=None NOT_DISCLOSED")

    pages = [{"page": 1, "width": 595.0, "height": 842.0, "text": "基金产品资料概要", "blocks": []}]
    for raw_disclosure in (
        {"status": "NOT_DISCLOSED", "period_end": "2025-09-30", "scope": {}, "page": None, "quote": ""},
        {"status": "NOT_DISCLOSED", "period_end": "2025-09-30", "scope": {}, "page": 1, "quote": "投资组合报告"},
    ):
        raw_module = {
            "rule_id": "investment.treasury_futures",
            "found": True,
            "scope": {},
            "rows": [],
            "disclosures": [raw_disclosure],
        }
        verified = extraction._verify_module(StubDoc(), pages, raw_module, rule, "", {10}, "# Empty\n", {}, {})
        assert verified["status"] == "EXTRACTED"
        assert verified["completeness_warnings"] == []
        assert verified["disclosures"][0]["status"] == "NOT_DISCLOSED"
        assert verified["disclosures"][0]["page"] is None


def test_verify_module_accepts_found_false_not_disclosed_inside_verified_chapter():
    rule = {
        "rule_id": "investment.stock_holdings",
        "title": "股票投资明细",
        "module_name": "股票投资明细",
        "identity_fields": [],
        "scope_fields": [],
        "required_scope_fields": [],
        "hierarchy_fields": [],
        "fields": [],
        "field_operations": {},
    }

    class StubDoc:
        def __getitem__(self, idx):
            raise AssertionError("should not inspect PDF pages for page=None NOT_DISCLOSED")

    pages = [{"page": 10, "width": 595.0, "height": 842.0, "text": "§5 投资组合报告", "blocks": []}]
    raw_module = {
        "rule_id": "investment.stock_holdings",
        "found": False,
        "scope": {"market_scope": "all"},
        "rows": [],
        "disclosures": [{"status": "NOT_DISCLOSED", "period_end": "2025-09-30", "scope": {}, "page": None, "quote": ""}],
    }
    verified = extraction._verify_module(StubDoc(), pages, raw_module, rule, "", {10}, "## §5 投资组合报告\n", {}, {})
    assert verified["status"] == "EXTRACTED"
    assert verified["disclosures"][0]["status"] == "NOT_DISCLOSED"

    # Without verified parent chapter pages or text, must remain UNRESOLVED_STRUCTURE.
    no_pages = extraction._verify_module(StubDoc(), pages, raw_module, rule, "", set(), "## §5 投资组合报告\n", {}, {})
    assert no_pages["status"] == "UNRESOLVED_STRUCTURE"
    no_section = extraction._verify_module(StubDoc(), pages, raw_module, rule, "", {10}, "   ", {}, {})
    assert no_section["status"] == "UNRESOLVED_STRUCTURE"

    # Empty or non-NOT_DISCLOSED disclosures must remain UNRESOLVED_STRUCTURE.
    empty_disc = {**raw_module, "disclosures": []}
    assert extraction._verify_module(StubDoc(), pages, empty_disc, rule, "", {10}, "## §5 投资组合报告\n", {}, {})["status"] == "UNRESOLVED_STRUCTURE"
    uncertain_disc = {**raw_module, "disclosures": [{"status": "UNCERTAIN", "page": 10, "quote": "§5 投资组合报告"}]}
    assert extraction._verify_module(StubDoc(), pages, uncertain_disc, rule, "", {10}, "## §5 投资组合报告\n", {}, {})["status"] == "UNRESOLVED_STRUCTURE"


def test_verify_prose_fact_tolerates_trailing_clause_punctuation_difference():
    pdf_clause = "本基金投资的前十名证券的发行主体中，国家开发银行在报告编制日前一年内曾受到央行的处罚；中国建设银行受到处罚。"

    class StubPage:
        rect = SimpleNamespace(width=595.0, height=842.0)

        def search_for(self, query):
            if query.rstrip("。") in pdf_clause and not query.endswith("。"):
                return [fitz.Rect(50.0, 100.0, 420.0, 118.0)]
            return []

    class StubDoc:
        def __getitem__(self, idx):
            return StubPage()

    pages = [{"page": 12, "width": 595.0, "height": 842.0, "text": pdf_clause, "blocks": []}]
    section = f"## 5.9 投资组合报告附注\n<!-- source-pages: 12 -->\n{pdf_clause}\n"
    quote_with_period = "国家开发银行在报告编制日前一年内曾受到央行的处罚。"
    ev = extraction._verify_prose_fact(StubDoc(), pages, section, {12}, 12, quote_with_period, quote_with_period)
    assert ev["status"] == "LOCATED"
    assert ev["bbox"] == [50.0, 100.0, 420.0, 118.0]

    bad = extraction._verify_prose_fact(StubDoc(), pages, section, {12}, 12, "虚假银行在报告编制日前一年内曾受到央行的处罚。", "虚假银行在报告编制日前一年内曾受到央行的处罚。")
    assert bad["status"] == "UNVERIFIED"


def test_header_column_maps_binds_amortized_cost_to_fair_value():
    tables = {
        1: [{
            "matrix": [
                ["序号", "债券品种", "摊余成本(元)", "占基金资产净值比例（%）"],
                ["1", "同业存单", "10,140,950,196.82", "55.64"],
            ],
            "columns": 4,
            "page_width": 600,
            "cells_by_row": [],
        }],
    }
    aliases = {
        "investment.bond_portfolio": {
            "label": ["债券品种", "债券类别"],
            "fair_value": ["公允价值", "公允价值（元）", "公允价值(元)", "摊余成本", "摊余成本（元）", "摊余成本(元)"],
            "nav_ratio": ["占基金资产净值比例", "占基金资产净值比例（%）", "占基金资产净值比例(%)"],
        },
    }
    maps = extraction._header_column_maps(
        tables, aliases,
        required_fields_by_rule={"investment.bond_portfolio": {"fair_value", "nav_ratio"}},
        column_tolerance=0.015,
    )
    assert maps["investment.bond_portfolio"][1][0]["fair_value"] == 2
    assert maps["investment.bond_portfolio"][1][0]["nav_ratio"] == 3


def test_resolve_absent_investment_modules_strictly_gated():
    def make_state():
        modules = [
            {"rule_id": "investment.asset_allocation", "status": "EXTRACTED", "rows": [{"row_key": "cash"}]},
            {
                "rule_id": "investment.stock_holdings",
                "status": "UNRESOLVED_STRUCTURE",
                "rows": [],
                "disclosures": [],
                "applicability": {"status": "UNRESOLVED", "evidence": None},
                "review_message": "未定位到该模块",
                "completeness_warnings": ["章节识别未完成：AI_EVIDENCE: 披露证据第 1 条未通过"],
            },
        ]
        by_id = {
            "investment.stock_holdings": {
                "rule_id": "investment.stock_holdings",
                "found": False,
                "rows": [],
                "source_warnings": ["章节识别未完成：AI_EVIDENCE: 披露证据第 1 条未通过"],
            }
        }
        return modules, by_id

    # 1. Absent from chapter_contexts + sibling EXTRACTED with rows -> promoted cleanly.
    modules, by_id = make_state()
    extraction._resolve_absent_investment_modules(
        modules, by_id, {"investment.asset_allocation": {}}, {"period_end": "2025-09-30"}, "investment",
    )
    target = modules[1]
    assert target["status"] == "EXTRACTED"
    assert target["disclosures"][0]["status"] == "NOT_DISCLOSED"
    assert target["disclosures"][0]["period_end"] == "2025-09-30"
    assert target["completeness_warnings"] == []
    assert "review_message" not in target

    # 2. No sibling EXTRACTED with rows (unreadable/empty parent chapter) -> NOT promoted.
    modules, by_id = make_state()
    modules[0]["rows"] = []
    extraction._resolve_absent_investment_modules(
        modules, by_id, {"investment.asset_allocation": {}}, {"period_end": "2025-09-30"}, "investment",
    )
    assert modules[1]["status"] == "UNRESOLVED_STRUCTURE"

    # 3. Present in chapter_contexts (heading exists in document) -> NOT promoted.
    modules, by_id = make_state()
    extraction._resolve_absent_investment_modules(
        modules, by_id, {"investment.asset_allocation": {}, "investment.stock_holdings": {}},
        {"period_end": "2025-09-30"}, "investment",
    )
    assert modules[1]["status"] == "UNRESOLVED_STRUCTURE"

    # 4. Non-AI_EVIDENCE runtime/API error -> NOT promoted.
    modules, by_id = make_state()
    by_id["investment.stock_holdings"]["source_warnings"] = ["章节识别未完成：TimeoutError: request timed out"]
    extraction._resolve_absent_investment_modules(
        modules, by_id, {"investment.asset_allocation": {}}, {"period_end": "2025-09-30"}, "investment",
    )
    assert modules[1]["status"] == "UNRESOLVED_STRUCTURE"


def test_verify_module_accepts_single_field_chinese_label_key():
    clause = "本报告期内，本基金投资的前十名证券的发行主体没有被监管部门立案调查的情况。"
    rule = {
        "rule_id": "investment.portfolio_notes",
        "title": "投资组合报告附注",
        "module_name": "投资组合报告附注",
        "row_matching": {"identity_fields": ["row_key"], "scope_fields": [], "hierarchy_fields": []},
        "fields": {"semantic": "披露事实"},
        "field_operations": {"semantic": "semantic"},
    }
    pages = [{"page": 12, "width": 595.0, "height": 842.0, "text": clause, "blocks": []}]
    section = f"## 5.9 投资组合报告附注\n<!-- source-pages: 12 -->\n{clause}\n"

    class StubPage:
        rect = SimpleNamespace(width=595.0, height=842.0)

        def search_for(self, query):
            if query in clause:
                return [fitz.Rect(50.0, 100.0, 400.0, 118.0)]
            return []

    class StubDoc:
        def __getitem__(self, idx):
            return StubPage()

    raw_module = {
        "rule_id": "investment.portfolio_notes",
        "found": True,
        "scope": {},
        "rows": [{
            "row_key": "其他发行主体无处罚",
            "row_label": "前十名证券发行主体监管事项",
            "row_page": 12,
            "row_quote": clause,
            "fields": {
                "披露事实": {"raw_text": clause, "unit": None, "page": 12, "quote": clause},
            },
        }],
    }
    verified = extraction._verify_module(StubDoc(), pages, raw_module, rule, "", {12}, section, {}, {})
    assert verified["status"] == "EXTRACTED"
    assert verified["rows"][0]["fields"]["semantic"]["evidence"]["status"] == "LOCATED"


def test_header_column_maps_binds_qdii_stock_holdings_headers():
    tables = {
        73: [{
            "matrix": [
                ["序号", "公司名称(英文)", "公司名称(中文)", "证券代码", "所在证券市场", "所属国家（地区）", "数量(股)", "公允价值（人民币元）", "占基金资产净值比例(%)"],
                ["1", "Apple Inc", "苹果公司", "AAPL US", "纳斯达克", "美国", "10,000", "1,000,000.00", "9.50"],
            ],
            "columns": 9,
            "page_width": 600,
            "cells_by_row": [],
        }],
    }
    aliases = {
        "investment.stock_holdings": {
            "security_code": ["证券代码", "股票代码", "代码"],
            "security_name": ["证券名称", "股票名称", "名称", "公司名称(中文)", "公司名称(英文)"],
            "holding_quantity": ["持有数量", "持股数量", "数量", "数量（股）", "数量(股)"],
            "fair_value": ["公允价值", "市值", "公允价值（元）", "公允价值(元)", "公允价值（人民币元）", "公允价值(人民币元)"],
            "nav_ratio": ["占基金资产净值比例", "占基金资产净值比例（%）", "占基金资产净值比例(%)", "占净值比例"],
        },
    }
    maps = extraction._header_column_maps(
        tables, aliases,
        required_fields_by_rule={"investment.stock_holdings": {"security_name", "holding_quantity", "fair_value", "nav_ratio"}},
        column_tolerance=0.015,
    )
    assert maps["investment.stock_holdings"][73][0]["security_code"] == 3
    assert maps["investment.stock_holdings"][73][0]["holding_quantity"] == 6
    assert maps["investment.stock_holdings"][73][0]["fair_value"] == 7
    assert maps["investment.stock_holdings"][73][0]["nav_ratio"] == 8


def test_investment_scope_ignores_strategy_section_and_matches_qdii_derivatives_heading():
    rule_texts, execution_plans, _ = load_investment_rule_definitions()
    prospectus_md = """# 五、基金的投资

## 投资策略

### 3、股指期货投资策略
本基金投资股指期货将根据风险管理的原则，主要选择流动性好、交易活跃的股指期货合约。

# 九、基金的投资组合报告

### 1、报告期末基金资产组合情况
| 项目 | 金额(元) |
| 合计 | 100 |

### 8、报告期末按公允价值占基金资产净值比例大小排名的前五名金融衍生品投资明细
| 序号 | 衍生品类别 | 衍生品名称 | 公允价值（人民币元） | 占基金资产净值比例（%） |
| 1 | 期货品种_股指 | NQ2603 | - | - |
注：截至2025年12月31日，本基金持有的股指期货投资收益为-766,058.83元。
"""
    prospectus_sections = extraction._anydoc_sections(
        prospectus_md,
        rule_texts,
        execution_plans,
        scope="investment",
        role="prospectus",
    )
    sif_prospectus = prospectus_sections["investment.stock_index_futures"]
    assert "前五名金融衍生品投资明细" in sif_prospectus
    assert "股指期货投资策略" not in sif_prospectus
    assert "NQ2603" in sif_prospectus

    periodic_md = """# §5 投资组合报告

## 5.1 报告期末基金资产组合情况
| 项目 | 金额(元) |
| 合计 | 100 |

## 5.8 报告期末按公允价值占基金资产净值比例大小排名的前五名金融衍生品投资明细
| 序号 | 衍生品类别 | 衍生品名称 | 公允价值（人民币元） | 占基金资产净值比例（%） |
| 1 | 期货品种_股指 | NQ2603 | - | - |
注：截至2025年12月31日，本基金持有的股指期货投资收益为-766,058.83元。
"""
    periodic_sections = extraction._anydoc_sections(
        periodic_md,
        rule_texts,
        execution_plans,
        scope="investment",
        role="periodic_report",
    )
    sif_periodic = periodic_sections["investment.stock_index_futures"]
    assert "5.8 报告期末按公允价值占基金资产净值比例大小排名的前五名金融衍生品投资明细" in sif_periodic
    assert "NQ2603" in sif_periodic


def test_kv_table_value_supported_handles_mixed_and_colonless_segments():
    table_cache = {
        74: [{
            "matrix": [
                ["序号", "衍生品类别", "衍生品名称", "公允价值（人民币元）", "占基金资产净值比例(%)"],
                ["1", "期货品种_", "NQ2603", "-", "-"],
            ],
            "cells_by_row": [
                [[10, 10, 40, 25], [40, 10, 120, 25], [120, 10, 200, 25], [200, 10, 320, 25], [320, 10, 440, 25]],
                [[10, 30, 40, 45], [40, 30, 120, 45], [120, 30, 200, 45], [200, 30, 320, 45], [320, 30, 440, 45]],
            ],
        }]
    }
    quote = "1 期货品种_ NQ2603 - -"
    assert extraction._kv_table_value_supported(
        quote,
        "NQ2603；公允价值（人民币元）-；占基金资产净值比例(%) -",
        table_cache,
        74,
    ) is True
    assert extraction._kv_table_value_supported(
        quote,
        "衍生品名称：NQ2603；公允价值（人民币元）：-",
        table_cache,
        74,
    ) is True
    assert extraction._kv_table_value_supported(
        quote,
        "NQ2603；不存在列名 -",
        table_cache,
        74,
    ) is False
    assert extraction._kv_table_value_supported(
        quote,
        "NQ2603；公允价值（人民币元）999",
        table_cache,
        74,
    ) is False

    merged_table_cache = {
        74: [{
            "matrix": [
                ["序号", "衍生品类别", "衍生品名称", "公允价值（人民币元）", "占基金资产净值比例(%)"],
                ["1", "期货品种_股指", "NQ2603", "-", "-"],
            ],
            "cells_by_row": [
                [[10, 10, 40, 25], [40, 10, 120, 25], [120, 10, 200, 25], [200, 10, 320, 25], [320, 10, 440, 25]],
                [[10, 30, 40, 45], [40, 30, 120, 45], [120, 30, 200, 45], [200, 30, 320, 45], [320, 30, 440, 45]],
            ],
        }]
    }
    assert extraction._kv_table_value_supported(
        "1 期货品种_ NQ2603 - - 股指",
        "1；期货品种_股指；NQ2603；-；-",
        merged_table_cache,
        74,
    ) is True
    assert extraction._kv_table_value_supported(
        "1 期货品种_ NQ2603 - - 股指",
        "1；期货品种_股指；NQ9999；-；-",
        merged_table_cache,
        74,
    ) is False
    assert extraction._kv_table_value_supported(
        "1 期货品种_ NQ2603 - -",
        "期货品种_ 股指 NQ2603 - -",
        merged_table_cache,
        74,
    ) is True
    assert extraction._kv_table_value_supported(
        "1 期货品种_ NQ2603 - -",
        "期货品种_ 股指 NQ9999 - -",
        merged_table_cache,
        74,
    ) is False


def test_verify_module_coalesces_stub_rows_and_recovers_prose_row_evidence():
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    quote1 = "1 Futures NQ2603 - -"
    quote2 = "Other derivative futures fair value offset net amount is zero."
    page.insert_text((72, 100), quote1)
    page.insert_text((72, 140), quote2)

    pages = [{
        "page": 1,
        "text": page.get_text(),
        "width": 595.0,
        "height": 842.0,
    }]
    section_markdown = f"<!-- source-pages: 1 -->\n# 8、前五名金融衍生品投资明细\n{quote1}\n{quote2}\n"
    _, plans, _ = load_investment_rule_definitions()
    base_rule = next(
        r for r in extraction._rule_definitions(plans, scope="investment")
        if r["rule_id"] == "investment.stock_index_futures"
    )
    rule = extraction._rule_for_execution_plan(base_rule, plans["investment.stock_index_futures"])
    raw_module = {
        "rule_id": "investment.stock_index_futures",
        "found": True,
        "applicability": {"status": "APPLICABLE"},
        "scope": {"disclosure_scope": "top_n", "limit": 5},
        "rows": [
            # Stub with row_page/row_quote and empty fields
            {
                "row_label": "NQ2603",
                "row_key": "holding|期货品种_股指|NQ2603",
                "row_page": 1,
                "row_quote": quote1,
            },
            # Matching populated row without row_page/row_quote
            {
                "row_label": "NQ2603",
                "row_key": "holding|期货品种_股指|NQ2603",
                "fields": {
                    "disclosure_fact": {
                        "raw_text": "1；NQ2603；-；-",
                        "page": 1,
                        "quote": quote1,
                    }
                },
            },
            # Prose row without row_page/row_quote but with LOCATED field evidence
            {
                "row_label": "期货持仓净额",
                "row_key": "note|抵销净额列报",
                "fields": {
                    "disclosure_fact": {
                        "raw_text": quote2,
                        "page": 1,
                        "quote": quote2,
                    }
                },
            },
        ],
        "disclosures": [],
    }
    verified = extraction._verify_module(
        doc,
        pages,
        raw_module,
        rule,
        "",
        {1},
        section_markdown,
        {},
        {},
    )
    doc.close()
    assert verified["status"] == "EXTRACTED"
    assert len(verified["rows"]) == 2
    assert [r["row_key"] for r in verified["rows"]] == ["holding|期货品种_股指|NQ2603", "note|抵销净额列报"]
    assert all(r["row_evidence"]["status"] == "LOCATED" for r in verified["rows"])
    assert all(r["fields"]["disclosure_fact"]["evidence"]["status"] == "LOCATED" for r in verified["rows"])


def test_rule_search_aliases_strips_generic_portfolio_container_when_specific_exists():
    plan = {
        "rule_scope": "investment",
        "display_title": "国债期货投资",
        "search_intent": {
            "target_description": "国债期货投资事实",
            "preferred_sections": ["投资组合报告", "国债期货交易情况说明"],
            "preferred_sections_by_role": {"periodic_report": ["投资组合报告", "国债期货持仓和损益明细"]},
        },
    }
    aliases = extraction._rule_search_aliases("", plan, role="periodic_report")
    assert "投资组合报告" not in aliases
    assert "国债期货交易情况说明" in aliases
    assert "国债期货持仓和损益明细" in aliases

    notes_plan = {
        "rule_scope": "investment",
        "display_title": "投资组合报告附注",
        "search_intent": {
            "preferred_sections": ["投资组合报告", "投资组合报告附注"],
        },
    }
    notes_aliases = extraction._rule_search_aliases("", notes_plan, role="prospectus")
    assert "投资组合报告" not in notes_aliases
    assert "投资组合报告附注" in notes_aliases


def test_absent_investment_fast_path_skips_when_siblings_present_and_keyword_absent():
    plan = {
        "rule_scope": "investment",
        "display_title": "国债期货投资",
        "search_intent": {"preferred_sections": ["国债期货交易情况说明"]},
    }
    active_rule = {"rule_id": "investment.treasury_futures", "title": "国债期货投资"}
    sibling_contexts = {
        "investment.asset_allocation": {"section_markdown": "..."},
        "investment.stock_holdings": {"section_markdown": "..."},
        "investment.bond_portfolio": {"section_markdown": "..."},
    }
    pages_no_kw = [{"page": 70, "text": "报告期末基金资产组合情况 股指期货投资"}]
    res = extraction._absent_investment_fast_path(
        "investment.treasury_futures", active_rule, "", plan, "prospectus", "investment",
        sibling_contexts, pages_no_kw, {70},
    )
    assert res == ({"rule_id": "investment.treasury_futures", "found": False, "rows": [], "disclosures": []}, {})

    pages_with_kw = [{"page": 70, "text": "本基金本报告期末未持有国债期货"}]
    assert extraction._absent_investment_fast_path(
        "investment.treasury_futures", active_rule, "", plan, "prospectus", "investment",
        sibling_contexts, pages_with_kw, {70},
    ) is None
    assert extraction._absent_investment_fast_path(
        "investment.treasury_futures", active_rule, "", plan, "prospectus", "investment",
        {"investment.asset_allocation": {}}, pages_no_kw, {70},
    ) is None


def test_needs_annual_benchmark_supplement_only_when_benchmark_omitted():
    records = {
        "r1": {
            "source_id": "r1",
            "fields": {
                "nav_growth_rate": {"raw_text": "7.46%"},
                "benchmark_return_rate": {"raw_text": "8.32%"},
            },
        }
    }
    missing_benchmark_module = {
        "rows": [{"row_key": "2024|A", "fields": {"nav_growth_rate": {"raw_text": "7.46%"}}}]
    }
    present_benchmark_module = {
        "rows": [{
            "row_key": "2024|A",
            "fields": {
                "nav_growth_rate": {"raw_text": "7.46%"},
                "benchmark_return_rate": {"raw_text": "8.32%"},
            },
        }]
    }
    assert extraction._needs_annual_benchmark_supplement("performance.annual_performance", False, records, missing_benchmark_module) is True
    assert extraction._needs_annual_benchmark_supplement("performance.annual_performance", True, records, missing_benchmark_module) is False
    assert extraction._needs_annual_benchmark_supplement("performance.annual_performance", False, records, present_benchmark_module) is False
    assert extraction._needs_annual_benchmark_supplement("performance.since_inception", False, records, missing_benchmark_module) is False






