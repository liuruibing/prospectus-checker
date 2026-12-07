from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
import re
import tempfile
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any


from app.domain import normalize_numeric, normalize_text, quoted_dates
from app.source_evidence import evidence_source


def column_unit(field: str, header: str, context: str = "") -> str:
    if any(token in header for token in ("%", "％", "比例")):
        return "%"
    unit = next((unit for unit in ("亿元", "万元", "元", "万股", "股") if unit in header), "")
    if unit:
        return unit
    # Some reports print the amount unit beside the table instead of repeating
    # it in every column header (for example, “金额单位：人民币元”). Use that
    # declaration only for a column whose own header describes a monetary value.
    monetary_header = any(token in header for token in ("金额", "价值", "费用", "市值", "资产", "净值"))
    if monetary_header:
        return next((unit for unit in ("亿元", "万元", "元") if unit in context), "")
    return ""


def _source_value_supported(value: Any, operation: str) -> bool:
    text = str(value or "").strip()
    if operation == "decimal":
        return normalize_numeric(text)["kind"] in {"NUMBER", "DASH"}
    return bool(normalize_text(text))


def resolve_data_columns(table: dict, header_mapping: dict[str, int], row_index: int, rule_id: str | None = None) -> dict[str, int]:
    """Map semantic header cells to body cells using horizontal cell geometry.

    PDF table extractors can split merged header cells differently from body
    cells. The header cell center is a stable anchor for the corresponding
    body cell; an original column-index fallback is used only if populated.
    """
    matrix, cell_rows = table.get("matrix", []), table.get("cells_by_row", [])
    if row_index >= len(matrix) or row_index >= len(cell_rows):
        return {}
    row_cells, row_values = cell_rows[row_index], matrix[row_index]
    resolved: dict[str, int] = {}
    inherited = table.get("inherited_header_centers", {})
    if rule_id and isinstance(inherited.get(rule_id), dict):
        inherited = inherited[rule_id]
    for field, header_column in header_mapping.items():
        center_x = inherited.get(field)
        for header_row in range(min(3, len(matrix), len(cell_rows))):
            if center_x is not None:
                break
            if header_column >= len(matrix[header_row]) or not str(matrix[header_row][header_column] or "").strip():
                continue
            rects = cell_rows[header_row]
            if header_column < len(rects) and rects[header_column] and len(rects[header_column]) == 4:
                center_x = (float(rects[header_column][0]) + float(rects[header_column][2])) / 2
                break
        candidates = []
        if center_x is not None:
            for column, rect in enumerate(row_cells):
                if rect is None or len(rect) != 4 or column >= len(row_values):
                    continue
                if not str(row_values[column] or "").strip():
                    continue
                if float(rect[0]) - 0.75 <= center_x <= float(rect[2]) + 0.75:
                    candidates.append(column)
        if len(candidates) == 1:
            resolved[field] = candidates[0]
        elif (center_x is None and header_column < len(row_cells) and header_column < len(row_values)
              and row_cells[header_column] is not None
              and str(row_values[header_column] or "").strip()):
            resolved[field] = header_column
    return resolved


def _header_centers(table: dict, header_mapping: dict[str, int]) -> dict[str, float]:
    matrix, cell_rows = table.get("matrix", []), table.get("cells_by_row", [])
    centers = {}
    for field, column in header_mapping.items():
        for row_index in range(min(3, len(matrix), len(cell_rows))):
            if column >= len(matrix[row_index]) or not str(matrix[row_index][column] or "").strip():
                continue
            rects = cell_rows[row_index]
            if column < len(rects) and rects[column] and len(rects[column]) == 4:
                centers[field] = (float(rects[column][0]) + float(rects[column][2])) / 2
                break
    return centers


def _centers_map_uniquely(table: dict, centers: dict[str, float]) -> bool:
    matrix, cell_rows = table.get("matrix", []), table.get("cells_by_row", [])
    if not centers or not matrix or not cell_rows:
        return False
    for row_index in range(min(3, len(matrix), len(cell_rows))):
        row_values, row_rects = matrix[row_index], cell_rows[row_index]
        columns = []
        for center_x in centers.values():
            hits = [column for column, rect in enumerate(row_rects)
                    if rect is not None and len(rect) == 4 and column < len(row_values)
                    and str(row_values[column] or "").strip()
                    and float(rect[0]) - 0.75 <= center_x <= float(rect[2]) + 0.75]
            if len(hits) != 1:
                return False
            columns.append(hits[0])
        if len(set(columns)) != len(columns):
            return False
    return True


_CONTINUATION_HEADER_OR_SUMMARY_KEYWORDS = (
    "序号", "名称", "代码", "金额", "公允价值", "占基金", "合计", "小计", "项目", "行业类别",
)


def _join_wrapped_cell(prev_text: str, next_text: str) -> str:
    left = str(prev_text or "").strip()
    right = str(next_text or "").strip()
    if not left:
        return right
    if not right:
        return left
    if left[-1].isascii() and left[-1].isalnum() and right[0].isascii() and right[0].isalnum():
        return f"{left} {right}"
    return f"{left}{right}"


def _is_wrapped_continuation_row(prev_row: list[Any], next_row: list[Any]) -> bool:
    """Return True when `next_row` only continues text cells of `prev_row` across a wrap/page break."""
    if len(prev_row) != len(next_row) or len(prev_row) < 3:
        return False
    prev_cells = [str(cell or "").strip() for cell in prev_row]
    next_cells = [str(cell or "").strip() for cell in next_row]
    if not any(next_cells):
        return False
    dash_tokens = {"-", "—", "–", "－"}
    numeric_cols: list[int] = []
    has_formatted_or_dash = False
    for idx, cell in enumerate(prev_cells):
        if cell in dash_tokens:
            numeric_cols.append(idx)
            has_formatted_or_dash = True
        elif re.fullmatch(r"[+-]?\d[\d,]*(?:\.\d+)?[%％]?", cell):
            numeric_cols.append(idx)
            if re.search(r"\d[\d,]*\.\d+|\d{1,3}(?:,\d{3})+|[%％]", cell):
                has_formatted_or_dash = True
    if not numeric_cols or not has_formatted_or_dash:
        return False
    if any(next_cells[idx] != "" for idx in numeric_cols):
        return False
    for idx, cell in enumerate(next_cells):
        if not cell:
            continue
        if not prev_cells[idx]:
            return False
        if re.search(r"\d[\d,]*\.\d+|\d{1,3}(?:,\d{3})+|[%％]", cell):
            return False
        if any(keyword in cell for keyword in _CONTINUATION_HEADER_OR_SUMMARY_KEYWORDS):
            return False
    return True


def _merge_row_into(prev_row: list[Any], next_row: list[Any]) -> list[str]:
    return [_join_wrapped_cell(str(p or ""), str(n or "")) for p, n in zip(prev_row, next_row)]


def merge_cross_page_continuation_rows(table_cache: dict[int, list[dict[str, Any]]]) -> None:
    """Merge wrapped text-only continuation rows within tables and across consecutive pages."""
    for tables in table_cache.values():
        for table in tables:
            matrix = table.get("matrix")
            if not isinstance(matrix, list) or len(matrix) < 2:
                continue
            cells_by_row = table.get("cells_by_row")
            track_cells = isinstance(cells_by_row, list) and len(cells_by_row) == len(matrix)
            merged_matrix: list[Any] = []
            merged_cells: list[Any] = []
            for idx, row in enumerate(matrix):
                if merged_matrix and _is_wrapped_continuation_row(merged_matrix[-1], row):
                    merged_matrix[-1] = _merge_row_into(merged_matrix[-1], row)
                    continue
                merged_matrix.append(row)
                if track_cells:
                    merged_cells.append(cells_by_row[idx])
            table["matrix"] = merged_matrix
            if track_cells:
                table["cells_by_row"] = merged_cells

    for page in sorted(table_cache):
        prev_tables = table_cache.get(page) or []
        next_tables = table_cache.get(page + 1) or []
        if not prev_tables or not next_tables:
            continue
        prev_table = prev_tables[-1]
        next_table = next_tables[0]
        prev_matrix = prev_table.get("matrix")
        next_matrix = next_table.get("matrix")
        if not prev_matrix or not next_matrix:
            continue
        next_cells_by_row = next_table.get("cells_by_row")
        while prev_matrix and next_matrix and _is_wrapped_continuation_row(prev_matrix[-1], next_matrix[0]):
            prev_matrix[-1] = _merge_row_into(prev_matrix[-1], next_matrix[0])
            next_matrix.pop(0)
            if isinstance(next_cells_by_row, list) and next_cells_by_row:
                next_cells_by_row.pop(0)


def markdown_rows(markdown: str) -> list[list[str]]:
    class TableReader(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.rows, self.row, self.cell = [], None, None
        def handle_starttag(self, tag, attrs):
            if tag == "tr":
                self.row = []
            if tag in {"td", "th"}:
                self.cell = ""
            if tag == "br" and self.cell is not None:
                self.cell += "\n"
        def handle_data(self, data):
            if self.cell is not None:
                self.cell += data
        def handle_endtag(self, tag):
            if tag in {"td", "th"} and self.row is not None:
                self.row.append((self.cell or "").strip())
                self.cell = None
            if tag == "tr" and self.row is not None:
                self.rows.append(self.row)
                self.row = None
    reader = TableReader()
    reader.feed(markdown)
    rows = reader.rows
    for line in markdown.splitlines():
        if "|" not in line or "<tr>" in line:
            continue
        cells = [unescape(re.sub(r"</?[^>]+>|[*`]", "", cell)).strip() for cell in line.strip().strip("|").split("|")]
        if cells and not all(not cell or set(cell) <= {"-", ":"} for cell in cells):
            rows.append(cells)
    merged: list[list[str]] = []
    for row in rows:
        if merged and _is_wrapped_continuation_row(merged[-1], row):
            merged[-1] = _merge_row_into(merged[-1], row)
        else:
            merged.append(row)
    return merged


_SUMMARY_ROW_LABELS = {"合计", "总计", "小计", "净额", "total", "subtotal", "grandtotal"}


def _is_summary_only_row(cells: list[Any]) -> bool:
    for cell in cells:
        text = normalize_text(cell)
        if not text:
            continue
        if normalize_numeric(str(cell or "").strip())["kind"] in {"NUMBER", "DASH"}:
            continue
        cleaned = re.sub(r"[\s:：()（）\-—_]+", "", text).lower()
        return cleaned in _SUMMARY_ROW_LABELS
    return False


def _normalized_row_tuple(row: list[Any]) -> tuple[str, ...]:
    return tuple(norm for cell in row if (norm := normalize_text(cell)))


def _row_matches_section(row: list[Any], md_row_set: set[tuple[str, ...]], plain_section: str) -> bool:
    row_tuple = _normalized_row_tuple(row)
    if row_tuple and row_tuple in md_row_set:
        return True
    joined = normalize_text("".join(str(cell) for cell in row if cell is not None))
    return bool(joined and joined in plain_section)


def source_catalogue(context: dict, rule: dict, tables: dict, header_maps: dict,
                    document_sha256: str | None = None, document_role: str = "periodic_report") -> dict[str, dict]:
    """Only expose mapped numeric rows whose table is supported by this chapter."""
    records = {}
    md_rows = markdown_rows(context.get("section_markdown", ""))
    if not document_sha256:
        document_sha256 = hashlib.sha256(
            str(context.get("section_markdown", "")).encode("utf-8")
        ).hexdigest()
    plain_section = normalize_text(re.sub(r"</?[^>]+>|[|*`]", "", context.get("section_markdown", "")))
    md_row_counts = Counter(
        row_tuple for md_row in md_rows if (row_tuple := _normalized_row_tuple(md_row))
    )
    md_row_set = set(md_row_counts)

    candidates: list[tuple[int, int, dict[str, Any], dict[str, int], list[tuple[int, list[Any], dict[str, int]]]]] = []
    for source in context.get("physical_pages", []):
        page = source["physical_page"]
        for table_index, table in enumerate(tables.get(page, [])):
            mapping = header_maps.get(rule["rule_id"], {}).get(page, {}).get(table_index, {})
            if not set(rule["fields"]).issubset(mapping):
                continue
            valid_rows: list[tuple[int, list[Any], dict[str, int]]] = []
            for row_index, row in enumerate(table["matrix"]):
                row_mapping = resolve_data_columns(table, mapping, row_index, rule["rule_id"])
                if set(rule["fields"]).issubset(row_mapping) and all(
                    _source_value_supported(
                        row[row_mapping[key]] if row_mapping[key] < len(row) else "",
                        rule.get("field_operations", {}).get(key, "decimal"),
                    )
                    for key in rule["fields"]
                ):
                    valid_rows.append((row_index, row, row_mapping))
            if valid_rows:
                candidates.append((page, table_index, table, mapping, valid_rows))

    accepted_tables: set[tuple[int, int]] = set()
    covered_summary_joined: set[str] = set()
    deferred_summary_tables: list[tuple[int, int, list[tuple[int, list[Any], dict[str, int]]]]] = []

    for page, table_index, _table, _mapping, valid_rows in candidates:
        non_summary = [item for item in valid_rows if not _is_summary_only_row(item[1])]
        if non_summary:
            # Guard against multi-row alien tables on the same PDF page matching only on a shared 合计 row.
            if not any(_row_matches_section(row, md_row_set, plain_section) for _, row, _ in non_summary):
                continue
            accepted_tables.add((page, table_index))
            for _, row, _ in valid_rows:
                row_tuple = _normalized_row_tuple(row)
                if md_row_counts.get(row_tuple, 0) > 0:
                    md_row_counts[row_tuple] -= 1
                if _is_summary_only_row(row):
                    joined = normalize_text("".join(str(cell) for cell in row if cell is not None))
                    if joined:
                        covered_summary_joined.add(joined)
        else:
            deferred_summary_tables.append((page, table_index, valid_rows))

    for page, table_index, valid_rows in deferred_summary_tables:
        # Preserve genuine cross-page 合计 continuations while rejecting spilled 合计 tails from prior sections.
        has_uncovered_summary = False
        for _, row, _ in valid_rows:
            row_tuple = _normalized_row_tuple(row)
            if md_row_counts.get(row_tuple, 0) > 0:
                has_uncovered_summary = True
                break
            joined = normalize_text("".join(str(cell) for cell in row if cell is not None))
            if not md_rows and joined and joined in plain_section and joined not in covered_summary_joined:
                has_uncovered_summary = True
                break
        if has_uncovered_summary:
            accepted_tables.add((page, table_index))
            for _, row, _ in valid_rows:
                row_tuple = _normalized_row_tuple(row)
                if md_row_counts.get(row_tuple, 0) > 0:
                    md_row_counts[row_tuple] -= 1
                joined = normalize_text("".join(str(cell) for cell in row if cell is not None))
                if joined:
                    covered_summary_joined.add(joined)

    for page, table_index, table, mapping, valid_rows in candidates:
        if (page, table_index) not in accepted_tables:
            continue
        for index, cells, row_mapping in valid_rows:
            values = {}
            for field in rule["fields"]:
                column = row_mapping.get(field)
                if column is None:
                    break
                raw = str(cells[column] if cells[column] is not None else "").strip() if column < len(cells) else ""
                operation = rule.get("field_operations", {}).get(field, "decimal")
                if not _source_value_supported(raw, operation):
                    break
                header = " ".join(str(row[column] or "") for row in table["matrix"][:3] if column < len(row))
                declared_unit = table.get("column_units", {}).get(rule["rule_id"], {}).get(field)
                unit = "%" if raw.endswith(("%", "％")) else declared_unit or column_unit(field, header)
                values[field] = {"raw_text": raw, "unit": unit, "page": page,
                                 "quote": " ".join(str(cell).strip() for cell in cells if cell is not None),
                                 "source_ref": {"table": table_index, "row": index, "mapping": row_mapping}}
            if len(values) != len(rule["fields"]):
                continue
            row_cells = table.get("cells_by_row", [])
            cell_rects = row_cells[index] if index < len(row_cells) else []
            valid_rects = [rect for rect in cell_rects if rect is not None and len(rect) == 4]
            bbox = ([min(float(rect[0]) for rect in valid_rects), min(float(rect[1]) for rect in valid_rects),
                     max(float(rect[2]) for rect in valid_rects), max(float(rect[3]) for rect in valid_rects)]
                    if valid_rects else None)
            source_ref = {"table": table_index, "row": index, "mapping": row_mapping}
            common = evidence_source(
                document_sha256=document_sha256,
                document_role=document_role,
                page=page,
                source_kind="table_row",
                locator=f"table:{table_index}:row:{index}",
                raw_text=" ".join(str(cell).strip() for cell in cells if cell is not None),
                bbox=bbox,
                extra={"source_ref": source_ref},
            )
            source_id = common["source_id"]
            records[source_id] = {**common, "page": page, "source_ref": source_ref,
                                  "cells": [str(c if c is not None else "").strip() for c in cells],
                                  "mapping": row_mapping, "fields": values}
    return records


def render_catalogue(records: dict[str, dict]) -> str:
    return json.dumps([
        {"source_id": key, "page": value["page"], "cells": value["cells"]}
        for key, value in records.items()
    ], ensure_ascii=False, separators=(",", ":"))


def _markdown_table_heading_contexts(markdown: str) -> list[tuple[list[str], set[tuple[str, ...]]]]:
    """Return each Markdown table with the heading and caption path active at that table."""
    lines = markdown.splitlines()
    heading_stack: list[tuple[int, str]] = []
    pending_captions: list[str] = []
    tables: list[tuple[list[str], set[tuple[str, ...]]]] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        heading = re.match(r"^(#{1,6})\s+\S", stripped)
        if heading:
            level = len(heading.group(1))
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, stripped))
            pending_captions.clear()
        elif "<table" in stripped.lower():
            block = [line]
            while "</table>" not in block[-1].lower() and index + 1 < len(lines):
                index += 1
                block.append(lines[index])
            rows = markdown_rows("\n".join(block))
            signatures = {
                tuple(normalize_text(cell) for cell in row if normalize_text(cell))
                for row in rows
            }
            tables.append(([*[entry[1] for entry in heading_stack], *pending_captions], signatures))
            pending_captions.clear()
        elif (
            stripped
            and not stripped.startswith(("<!--", "![", "---", "|"))
            and not re.match(r"^第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?$", stripped)
            and not re.match(r"^(?:注(?:释)?|说明)\s*[：:]", stripped)
            and not stripped.endswith(("。", "；", ";"))
            and len(stripped) <= 120
        ):
            pending_captions = [*pending_captions, stripped][-3:]
        index += 1
    return tables


def _table_headings_for_rows(
    entries: list[tuple[str, dict]],
    markdown_tables: list[tuple[list[str], set[tuple[str, ...]]]],
    fallback: list[str],
) -> list[str]:
    row_signatures = {
        tuple(normalize_text(cell) for cell in record.get("cells", []) if normalize_text(cell))
        for _, record in entries
    }
    if not row_signatures:
        return fallback
    scored = [
        (len(row_signatures & signatures), headings)
        for headings, signatures in markdown_tables
    ]
    best_score = max((score for score, _ in scored), default=0)
    best = [headings for score, headings in scored if score == best_score and score > 0]
    # If parser rows occur in multiple logical tables, keep the broader context
    # and let the model/report remain unresolved instead of guessing a scope.
    if len(best) != 1:
        return fallback
    return best[0] or fallback


def source_catalogue_batches(
    context: dict, records: dict[str, dict], tables: dict, max_chars: int,
) -> list[dict[str, Any]]:
    """Split a large verified source catalogue into deterministic table-aware batches.

    Every source row appears in exactly one batch. The batch carries its table
    header and section headings, while row content and provenance remain the
    original parser output. The size limit is an operational prompt budget, not
    a business rule.
    """
    if not records:
        return []
    headings = [line.strip() for line in context.get("section_markdown", "").splitlines()
                if re.match(r"^#{1,6}\s+\S", line)]
    markdown_tables = _markdown_table_heading_contexts(context.get("section_markdown", ""))
    grouped: dict[tuple[int, int], list[tuple[str, dict]]] = {}
    for source_id, record in records.items():
        source_ref = record.get("source_ref") or {}
        table_key = (int(record.get("page", 0)), int(source_ref.get("table", 0)))
        grouped.setdefault(table_key, []).append((source_id, record))

    batches: list[dict[str, Any]] = []
    current: list[dict] = []
    current_common: dict[str, Any] | None = None
    current_header: dict[str, Any] | None = None
    current_header_row0: list[str] | None = None
    current_col_count = 0
    current_size = 0
    prev_page: int | None = None

    for (page, table_index), entries in sorted(grouped.items()):
        entries.sort(key=lambda item: int((item[1].get("source_ref") or {}).get("row", 0)))
        page_tables = tables.get(page, [])
        table = page_tables[table_index] if table_index < len(page_tables) else {}
        matrix = table.get("matrix", [])
        header_rows = matrix[:3]
        header = {"page": page, "table": table_index, "headers": header_rows}
        table_headings = _table_headings_for_rows(entries, markdown_tables, headings)
        common = {"section_headings": table_headings}

        first_data_row = int((entries[0][1].get("source_ref") or {}).get("row", 0))
        header_row0 = [str(cell).strip() for cell in matrix[0]] if first_data_row > 0 and matrix else None
        col_count = len(matrix[0]) if matrix else 0
        same_repeated_header = (
            header_row0 is not None
            and current_header_row0 is not None
            and header_row0 == current_header_row0
        )
        headerless_continuation = (
            first_data_row == 0
            and current_col_count > 0
            and col_count == current_col_count
        )
        can_continue = (
            current
            and prev_page is not None
            and page == prev_page + 1
            and table_index == 0
            and current_common == common
            and (same_repeated_header or headerless_continuation)
        )
        if not can_continue:
            if current and current_common is not None and current_header is not None:
                batches.append({**current_common, "table": current_header, "rows": current})
                current = []
            current_common = common
            current_header = header
            current_header_row0 = header_row0
            current_col_count = col_count or (len(entries[0][1].get("cells") or []) if entries else 0)
            current_size = len(json.dumps({**common, "table": header, "rows": []}, ensure_ascii=False))

        for source_id, record in entries:
            row = {"source_id": source_id, "page": record["page"], "cells": record["cells"]}
            row_size = len(json.dumps(row, ensure_ascii=False)) + 1
            if current and current_size + row_size > max_chars:
                batches.append({**current_common, "table": current_header, "rows": current})
                current = []
                current_common = common
                current_header = header
                if header_row0 is not None:
                    current_header_row0 = header_row0
                if col_count:
                    current_col_count = col_count
                current_size = len(json.dumps({**common, "table": header, "rows": []}, ensure_ascii=False))
            current.append(row)
            current_size += row_size
        prev_page = page

    if current and current_common is not None and current_header is not None:
        batches.append({**current_common, "table": current_header, "rows": current})
    return batches


def merge_source_batch_modules(modules: list[dict], records: dict[str, dict]) -> dict:
    """Merge batch classifications without losing exact source coverage."""
    rows = [row for module in modules for row in module.get("rows", [])]
    disclosures = []
    seen_disclosures = set()
    for module in modules:
        for claim in module.get("disclosures", []) or []:
            marker = json.dumps(claim, ensure_ascii=False, sort_keys=True)
            if marker not in seen_disclosures:
                seen_disclosures.add(marker)
                disclosures.append(claim)
    scope_keys = {key for module in modules for key in (module.get("scope") or {})}
    scope: dict[str, Any] = {}
    for key in scope_keys:
        values = [(module.get("scope") or {}).get(key) for module in modules]
        distinct = {json.dumps(value, ensure_ascii=False, sort_keys=True) for value in values}
        if len(distinct) == 1:
            scope[key] = values[0]
        elif key in {"market_scope", "investment_scope"}:
            scope[key] = "all" if all(value not in (None, "unknown", "") for value in values) else "unknown"
        elif key == "disclosure_scope":
            scope[key] = "all" if "all" in values else "unknown"
        else:
            scope[key] = None
    unique_rows = {}
    duplicate_ids = set()
    for row in rows:
        source_id = row.get("source_id")
        if source_id in unique_rows:
            duplicate_ids.add(source_id)
        else:
            unique_rows[source_id] = row
    missing = sorted(set(records) - set(unique_rows))
    issues = []
    if missing:
        issues.append(f"源表有 {len(missing)} 行未被模型确认：{', '.join(missing)}。")
    if duplicate_ids:
        issues.append(f"模型重复返回 {len(duplicate_ids)} 个来源行。")
    return {
        "found": all(bool(module.get("found")) for module in modules),
        "scope": scope,
        "rows": list(unique_rows.values()),
        "disclosures": disclosures,
        "source_warnings": issues,
        "source_coverage": {"expected": len(records), "covered": len(unique_rows), "missing": missing},
    }


def source_gaps(context: dict, records: dict[str, dict], rule: dict) -> list[str]:
    """Find table-shaped text outside parser rows without relying on business labels."""
    missing = []
    markdown = context.get("section_markdown", "")
    for cells in markdown_rows(markdown):
        tokens = [normalize_text(cell) for cell in cells if normalize_text(cell)]
        if sum(normalize_numeric(token)["kind"] in {"NUMBER", "DASH"} for token in tokens) < len(rule["fields"]):
            continue
        if not any(normalize_numeric(token)["kind"] == "UNRESOLVED" for token in tokens):
            continue
        if not any(tokens == [normalize_text(cell) for cell in source["cells"] if normalize_text(cell)] for source in records.values()):
            missing.append(" | ".join(cells))

    # Some PDF-to-Markdown converters detach a final row from its table and
    # emit it as ordinary text (often after a printed page footer). Inspect
    # such lines by their declared numeric field count, not by row names from
    # a particular chapter. This is a conservative completeness warning only;
    # it never creates a business mismatch.
    decimal = r"[-—–－−]|[+-]?\d[\d,，]*(?:\.\d+)?%?"
    source_value_sequences = set()
    for source in records.values():
        fields = source.get("fields", {})
        sequence = []
        for field in rule["fields"]:
            value = fields.get(field, {}) if isinstance(fields, dict) else {}
            raw = value.get("raw_text") if isinstance(value, dict) else value
            normalized = normalize_numeric(raw)
            if normalized["kind"] not in {"NUMBER", "DASH"}:
                sequence = []
                break
            sequence.append((normalized["kind"], normalized["value"]))
        if sequence:
            source_value_sequences.add(tuple(sequence))
    # Page/image references are serialization metadata, not table rows. Their
    # filenames commonly contain page numbers and hyphens, which the generic
    # numeric-row detector can otherwise mistake for financial values. Keep
    # the original Markdown for table parsing above, but remove image syntax
    # from this plain-text completeness scan.
    text_markdown = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", markdown)
    for line in text_markdown.splitlines():
        stripped = re.sub(r"第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?", "", line).strip()
        if (not stripped or stripped.isdecimal() or "|" in stripped or "<tr" in stripped.lower()
                or re.match(r"^#{1,6}\s", stripped) or stripped.startswith("<!--")
                or re.match(r"^(?:注(?:释)?|说明)\s*[：:]", stripped)):
            continue
        paren_heading = re.match(r"^[（(]\s*\d{1,3}\s*[)）]\s*(.+)$", stripped)
        if paren_heading and not re.search(r"\d", paren_heading.group(1)) and not stripped.endswith(("。", "；", ";")):
            continue
        non_date_line = re.sub(
            r"(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?|(?:19|20)\d{2}[-/.]\d{1,2}[-/.]\d{1,2}",
            " ",
            stripped,
        )
        raw_values = re.findall(decimal, non_date_line)
        values = [normalize_numeric(value) for value in raw_values]
        values = [value for value in values if value["kind"] in {"NUMBER", "DASH"}]
        if len(values) < len(rule["fields"]):
            continue
        residue = re.sub(decimal, "", non_date_line)
        if len(normalize_text(re.sub(r"[：:，,。；;（）()\[\]【】\-—_\s]", "", residue))) > 48:
            continue
        sequence = tuple((value["kind"], value["value"]) for value in values)
        if sequence not in source_value_sequences and stripped not in missing:
            missing.append(stripped)

    return missing


def _declared_table_identity_fields(rule: dict) -> list[str]:
    """Return rule-declared scalar row identity fields eligible for table mapping."""
    row_matching = rule.get("row_matching") or {}
    return [
        field for field in (
            *row_matching.get("identity_fields", []),
            *row_matching.get("fallback_identity_fields", []),
        )
        if field not in {"row_key", "row_id", "row_label", "parent_key"}
    ]


def _mapped_cell_value(record: dict, field: str) -> str:
    mapping = record.get("mapping") or {}
    cells = record.get("cells") or []
    index = mapping.get(field)
    if isinstance(index, int) and 0 <= index < len(cells):
        return str(cells[index] or "").strip()
    return ""


def can_use_table_fast_path(records: dict[str, dict], rule: dict) -> bool:
    """Use single-call table classification for large flat tables with mapped identities."""
    if len(records) <= 40:
        return False
    row_matching = rule.get("row_matching") or {}
    if row_matching.get("hierarchy_fields"):
        return False
    identity_fields = _declared_table_identity_fields(rule)
    if not identity_fields:
        return False
    for record in records.values():
        if not any(_mapped_cell_value(record, field) for field in identity_fields):
            return False
    return True


def table_classification_groups(
    context: dict, records: dict[str, dict], tables: dict,
) -> list[dict[str, Any]]:
    """Group large flat security records by logical heading/header for table-level classification."""
    headings = [line.strip() for line in context.get("section_markdown", "").splitlines()
                if re.match(r"^#{1,6}\s+\S", line)]
    markdown_tables = _markdown_table_heading_contexts(context.get("section_markdown", ""))
    by_phys: dict[tuple[int, int], list[tuple[str, dict]]] = {}
    for source_id, record in records.items():
        source_ref = record.get("source_ref") or {}
        by_phys.setdefault((int(record.get("page", 0)), int(source_ref.get("table", 0))), []).append((source_id, record))

    logical: dict[tuple[tuple[str, ...], str], dict[str, Any]] = {}
    for (page, table_index), entries in sorted(by_phys.items()):
        entries.sort(key=lambda item: int((item[1].get("source_ref") or {}).get("row", 0)))
        page_tables = tables.get(page, [])
        table = page_tables[table_index] if table_index < len(page_tables) else {}
        header_rows = table.get("matrix", [])[:2]
        table_headings = _table_headings_for_rows(entries, markdown_tables, headings)
        sig = (tuple(table_headings), json.dumps(header_rows, ensure_ascii=False))
        group = logical.get(sig)
        if group is None:
            group = {
                "table_id": f"tbl_{len(logical) + 1}",
                "section_headings": table_headings,
                "headers": header_rows,
                "pages": [page],
                "row_count": 0,
                "sample_rows": [record["cells"] for _, record in entries[:2]],
                "source_ids": [],
            }
            logical[sig] = group
        elif page not in group["pages"]:
            group["pages"].append(page)
        group["row_count"] += len(entries)
        group["source_ids"].extend(sid for sid, _ in entries)
    return list(logical.values())


def expand_table_classifications(
    classified: dict[str, Any], groups: list[dict[str, Any]],
    records: dict[str, dict], rule: dict,
) -> dict[str, Any]:
    """Expand table-level classifications into per-record rows ready for bind_sources()."""
    by_id = {
        str(item.get("table_id")): item
        for item in (classified.get("table_classifications") or [])
        if isinstance(item, dict) and item.get("table_id")
    }
    if len(by_id) != len(groups) or any(g["table_id"] not in by_id for g in groups):
        raise ValueError("AI_TABLE_CLASSIFICATION: table_classifications did not cover all logical tables")
    top_scope = classified.get("scope") if isinstance(classified.get("scope"), dict) else {}
    row_matching = rule.get("row_matching") or {}
    scope_fields = list(row_matching.get("scope_fields", []))
    identity_fields = _declared_table_identity_fields(rule)
    key_priority = list(dict.fromkeys([
        *[f for f in identity_fields if f.endswith(("_code", "_id"))],
        *identity_fields,
    ]))
    label_priority = list(dict.fromkeys([
        *[f for f in identity_fields if f.endswith("_name")],
        *identity_fields,
    ]))
    rows = []
    for group in groups:
        tbl_meta = by_id[group["table_id"]]
        for source_id in group["source_ids"]:
            record = records[source_id]
            key_val = next((v for f in key_priority if (v := _mapped_cell_value(record, f))), "")
            label_val = next((v for f in label_priority if (v := _mapped_cell_value(record, f))), "")
            if not label_val:
                label_val = key_val
            if not key_val:
                key_val = label_val
            row = {
                "source_id": source_id,
                "row_key": key_val,
                "row_label": label_val,
                "parent_key": None,
            }
            for sf in scope_fields:
                val = tbl_meta.get(sf)
                if val is None:
                    val = top_scope.get(sf)
                row[sf] = val
            rows.append(row)
    return {
        "rule_id": rule["rule_id"],
        "found": bool(classified.get("found", True)),
        "applicability": classified.get("applicability"),
        "scope": top_scope,
        "disclosures": classified.get("disclosures") or [],
        "rows": rows,
    }


def bind_sources(module: dict, records: dict[str, dict], rule: dict) -> dict:
    """Resolve source IDs locally; never accept model-generated numeric replacements."""
    result = dict(module)
    result["rule_id"] = rule["rule_id"]
    rows = []
    issues = []
    used = set()
    for raw in module.get("rows", []) if isinstance(module.get("rows"), list) else []:
        if not isinstance(raw, dict):
            issues.append("模型返回了无效行结构。")
            continue
        source_id = raw.get("source_id")
        if not isinstance(source_id, str) or source_id not in records or source_id in used:
            issues.append("模型返回未知或重复的来源行，需复核。")
            continue
        used.add(source_id)
        source = records[source_id]
        row = {key: value for key, value in raw.items() if key not in {"fields", "row_page", "row_quote"}}
        row["row_page"] = source["page"]
        row["source_ref"] = source.get("source_ref")
        row["row_quote"] = " ".join(source["cells"])
        row["fields"] = source["fields"]
        row_matching = rule.get("row_matching", {})
        declared_identity_fields = set(row_matching.get("identity_fields", []))
        declared_identity_fields.update(row_matching.get("fallback_identity_fields", []))
        declared_identity_fields.update(row_matching.get("scope_fields", []))
        declared_identity_fields.update(row_matching.get("hierarchy_fields", []))
        declared_identity_fields.update(row_matching.get("identity_headers", {}).keys())
        for key, column in source["mapping"].items():
            if key not in declared_identity_fields:
                continue
            if isinstance(column, int) and 0 <= column < len(source["cells"]):
                row[key] = source["cells"][column] or None
        period_fields = {"period_year", "period_start", "period_end"}
        if period_fields.issubset(declared_identity_fields):
            label = normalize_text(row.get("row_label"))
            dates = quoted_dates(row.get("row_label")) if label and any(
                label == normalize_text(cell) for cell in source["cells"]
            ) else ()
            if len(dates) == 2 and dates[0] <= dates[1]:
                row.update(period_year=dates[1][:4], period_start=dates[0], period_end=dates[1])
            else:
                for key in period_fields:
                    row.pop(key, None)
        rows.append(row)
    missing = sorted(set(records) - used)
    if missing:
        issues.append(f"源表有 {len(missing)} 行未被模型确认：{', '.join(missing)}。")
    if records and not module.get("found"):
        issues.append("已找到章节源表，模型却返回未发现章节。")
    result.update(rows=rows, found=bool(module.get("found") or records), source_warnings=issues,
                  source_coverage={"expected": len(records), "covered": len(used), "missing": missing})
    return result


class ChapterCache:
    """Cache only verified chapters; file permissions match task audit artifacts."""

    def __init__(self) -> None:
        root = Path(__file__).resolve().parent.parent
        self.root = Path(os.getenv("PROSPECTUS_CACHE_DIR", str(root / "var" / "cache"))).expanduser()

    def key(self, namespace: dict, system: str, prompt: str) -> str:
        version = hashlib.sha256()
        for name in ("extraction.py", "chapter_sources.py", "pdf_document.py", "pdf_markdown.py", "pdf_graphics.py", "headings.py", "source_evidence.py", "domain.py", "ai.py"):
            version.update(Path(__file__).with_name(name).read_bytes())
        value = json.dumps([version.hexdigest(), namespace, system, prompt], sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(value.encode()).hexdigest()

    def load(self, key: str) -> dict | None:
        try:
            record = json.loads((self.root / f"{key}.json").read_text(encoding="utf-8"))
            return record if record.get("key") == key and isinstance(record.get("response"), str) else None
        except (OSError, ValueError, AttributeError):
            return None

    def save(self, key: str, response: str) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.root, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({"key": key, "response": response}, stream, ensure_ascii=False)
        try:
            os.replace(temporary, self.root / f"{key}.json")
        finally:
            temporary.unlink(missing_ok=True)
