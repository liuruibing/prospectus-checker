from __future__ import annotations

import asyncio
from collections import Counter
import hashlib
import json
import os
import re
import time
import unicodedata
from datetime import date
from html import unescape
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

import pymupdf as fitz

from app.domain import normalize_numeric, quoted_dates
from app.chapter_sources import (
    ChapterCache, _centers_map_uniquely, _header_centers, bind_sources, can_use_table_fast_path,
    column_unit, expand_table_classifications, markdown_rows, merge_cross_page_continuation_rows,
    merge_source_batch_modules, render_catalogue, resolve_data_columns, source_catalogue,
    source_catalogue_batches, source_gaps, table_classification_groups,
)
from app.pdf_worker import run_pdf
from app.pdf_document import page_tables, require_ready, verified_conversion
from app.pdf_image_enrichment import enrich_package_images
from app.rule_compiler import capture_rule_set, load_investment_rule_definitions, _stable_rule_identity
from app.headings import parse_heading

MAX_PDF_PAGES = int(os.getenv("PROSPECTUS_MAX_PAGES", "240"))
MAX_ANALYSIS_CHARS = int(os.getenv("PROSPECTUS_MAX_ANALYSIS_CHARS", "150000"))
SOURCE_BATCH_CHARS = int(os.getenv("PROSPECTUS_SOURCE_BATCH_CHARS", "24000"))
SECTION_SCORE_LOOKAHEAD = 35
SECTION_PARENT_SCORE_TOLERANCE = 5
CONTENTS_LINE_PENALTY = 100


def _trace_event(
    callback: Callable[[dict[str, Any]], None] | None,
    event: str,
    *,
    role: str,
    details: dict[str, Any] | None = None,
) -> None:
    if callback:
        callback({"kind": "event", "event": event, "document_role": role, "details": details or {}})


def _trace_artifact(
    callback: Callable[[dict[str, Any]], None] | None,
    path: str,
    content: Any,
    *,
    role: str,
) -> None:
    if callback:
        callback({"kind": "artifact", "document_role": role, "path": path, "content": content})


def _compact_with_offsets(value: str) -> tuple[str, list[int]]:
    compact: list[str] = []
    offsets: list[int] = []
    for index, char in enumerate(value):
        normalized = unicodedata.normalize("NFKC", char).casefold()
        for item in normalized:
            if item.isspace():
                continue
            compact.append(item)
            offsets.append(index)
    return "".join(compact), offsets


def _alias_spans(line: str, aliases: list[str]) -> list[tuple[int, int]]:
    compact_line, offsets = _compact_with_offsets(line)
    spans: set[tuple[int, int]] = set()
    for alias in sorted((item for item in aliases if item), key=len, reverse=True):
        compact_alias, _ = _compact_with_offsets(alias)
        if not compact_alias:
            continue
        search_from = 0
        while (position := compact_line.find(compact_alias, search_from)) >= 0:
            start = offsets[position]
            end = offsets[position + len(compact_alias) - 1] + 1
            spans.add((start, end))
            search_from = position + len(compact_alias)
    if not spans and (heading := parse_heading(line)) and len(heading.title)>=10:
        title, _ = _compact_with_offsets(heading.title)
        # Match a whole heading, never a similar sentence inside a table or
        # paragraph. Keep the original title, including its disclosure scope.
        matches = [SequenceMatcher(None, _compact_with_offsets(alias)[0], title, autojunk=False)
                   for alias in aliases if len(alias)>=10]
        # Accept small insertions while retaining every character of the
        # configured title. Similarity alone could confuse stocks with bonds.
        compatible = any(match.ratio()>=.75 and all(tag in {'equal','insert'}
                         for tag,*_ in match.get_opcodes()) for match in matches)
        start = compact_line.find(title)
        if start>=0 and compatible:
            spans.add((offsets[start], offsets[start+len(title)-1]+1))
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _parenthesized_subheading(text: str) -> str | None:
    """Extract title from standalone parenthesized sub-item headings like '(4) 标题'."""
    cleaned = unicodedata.normalize("NFKC", re.sub(r"</?u>|[*_`]", "", text.strip(), flags=re.I))
    if re.search(r"(?:\.{3,}|…{2,})\s*\d+\s*$", cleaned) or "|" in cleaned:
        return None
    match = re.match(r"^\(\d{1,3}\)\s*(\S.*)$", cleaned)
    if not match:
        return None
    title = match.group(1).strip()
    if len(title) > 80 or title.endswith(("。", "；", ";")):
        return None
    return title


def _heading_alias_spans(lines: list[str], index: int, aliases: list[str]) -> list[tuple[int, int]]:
    """Match a heading, never a body sentence that merely mentions a section alias."""
    parsed = parse_heading(lines[index])
    info = _heading_info(lines, index)
    if info:
        title = info[2].strip()
    elif parsed:
        title = parsed.title.strip()
    elif subheading := _parenthesized_subheading(lines[index]):
        title = subheading
    else:
        # Unnumbered, unmarked titles are accepted only when the entire line
        # is the configured title. A phrase embedded in prose must not start
        # a section and absorb the rest of the document.
        line_title = lines[index].strip().strip(" ：:。；;、")
        if any(_normal(line_title) == _normal(alias.strip().strip(" ：:。；;、"))
               for alias in aliases if alias.strip()):
            return [(0, len(lines[index]))]
        return []

    spans = _alias_spans(f"# {title}", aliases)
    if spans:
        return [(0, len(lines[index]))]

    compact_title, _ = _compact_with_offsets(title)
    # A heading may omit a harmless leading qualifier that the rule uses,
    # such as "报告期末". Allow a near-complete title contained in the rule
    # wording, but only on a structural heading and only when most of the
    # configured wording is present.
    for alias in aliases:
        compact_alias, _ = _compact_with_offsets(alias)
        if (len(compact_title) >= 10 and compact_title in compact_alias
                and len(compact_title) / max(len(compact_alias), 1) >= 0.75):
            return [(0, len(lines[index]))]

    title_boundary = len(compact_title)
    for next_index in range(index + 1, min(len(lines), index + 8)):
        value = lines[next_index].strip()
        if not value or value.startswith("<!--"):
            continue
        if value.startswith(("#", "<", "![")) or "|" in value or len(value) > 140:
            break
        if value.endswith(("。", "；", ";")):
            break
        title += value
        compact_title, _ = _compact_with_offsets(title)
        for alias in aliases:
            compact_alias, _ = _compact_with_offsets(alias)
            start = compact_title.find(compact_alias)
            if start >= 0 and start < title_boundary < start + len(compact_alias):
                return [(0, len(lines[index]))]
        matches = [SequenceMatcher(None, _compact_with_offsets(alias)[0], compact_title, autojunk=False)
                   for alias in aliases if len(alias) >= 10]
        if any(match.ratio() >= .75 and all(tag in {"equal", "insert"}
                                            for tag, *_ in match.get_opcodes())
               for match in matches):
            return [(0, len(lines[index]))]
    return []


def _heading_alias_specificity(
    lines: list[str],
    index: int,
    aliases: list[str],
    *,
    shared_aliases: set[str] | None = None,
) -> int:
    """Measure how much configured section wording is evidenced by a heading."""
    if not _heading_alias_spans(lines, index, aliases):
        return 0
    info = _heading_info(lines, index)
    title = info[2] if info else (_parenthesized_subheading(lines[index]) or lines[index])
    compact_title, _ = _compact_with_offsets(title)
    matches = {_compact_with_offsets(alias)[0] for alias in aliases
               if _heading_alias_spans(lines, index, [alias])}
    specific = [alias for alias in matches if not shared_aliases or alias not in shared_aliases]
    pool = specific or list(matches)
    base = max((min(len(compact_title), len(alias)) for alias in pool), default=0)
    return base + (100 if specific else 0)


def _heading_depth(text: str) -> int | None:
    heading = parse_heading(text)
    return heading.depth if heading else None


def _next_heading_text(lines: list[str], index: int) -> tuple[int, str] | None:
    """Read a heading whose number and title were split into separate PDF blocks."""
    source_marker = re.compile(r"^<!-- source-pages: ([\d,]+) -->$")
    previous_block = next((value.strip() for value in reversed(lines[max(0, index - 7):index])
                           if value.strip()), "")
    previous_page = source_marker.fullmatch(previous_block)
    for next_index in range(index + 1, min(len(lines), index + 8)):
        value = lines[next_index].strip()
        marker = source_marker.fullmatch(value)
        if marker and previous_page and marker[1] != previous_page[1]:
            return None
        if not value or value.startswith("<!--") or value.startswith("!["):
            continue
        if value.startswith("<") or "|" in value or len(value) > 140:
            return None
        if value.endswith(("。", "；", ";")):
            return None
        return next_index, value
    return None


def _heading_info(lines: list[str], index: int) -> tuple[str, int, str] | None:
    """Return (number, depth, title), including AnyDoc's detached numeric headings."""
    value = lines[index].strip()
    parsed = parse_heading(value)
    if parsed:
        return parsed.number, parsed.depth, parsed.title

    # AnyDoc can emit a PDF heading's number and title as two independent text
    # blocks, with source-page comments between them. Treat that pair as one
    # structural heading so section aggregation stops at the next peer.
    if re.fullmatch(r"\d{1,3}[、.]?", value):
        following = _next_heading_text(lines, index)
        if following:
            title = following[1]
            return re.sub(r"[、.]$", "", value), 1, title

    # When the alias match starts on the title block, recover its detached
    # number from the preceding block for hierarchy and boundary decisions.
    for previous_index in range(index - 1, max(-1, index - 8), -1):
        previous = lines[previous_index].strip()
        if not previous or previous.startswith("<!--") or previous.startswith("!["):
            continue
        if re.fullmatch(r"\d{1,3}[、.]?", previous):
            following = _next_heading_text(lines, previous_index)
            if following and following[0] == index:
                return re.sub(r"[、.]$", "", previous), 1, following[1]
        break
    return None


def _heading_depth_at(lines: list[str], index: int) -> int | None:
    info = _heading_info(lines, index)
    return info[1] if info else None


_INVESTMENT_CONTAINER_ALIASES = frozenset({"投资组合报告", "基金的投资组合报告", "基金投资组合报告"})


def _rule_search_aliases(
    rule_text: str, execution_plan: dict[str, Any] | None = None, *, role: str | None = None,
) -> list[str]:
    """Use the compiled rule's semantic chapter hints, not chapter-ID code branches."""
    if isinstance(execution_plan, dict):
        search = execution_plan.get("search_intent", {})
        role_sections = search.get("preferred_sections_by_role", {}) if isinstance(search, dict) else {}
        candidates = [execution_plan.get("display_title"), search.get("target_description"),
                      *(search.get("preferred_sections", []) if isinstance(search, dict) else []),
                      *(role_sections.get(role, []) if role and isinstance(role_sections, dict) else [])]
        aliases = list(dict.fromkeys(
            value.strip() for value in candidates
            if isinstance(value, str) and value.strip()
        ))
        if execution_plan.get("rule_scope") == "investment":
            specific = [alias for alias in aliases if alias not in _INVESTMENT_CONTAINER_ALIASES]
            if specific:
                return specific
        return aliases
    return []


def _execution_scope(execution_plans: dict[str, dict[str, Any]] | None) -> str:
    if isinstance(execution_plans, dict):
        for plan in execution_plans.values():
            scope = plan.get("rule_scope") if isinstance(plan, dict) else None
            if isinstance(scope, str) and scope:
                return scope
    return "investment"


def _rule_definitions(
    execution_plans: dict[str, dict[str, Any]] | None = None, *, scope: str | None = None,
) -> list[dict[str, Any]]:
    """Build the active rule set from Markdown files and their validated plans."""
    scope = scope or _execution_scope(execution_plans)
    if execution_plans is None:
        _, _, definitions = load_investment_rule_definitions(scope=scope)
        return definitions
    result = []
    directory = Path(__file__).resolve().parents[1] / "rules" / scope
    paths = {
        _stable_rule_identity(scope, path.name): path
        for path in directory.glob("*.md") if not path.name.startswith("common_")
    }
    for rule_id, plan in execution_plans.items():
        path = paths.get(rule_id)
        if path is None:
            raise ValueError(f"RULE_PLAN_WITHOUT_MARKDOWN_SOURCE: {rule_id}")
        fields = {
            item["field"]: item["label"]
            for item in plan.get("comparison", {}).get("fields", [])
            if isinstance(item, dict) and isinstance(item.get("field"), str)
            and isinstance(item.get("label"), str)
        }
        result.append({"rule_id": rule_id, "title": plan.get("display_title") or path.stem,
                       "file": path, "fields": fields})
    return result


def _without_image_ocr(markdown: str) -> str:
    return re.sub(
        r"(?ms)^<!-- image-ocr-start: ([^\n]+) -->\n.*?^<!-- image-ocr-end: \1 -->\n?",
        "",
        markdown,
    )


def _anydoc_sections(
    markdown: str, rule_texts: dict[str, str],
    execution_plans: dict[str, dict[str, Any]] | None = None,
    *, scope: str | None = None, role: str | None = None,
) -> dict[str, str]:
    """Prefer source tables over image OCR copies when both describe a section."""
    native = _without_image_ocr(markdown)
    sections = _sections_from_markdown(native, rule_texts, execution_plans, scope=scope, role=role)
    needs_enrichment = {key for key in rule_texts if not markdown_rows(sections.get(key, ""))}
    if native != markdown and needs_enrichment:
        enriched = _sections_from_markdown(markdown, rule_texts, execution_plans, scope=scope, role=role)
        for key in needs_enrichment:
            content = enriched.get(key, "")
            if content and (not sections.get(key) or markdown_rows(content)):
                sections[key] = content
    return sections


def _sections_from_markdown(
    markdown: str, rule_texts: dict[str, str],
    execution_plans: dict[str, dict[str, Any]] | None,
    *, scope: str | None, role: str | None,
) -> dict[str, str]:
    """Group each complete section, excluding TOC hits and the next peer."""
    scope = scope or _execution_scope(execution_plans)
    if execution_plans is None:
        _, execution_plans, _ = load_investment_rule_definitions(scope=scope)
    lines = markdown.splitlines()
    candidates: list[tuple[int, int, int, str]] = []
    rules = _rule_definitions(execution_plans, scope=scope)
    rule_aliases = {
        rule["rule_id"]: _rule_search_aliases(
            rule_texts[rule["rule_id"]], (execution_plans or {}).get(rule["rule_id"]), role=role,
        )
        for rule in rules
    }
    for rule_id, aliases in rule_aliases.items():
        for index, line in enumerate(lines):
            for span in _heading_alias_spans(lines, index, aliases):
                start = 0 if parse_heading(line) else span[0]
                candidates.append((index, start, span[1], rule_id))
    if scope == "investment" and candidates:
        toc_re = re.compile(r"(?:\.{3,}|…{2,}|\u2026{2,})\s*\d+\s*$")
        portfolio_headings = [
            idx
            for idx, line in enumerate(lines)
            if parse_heading(line)
            and "投资组合报告" in line
            and "附注" not in line
            and not toc_re.search(line.strip())
        ]
        rich = [h for h in portfolio_headings if len({c[3] for c in candidates if c[0] >= h}) >= 2]
        eligible = rich or [h for h in portfolio_headings if any(c[0] >= h for c in candidates)]
        if eligible:
            portfolio_start = eligible[-1]
            filtered = [c for c in candidates if c[0] >= portfolio_start]
            if filtered:
                candidates = filtered

    def score(candidate: tuple[int, int, int, str]) -> int:
        index, offset, _, rule_id = candidate
        plan = (execution_plans or {}).get(rule_id)
        end = min(len(lines), index + SECTION_SCORE_LOOKAHEAD + 1)
        depth = _heading_depth_at(lines, index)
        if depth is not None:
            for next_index in range(index + 1, end):
                next_depth = _heading_depth_at(lines, next_index)
                if next_depth is not None and (
                    next_depth <= depth or not _heading_alias_spans(lines, next_index, rule_aliases[rule_id])
                ):
                    end = next_index
                    break
        window = lines[index][offset:] + "\n" + "\n".join(lines[index + 1:end])
        table_lines = len(markdown_rows(window))
        aliases = _header_aliases(plan)
        compact_window = _normal(window)
        recognized_headers = sum(
            1 for values in aliases.values()
            if any(_normal(value) in compact_window for value in values)
        )
        contents_penalty = CONTENTS_LINE_PENALTY if re.search(
            r"(?:\.{3,}|…{2,}|\u2026{2,})\s*\d+\s*$", lines[index][offset:]
        ) else 0
        return table_lines + recognized_headers * 3 - contents_penalty

    def heading_number(candidate: tuple[int, int, int, str]) -> str | None:
        info = _heading_info(lines, candidate[0])
        return info[0] if info and info[0].isdigit() else None

    alias_rule_counts = Counter(
        compact_alias
        for aliases in rule_aliases.values()
        for alias in aliases
        if (compact_alias := _compact_with_offsets(alias)[0])
    )
    shared_aliases = {alias for alias, count in alias_rule_counts.items() if count > 1}
    selected: dict[str, list[tuple[int, int, int, str]]] = {}
    for rule in rules:
        options = [candidate for candidate in candidates if candidate[3] == rule["rule_id"]]
        if options:
            aliases = rule_aliases[rule["rule_id"]]
            specificity = {
                candidate: _heading_alias_specificity(
                    lines, candidate[0], aliases, shared_aliases=shared_aliases,
                )
                for candidate in options
            }
            fields = (execution_plans or {})[rule["rule_id"]]["comparison"]["fields"]
            if fields and all(field.get("operation") == "semantic" for field in fields):
                ordered_options = sorted(options)
                numbers = {
                    candidate: re.sub(r"[、.]+$", "", str((_heading_info(lines, candidate[0]) or ("",))[0]))
                    for candidate in ordered_options
                }
                options = [
                    candidate for candidate in ordered_options
                    if not any(
                        prior[0] < candidate[0] and numbers[prior]
                        and not (specificity[prior] < 100 and specificity[candidate] >= 100)
                        and numbers[candidate].startswith((numbers[prior] + ".", numbers[prior] + "、"))
                        for prior in ordered_options
                    )
                ]
            if scope == "historical_performance" and role == "periodic_report":
                plan = (execution_plans or {}).get(rule["rule_id"]) or {}
                role_hints = (
                    (plan.get("search_intent") or {}).get("preferred_sections_by_role") or {}
                ).get(role) or aliases
                picked: list[tuple[int, int, int, str]] = []
                seen_lines: set[int] = set()
                for hint in role_hints:
                    hint_opts = [
                        c for c in options
                        if _heading_alias_spans(lines, c[0], [hint]) and score(c) >= 0
                    ]
                    if not hint_opts:
                        continue
                    best_hint = max(hint_opts, key=lambda c: (score(c), -c[0]))
                    if best_hint[0] not in seen_lines:
                        seen_lines.add(best_hint[0])
                        picked.append(best_hint)
                if picked:
                    selected[rule["rule_id"]] = picked
                    continue
            structural_specific = [
                candidate for candidate in options
                if _heading_depth_at(lines, candidate[0]) is not None
                and specificity[candidate] >= 100
            ]
            if structural_specific:
                options = [
                    candidate for candidate in options
                    if not (
                        _heading_depth_at(lines, candidate[0]) is None
                        and _parenthesized_subheading(lines[candidate[0]])
                        and any(parent[0] < candidate[0] <= parent[0] + 25 for parent in structural_specific)
                    )
                ]
            most_specific = max(specificity[candidate] for candidate in options)
            options = [candidate for candidate in options if specificity[candidate] == most_specific]
            best_score = max(score(candidate) for candidate in options)
            if best_score >= 0:
                # Keep a nearby parent section heading when its child heading
                # scores marginally higher because the table begins below it.
                plausible = [
                    candidate for candidate in options
                    if score(candidate) >= best_score - SECTION_PARENT_SCORE_TOLERANCE
                ]
                plausible.sort(key=lambda candidate: (candidate[0], candidate[1]))
                shallowest = min(
                    (_heading_depth_at(lines, candidate[0]) or _heading_depth(lines[candidate[0]][candidate[1]:]) or 99)
                    for candidate in plausible
                )
                parent_candidates = [
                    candidate for candidate in plausible
                    if (_heading_depth_at(lines, candidate[0]) or _heading_depth(lines[candidate[0]][candidate[1]:]) or 99) == shallowest
                ]
                if shallowest < 99:
                    parent_number = heading_number(parent_candidates[0])
                    if parent_number:
                        parent_prefix = parent_number
                        # A selected parent heading owns all child sections;
                        # otherwise retain sibling module headings under one
                        # numbered parent (for example index and active lists).
                        descendants = [
                            candidate for candidate in plausible
                            if (number := heading_number(candidate)) and number.startswith(parent_prefix + ".")
                        ]
                        selected[rule["rule_id"]] = [parent_candidates[0]] if descendants else [
                            candidate for candidate in plausible
                            if (number := heading_number(candidate))
                            and number.rsplit(".", 1)[0] == parent_prefix.rsplit(".", 1)[0]
                            and (_heading_depth_at(lines, candidate[0]) or _heading_depth(lines[candidate[0]][candidate[1]:]) or 99) == shallowest
                        ]
                        if not selected[rule["rule_id"]]:
                            selected[rule["rule_id"]] = [parent_candidates[0]]
                    else:
                        selected[rule["rule_id"]] = [parent_candidates[0]]
                else:
                    selected[rule["rule_id"]] = [plausible[0]]
            else:
                selected[rule["rule_id"]] = [max(options, key=lambda candidate: (candidate[0], candidate[1]))]

    ordered = sorted(candidate for group in selected.values() for candidate in group)
    sections: dict[str, str] = {}
    gathered: dict[str, list[str]] = {}
    for start_line, start_offset, _, rule_id in ordered:
        prefix = lines[start_line][:start_offset]
        depth = _heading_depth_at(lines, start_line) or _heading_depth(lines[start_line][start_offset:]) or _heading_depth(prefix)
        start_paren = _parenthesized_subheading(lines[start_line])
        if depth is None and start_paren:
            depth = 2
        boundaries = [(line_no,offset) for line_no,offset,_,other_id in ordered
                      if other_id!=rule_id and (line_no,offset)>(start_line,start_offset)]
        start_info = _heading_info(lines, start_line)
        for index in range(start_line+1,len(lines)):
            candidate_depth = _heading_depth_at(lines, index)
            if candidate_depth is not None and depth is not None and candidate_depth<=depth:
                candidate_info = _heading_info(lines, index)
                if (start_info and "." in start_info[0]
                        and candidate_info and candidate_info[0].endswith("、")):
                    continue
                boundaries.append((index,0))
                break
        end_line,end_offset = min(boundaries,default=(len(lines),0))
        content = lines[start_line][start_offset:]
        if end_line == start_line:
            content = lines[start_line][start_offset:end_offset]
            if end_line + 1 < len(lines):
                content += "\n" + "\n".join(lines[end_line + 1:])
        else:
            content += "\n" + "\n".join(lines[start_line + 1:end_line])
            if end_offset:
                content += "\n" + lines[end_line][:end_offset]
        content = re.sub(r"\s*(?:<u>\s*)?(?:\*\*)?\d+(?:\.\d+)*(?:、)?(?:\*\*)?(?:</u>)?\s*$", "", content)
        gathered.setdefault(rule_id, []).append(content.strip())
    for rule_id, chunks in gathered.items():
        sections[rule_id] = "\n\n".join(chunk for chunk in chunks if chunk)
    return sections


def _physical_pages_in_markdown(section: str, pages: list[dict[str, Any]]) -> set[int]:
    """Map AnyDoc's printed footers and post-footer continuation to PDF pages."""
    explicit = {int(n) for marker in re.findall(r'<!-- source-pages: ([\d,]+) -->', section) for n in marker.split(',')}
    if explicit:
        return explicit & {int(p["page"]) for p in pages}
    printed_numbers = {
        int(match.group(1))
        for match in re.finditer(r"第\s*(\d+)\s*页(?:\s*共\s*\d+\s*页)?", section)
    }
    page_numbers: set[int] = set()
    for page in pages:
        physical_text = unicodedata.normalize("NFKC", page["text"])
        for match in re.finditer(r"第\s*(\d+)\s*页(?:\s*共\s*\d+\s*页)?", physical_text):
            if int(match.group(1)) in printed_numbers:
                page_numbers.add(int(page["page"]))
                if int(page["page"]) < len(pages):
                    page_numbers.add(int(page["page"]) + 1)
                break
    return page_numbers


def _chapter_contexts(
    sections: dict[str, str],
    pages: list[dict[str, Any]],
    rule_texts: dict[str, str],
    execution_plans: dict[str, dict[str, Any]] | None = None,
    *, scope: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Assemble module content before extraction while retaining physical source blocks."""
    scope = scope or _execution_scope(execution_plans)
    if execution_plans is None:
        _, execution_plans, _ = load_investment_rule_definitions(scope=scope)
    contexts: dict[str, dict[str, Any]] = {}
    for rule in _rule_definitions(execution_plans, scope=scope):
        rule_id = rule["rule_id"]
        section = sections.get(rule_id, "")
        if not section:
            continue

        page_numbers = _physical_pages_in_markdown(section, pages)
        plan = (execution_plans or {}).get(rule_id)
        aliases = _rule_search_aliases(rule_texts[rule_id], plan)
        # Printed page footers are the primary mapping. A matching heading is a
        # useful fallback when a parser omits the footer from its Markdown.
        if not page_numbers:
            header_terms = [
                alias
                for values in _header_aliases(plan).values()
                for alias in values
            ]
            page_scores = []
            for page in pages:
                text = _normal(page["text"])
                if any(_normal(alias) in text for alias in aliases if alias):
                    header_score = sum(_normal(term) in text for term in header_terms if term)
                    page_scores.append((header_score, int(page["page"])))
            if page_scores:
                best_score = max(score for score, _ in page_scores)
                best_pages = [number for score, number in page_scores if score == best_score]
                page_numbers.update(best_pages if best_score else [max(best_pages)])
        # Markdown rows retain cell order even when PDF text wraps or interleaves cells.
        # Unique row anchors also locate continuation pages without printed footers.
        page_texts = {int(page["page"]): _normal(page["text"]) for page in pages}
        for cells in markdown_rows(section):
            tokens = [_normal(cell) for cell in cells if _normal(cell)]
            if len(tokens) < 2 or not any(len(token) >= 3 and normalize_numeric(token)["kind"] == "UNRESOLVED" for token in tokens):
                continue
            hits = [number for number, text in page_texts.items() if all(token in text for token in tokens)]
            if len(hits) == 1:
                page_numbers.add(hits[0])
        # Paragraph anchors cover chapters whose continuation is prose, not a table.
        for line in section.splitlines():
            if "|" in line:
                continue
            text = _normal(re.sub(r"</?[^>]+>|[*#`]", "", line))
            if len(text) < 16:
                continue
            hits = [number for number, page_text in page_texts.items() if text in page_text]
            if len(hits) == 1:
                page_numbers.add(hits[0])
        source_pages = []
        for page in pages:
            if int(page["page"]) not in page_numbers:
                continue
            blocks = page.get("blocks") or [{"bbox": None, "text": page["text"]}]
            source_pages.append({
                "physical_page": int(page["page"]),
                "blocks": [
                    {"bbox": block.get("bbox"), "text": block.get("text", "")}
                    for block in blocks
                    if str(block.get("text", "")).strip()
                ],
            })
        contexts[rule_id] = {
            "section_markdown": section,
            "physical_pages": source_pages,
        }
    return contexts


def _format_chapter_contexts(contexts: dict[str, dict[str, Any]]) -> str:
    """Render complete section structure first, then page-addressable source blocks."""
    rendered = []
    for rule_id, context in contexts.items():
        source_pages = []
        for page in context["physical_pages"]:
            blocks = "\n".join(
                f"[SOURCE BLOCK] {block['text']}"
                for block in page["blocks"]
            )
            source_pages.append(f"[PHYSICAL PAGE {page['physical_page']}]\n{blocks}")
        source_page_text = "\n\n".join(source_pages)
        rendered.append(
            f"【章节：{rule_id}】\n"
            "[章节归集内容，包含跨页正文、表格和表注；先依据本模块规则分类]\n"
            f"{context['section_markdown']}\n"
            "[章节对应的 PDF 原文区块，仅用于逐字引用与物理页码核验]\n"
            f"{source_page_text}"
        )
    return "\n\n".join(rendered)


def _normal(value: Any) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or ""))).casefold()


def _model_scalar(value: Any) -> tuple[str | None, bool]:
    """Normalize a model identity value without ever stringifying a JSON object."""
    wrapped = isinstance(value, dict)
    if wrapped:
        value = value.get("raw_text")
    if value is None:
        return None, wrapped
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None, wrapped
    return str(value).strip(), wrapped


def _read_pdf(
    content: bytes, filename: str, *, pages_cache: dict[str, list[dict[str, Any]]] | None = None,
) -> tuple[Any, list[dict[str, Any]]]:
    try:
        document = fitz.open(stream=content, filetype="pdf")
    except Exception as exc:
        raise ValueError(f"PDF_INVALID: {filename}: {exc}") from exc
    if document.is_encrypted:
        document.close()
        raise ValueError(f"PDF_ENCRYPTED: {filename}")
    if document.page_count == 0:
        document.close()
        raise ValueError(f"PDF_EMPTY: {filename}")
    if document.page_count > MAX_PDF_PAGES:
        document.close()
        raise ValueError(f"PDF_TOO_MANY_PAGES: {filename}: {MAX_PDF_PAGES}")
    cache_key = hashlib.sha256(content).hexdigest() if pages_cache is not None else None
    if cache_key is not None and cache_key in pages_cache:
        pages = [
            {
                **page,
                "blocks": [
                    {**block, "bbox": list(block["bbox"])}
                    for block in page.get("blocks", [])
                ],
            }
            for page in pages_cache[cache_key]
        ]
        return document, pages
    pages: list[dict[str, Any]] = []
    for index, page in enumerate(document, start=1):
        text = page.get_text("text", sort=True) or ""
        text_blocks = page.get_text("blocks", sort=True) or []
        pages.append({
            "page": index,
            "text": text,
            "blocks": [
                {"bbox": [float(value) for value in block[:4]], "text": str(block[4] or "")}
                for block in text_blocks
                if len(block) >= 5 and str(block[4] or "").strip()
            ],
            "width": float(page.rect.width),
            "height": float(page.rect.height),
        })
    if not any(item["text"].strip() for item in pages):
        document.close()
        raise ValueError(f"PDF_NO_EXTRACTABLE_TEXT: {filename}; OCR is not enabled")
    if cache_key is not None:
        pages_cache[cache_key] = [
            {
                **page,
                "blocks": [
                    {**block, "bbox": list(block["bbox"])}
                    for block in page.get("blocks", [])
                ],
            }
            for page in pages
        ]
    return document, pages


def _candidate_pages(
    pages: list[dict[str, Any]], rule_texts: dict[str, str],
    execution_plans: dict[str, dict[str, Any]] | None = None,
) -> set[int]:
    if execution_plans is None:
        _, execution_plans, _ = load_investment_rule_definitions()
    selected = {1, 2, 3, len(pages)}
    for rule in _rule_definitions(execution_plans):
        rule_id = rule["rule_id"]
        text = rule_texts[rule_id]
        plan = (execution_plans or {}).get(rule_id)
        aliases = _rule_search_aliases(text, plan)
        module_matches = []
        for page in pages:
            folded = _normal(page["text"])
            if any(_normal(alias) in folded for alias in aliases if alias):
                module_matches.append(page["page"])
        if not module_matches:
            header_terms = [
                alias for values in _header_aliases(plan).values()
                for alias in values if alias
            ]
            clues = list(dict.fromkeys([*aliases, *header_terms]))
            scores = [
                (sum(_normal(clue) in _normal(page["text"]) for clue in clues), page["page"])
                for page in pages
            ]
            best_score = max((score for score, _ in scores), default=0)
            if best_score >= 2:
                module_matches = [number for score, number in scores if score == best_score]
        for page_num in module_matches:
            selected.update(range(max(1, page_num - 1), min(len(pages), page_num + 1) + 1))
    return selected


def _json_object(text: str) -> dict[str, Any]:
    value = text.strip()
    if value.startswith("```"):
        value = re.sub(r"^```(?:json)?\s*|\s*```$", "", value, flags=re.IGNORECASE)
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        start = value.find("{")
        if start < 0:
            raise ValueError("AI_INVALID_JSON: no JSON object returned")
        parsed = None
        depth = 0
        quoted = False
        escaped = False
        end = -1
        for index, char in enumerate(value[start:], start=start):
            if quoted:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    quoted = False
                continue
            if char == '"':
                quoted = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    end = index + 1
                    break
        if end < 0:
            raise ValueError("AI_INVALID_JSON: incomplete JSON object")
        parsed = json.loads(value[start:end])
    if not isinstance(parsed, dict):
        raise ValueError("AI_INVALID_JSON: top-level value must be an object")
    return parsed


def _json_object_after_key(text: str, key: str) -> dict[str, Any] | None:
    """Read a complete object value even when a later part of the response is malformed."""
    match = re.search(rf'"{re.escape(key)}"\s*:\s*\{{', text)
    if not match:
        return None
    start = text.find("{", match.start())
    depth = 0
    quoted = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
            continue
        if char == '"':
            quoted = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    value = json.loads(text[start:index + 1])
                except json.JSONDecodeError:
                    return None
                return value if isinstance(value, dict) else None
    return None


def _module_retry_schema(rule: dict[str, Any]) -> dict[str, Any]:
    dynamic_fields = _row_identity_keys(rule)
    row = {
        "row_label": "原文行名",
        "row_key": "可选稳定键",
        "row_page": 1,
        "row_quote": "覆盖行名和规则声明身份字段的连续原文",
    }
    for key in dynamic_fields:
        if key not in row:
            row[key] = None
    example_fields = {
        field: {"raw_text": "原文值", "unit": "原文单位", "page": 1, "quote": "含原文值的连续原文"}
        for field in rule["fields"]
    }
    row["fields"] = example_fields
    return {
        "rule_id": rule["rule_id"],
        "found": True,
        "applicability": {
            "status": "APPLICABLE | NOT_APPLICABLE | UNCERTAIN",
            "page": 1,
            "quote": "若模块明确不适用，填写支持判断的连续原文；否则为 null",
        },
        "scope": {},
        "rows": [row],
    }


def _row_identity_keys(rule: dict[str, Any]) -> list[str]:
    """Return protocol fields plus identity/scope fields declared by the rule plan."""
    matching = rule.get("row_matching", {})
    if not isinstance(matching, dict):
        matching = {}
    return list(dict.fromkeys([
        "row_key", "row_id", "row_label", "parent_key",
        *matching.get("identity_fields", []),
        *matching.get("fallback_identity_fields", []),
        *matching.get("scope_fields", []),
        *matching.get("hierarchy_fields", []),
        *matching.get("identity_headers", {}).keys(),
    ]))


def _contains(haystack: str, needle: str) -> bool:
    return bool(_normal(needle)) and _normal(needle) in _normal(haystack)


def _rect_array(rect: fitz.Rect) -> list[float]:
    return [round(float(rect.x0), 2), round(float(rect.y0), 2), round(float(rect.x1), 2), round(float(rect.y1), 2)]


def _header_aliases(execution_plan: dict[str, Any]) -> dict[str, list[str]]:
    """Resolve PDF table headers only from the validated generated plan."""
    if not isinstance(execution_plan, dict):
        raise ValueError("RULE_EXECUTION_PLAN_REQUIRED: 表格列语义必须来自当前规则执行计划")
    aliases: dict[str, list[str]] = {}
    matching = execution_plan.get("row_matching", {})
    identity_headers = matching.get("identity_headers", {}) if isinstance(matching, dict) else {}
    if isinstance(identity_headers, dict):
        aliases.update({key: values for key, values in identity_headers.items() if isinstance(values, list)})
    comparison = execution_plan.get("comparison", {})
    fields = comparison.get("fields", []) if isinstance(comparison, dict) else []
    if isinstance(fields, list):
        for field in fields:
            if isinstance(field, dict) and isinstance(field.get("field"), str):
                values = field.get("source_headers", [])
                if isinstance(values, list):
                    aliases[field["field"]] = values
    return aliases


def _rule_for_execution_plan(rule: dict[str, Any], execution_plan: dict[str, Any] | None) -> dict[str, Any]:
    """Adapt declarative fields to the existing evidence pipeline without rule-ID branches."""
    if not isinstance(execution_plan, dict):
        raise ValueError(f"RULE_EXECUTION_PLAN_REQUIRED: {rule.get('rule_id', '<unknown>')}")
    comparison = execution_plan.get("comparison", {})
    row_matching = execution_plan.get("row_matching", {})
    fields = comparison.get("fields", []) if isinstance(comparison, dict) else []
    field_labels = {
        item["field"]: item["label"]
        for item in fields
        if isinstance(item, dict) and isinstance(item.get("field"), str) and isinstance(item.get("label"), str)
    }
    if not field_labels:
        raise ValueError(f"RULE_PLAN_HAS_NO_COMPARISON_FIELDS: {execution_plan.get('rule_identity')}")
    field_operations = {
        item["field"]: item["operation"]
        for item in fields
        if isinstance(item, dict) and isinstance(item.get("field"), str)
        and isinstance(item.get("operation"), str)
    }
    return {**rule, "rule_id": execution_plan["rule_identity"],
            "title": execution_plan["display_title"], "fields": field_labels,
            "field_operations": field_operations,
            "row_matching": row_matching if isinstance(row_matching, dict) else {}}


def _collect_tables(document: Any, page_numbers: set[int]) -> dict[int, list[dict[str, Any]]]:
    result: dict[int, list[dict[str, Any]]] = {}
    for page_number in sorted(page_numbers):
        page = document[page_number - 1]
        try:
            tables = page.find_tables().tables
        except Exception:
            tables = []
        records = []
        for table in tables:
            try:
                matrix = table.extract()
                columns = int(table.col_count)
                cells_by_row = [list(row.cells) for row in table.rows]
                table_bbox = fitz.Rect(table.bbox)
            except Exception:
                continue
            if matrix and columns > 0:
                nearby_unit_context = []
                # PyMuPDF may merge the unit caption and the table body into a
                # single text block. The merged block then extends below the
                # table top, so block-level distance checks miss a caption
                # that is visibly just above the table. Inspect text lines to
                # keep the spatial association while avoiding page-wide text.
                try:
                    text_blocks = page.get_text("dict").get("blocks", [])
                    for block in text_blocks:
                        for line in block.get("lines", []):
                            text = "".join(
                                str(span.get("text") or "") for span in line.get("spans", [])
                            ).strip()
                            if not text:
                                continue
                            line_rect = fitz.Rect(line["bbox"])
                            vertical_gap = table_bbox.y0 - line_rect.y1
                            horizontal_overlap = (
                                min(table_bbox.x1, line_rect.x1) - max(table_bbox.x0, line_rect.x0)
                            )
                            if 0 <= vertical_gap <= 48 and horizontal_overlap > 0:
                                nearby_unit_context.append((vertical_gap, text))
                except (AttributeError, KeyError, TypeError, ValueError):
                    # Keep compatibility with lightweight page adapters that
                    # expose only PyMuPDF's block-level text interface.
                    for block in page.get_text("blocks"):
                        if len(block) < 5 or not str(block[4]).strip():
                            continue
                        block_rect = fitz.Rect(block[:4])
                        vertical_gap = table_bbox.y0 - block_rect.y1
                        horizontal_overlap = min(table_bbox.x1, block_rect.x1) - max(table_bbox.x0, block_rect.x0)
                        if 0 <= vertical_gap <= 48 and horizontal_overlap > 0:
                            nearby_unit_context.append((vertical_gap, str(block[4]).strip()))
                unit_context = " ".join(text for _, text in sorted(nearby_unit_context))
                records.append({
                    "matrix": matrix,
                    "columns": columns,
                    "cells_by_row": cells_by_row,
                    "page_width": float(page.rect.width),
                    "unit_context": unit_context,
                })
        result[page_number] = records
    return result
def _table_bbox(
    tables: dict[int, list[dict[str, Any]]],
    header_maps: dict[str, dict[int, dict[int, dict[str, int]]]],
    page_number: int,
    rule_id: str,
    row_label: str,
    raw_value: str,
    field_key: str | None,
) -> list[float] | None:
    matches: list[fitz.Rect] = []
    page_maps = header_maps.get(rule_id, {}).get(page_number, {})
    for table_index, table in enumerate(tables.get(page_number, [])):
        mapping = page_maps.get(table_index)
        if not mapping or (field_key is not None and field_key not in mapping):
            continue
        matrix = table["matrix"]
        for row_index, row in enumerate(matrix):
            if not any(_normal(cell) == _normal(row_label) for cell in row if cell is not None):
                continue
            row_cells = table["cells_by_row"][row_index]
            if field_key is not None:
                column_index = resolve_data_columns(table, mapping, row_index, rule_id).get(field_key)
                if column_index is None:
                    continue
                if column_index >= len(row) or not _cell_matches(row[column_index], raw_value):
                    continue
                if column_index < len(row_cells) and row_cells[column_index] is not None:
                    matches.append(fitz.Rect(row_cells[column_index]))
            else:
                row_rects = [fitz.Rect(cell) for cell in row_cells if cell is not None]
                if row_rects:
                    matches.append(fitz.Rect(
                        min(rect.x0 for rect in row_rects),
                        min(rect.y0 for rect in row_rects),
                        max(rect.x1 for rect in row_rects),
                        max(rect.y1 for rect in row_rects),
                    ))
    return _rect_array(matches[0]) if len(matches) == 1 else None


# This is a document-layout matching parameter, not a business rule. Keep it
# with the table geometry implementation so prose edits cannot silently alter
# cross-page table association.
CROSS_PAGE_COLUMN_BOUNDARY_TOLERANCE = 0.015


def _cross_page_column_tolerance(_rule_text: str | None = None) -> float:
    """Return the parser's layout tolerance; retained arg is compatibility-only."""
    return CROSS_PAGE_COLUMN_BOUNDARY_TOLERANCE


def _common_rule_text(scope: str) -> str:
    """Load all public Markdown rules without assuming a fixed filename."""
    directory = Path(__file__).resolve().parents[1] / "rules" / scope
    return "\n\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(directory.glob("common_*.md"))
    )


def capture_investment_rule_snapshot(scope: str = "investment") -> dict[str, Any]:
    """Capture one immutable execution bundle for a comparison task."""
    rule_texts, execution_plans, _ = load_investment_rule_definitions(scope=scope)
    common_rules = _common_rule_text(scope)
    return {
        **capture_rule_set(scope),
        "rule_texts": rule_texts,
        "execution_plans": execution_plans,
        "common_rules": common_rules,
    }


def _table_header_text(value: Any) -> str:
    # Remove circled footnote markers before NFKC converts them to digits, then
    # strip trailing column-index annotations like "(1)" or "（3）" while
    # preserving formula headers such as "(1)-(3)".
    cleaned = re.sub(r"[①-⑳㉑-㉟㊱-㊿]+$", "", str(value or "").strip())
    cleaned = re.sub(r"(?<=[\u3400-\u9fffA-Za-z%％‰])\s*[（(]\s*\d{1,2}\s*[)）]\s*$", "", cleaned)
    return _normal(cleaned)


def _header_column_maps(
    tables: dict[int, list[dict[str, Any]]],
    aliases_by_rule: dict[str, dict[str, list[str]]],
    *,
    required_fields_by_rule: dict[str, set[str]],
    column_tolerance: float,
) -> dict[str, dict[int, dict[int, dict[str, int]]]]:
    maps: dict[str, dict[int, dict[int, dict[str, int]]]] = {}
    for rule_id, aliases in aliases_by_rule.items():
        maps[rule_id] = {}
        # Header mapping only establishes candidate value columns. Whether a
        # candidate table belongs to this chapter is checked later against its
        # source rows and the complete chapter text. Semantic row keys do not
        # necessarily have a physical identity column in the PDF.
        required = required_fields_by_rule.get(rule_id, set())
        header_tables: dict[int, set[int]] = {}
        for page_number in sorted(tables):
            records = tables[page_number]
            for table_index, table in enumerate(records):
                columns = table["columns"]
                header_fragments = [
                    [_table_header_text(row[col]) for row in table["matrix"][:3] if col < len(row)]
                    for col in range(columns)
                ]
                candidates: dict[str, dict[int, int]] = {}
                for key, terms in aliases.items():
                    labels = [label for term in terms if (label := _table_header_text(term))]
                    scores: dict[int, int] = {}
                    for col, fragments in enumerate(header_fragments):
                        header_text = "".join(fragments)
                        prefixes = ["".join(fragments[:index]) for index in range(1, len(fragments) + 1)]
                        matches = [
                            len(label) * 100
                            + (100_000 if any(value.endswith(label) for value in prefixes) else 0)
                            + max(0, len(labels) - alias_index)
                            for alias_index, label in enumerate(labels)
                            if label in header_text
                        ]
                        if matches:
                            scores[col] = max(matches)
                    candidates[key] = scores

                # Resolve overlapping aliases as one table-level assignment.
                # A weak alias for one field must not steal the column that is
                # the only valid match for another field. If the best mapping
                # is ambiguous, fail closed and leave the table unmapped.
                required_fields_order = sorted(required.intersection(candidates))
                assignments: list[tuple[int, dict[str, int]]] = []

                def assign(index: int, used: set[int], chosen: dict[str, int], score: int) -> None:
                    if index >= len(required_fields_order):
                        assignments.append((score, chosen.copy()))
                        return
                    field = required_fields_order[index]
                    for col, strength in candidates[field].items():
                        if col not in used:
                            chosen[field] = col
                            assign(index + 1, used | {col}, chosen, score + strength)
                            chosen.pop(field, None)

                assign(0, set(), {}, 0)
                mapping: dict[str, int] = {}
                if required_fields_order and assignments:
                    best_score = max(score for score, _ in assignments)
                    best = [value for score, value in assignments if score == best_score]
                    if len(best) == 1:
                        mapping.update(best[0])
                optional_owners: dict[int, list[tuple[str, int]]] = {}
                for key, scores in candidates.items():
                    if key in mapping:
                        continue
                    available = {col: score for col, score in scores.items() if col not in mapping.values()}
                    if not available:
                        continue
                    strength = max(available.values())
                    best = [col for col, score in available.items() if score == strength]
                    if len(best) == 1:
                        optional_owners.setdefault(best[0], []).append((key, strength))
                # Leave ambiguous identity fields to read the cell in context.
                for column, owners in optional_owners.items():
                    score = max(strength for _, strength in owners)
                    keys = [key for key, strength in owners if strength == score]
                    if len(keys) == 1:
                        mapping[keys[0]] = column
                if mapping:
                    header_tables.setdefault(page_number, set()).add(table_index)
                if required.issubset(mapping):
                    maps[rule_id].setdefault(page_number, {})[table_index] = mapping
                    table.setdefault("column_units", {})[rule_id] = {
                        key: column_unit(
                            key,
                            " ".join(str(row[column] or "") for row in table["matrix"][:3] if column < len(row)),
                            str(table.get("unit_context") or ""),
                        )
                        for key, column in mapping.items()
                    }

        # Join page fragments like the PyMuPDF pattern: compare adjacent pages,
        # keep the prior schema, and skip repeated headers on the next fragment.
        # For a missing header, only link the prior page's last table to the
        # next page's first headerless table when their column grids agree.
        ordered_pages = sorted(tables)
        for previous_page, page_number in zip(ordered_pages, ordered_pages[1:]):
            if page_number != previous_page + 1:
                continue
            previous_records = tables[previous_page]
            current_records = tables[page_number]
            previous_maps = maps[rule_id].get(previous_page, {})
            current_maps = maps[rule_id].get(page_number, {})
            previous_candidates = []
            if previous_records:
                index = len(previous_records) - 1
                if index in previous_maps:
                    previous_candidates.append((index, previous_records[index], previous_maps[index]))
            current_candidates = []
            if current_records and 0 not in current_maps and 0 not in header_tables.get(page_number, set()):
                current_candidates.append((0, current_records[0]))
            if previous_candidates and current_candidates:
                previous_index, previous_record, mapping = previous_candidates[0]
                current_index, current_record = current_candidates[0]
                centers = _header_centers(previous_record, mapping)
                if _tables_have_compatible_columns(previous_record, current_record, column_tolerance):
                    maps[rule_id].setdefault(page_number, {})[current_index] = mapping.copy()
                    current_record.setdefault("column_units", {})[rule_id] = previous_record.get("column_units", {}).get(rule_id, {}).copy()
                elif _centers_map_uniquely(current_record, centers):
                    # A PDF table may split its merged header into more grid
                    # cells than the headerless continuation. Preserve the
                    # confirmed semantic x-centers and resolve each continued
                    # body row against its own cell geometry.
                    maps[rule_id].setdefault(page_number, {})[current_index] = mapping.copy()
                    current_record.setdefault("inherited_header_centers", {})[rule_id] = centers
                    current_record.setdefault("column_units", {})[rule_id] = previous_record.get("column_units", {}).get(rule_id, {}).copy()
    return maps


def _table_column_boundaries(
    table: dict[str, Any],
    tolerance: float,
) -> list[tuple[float, float]] | None:
    columns = table.get("columns")
    page_width = table.get("page_width")
    if not columns or not page_width:
        return None
    candidates = []
    for row_cells in table.get("cells_by_row", []):
        if len(row_cells) != columns or any(cell is None for cell in row_cells):
            continue
        rects = [fitz.Rect(cell) for cell in row_cells]
        if any(rect.width <= 0 for rect in rects):
            continue
        boundaries = [(rect.x0 / page_width, rect.x1 / page_width) for rect in rects]
        if all(boundaries[i][1] <= boundaries[i + 1][0] + tolerance for i in range(len(boundaries) - 1)):
            candidates.append(boundaries)
    if not candidates:
        return None
    return candidates[0]


def _tables_have_compatible_columns(
    left: dict[str, Any],
    right: dict[str, Any],
    tolerance: float,
) -> bool:
    if left.get("columns") != right.get("columns"):
        return False
    left_boundaries = _table_column_boundaries(left, tolerance)
    right_boundaries = _table_column_boundaries(right, tolerance)
    if left_boundaries is None or right_boundaries is None or len(left_boundaries) != len(right_boundaries):
        return False
    return all(
        abs(left_edge - right_edge) <= tolerance and abs(left_end - right_end) <= tolerance
        for (left_edge, left_end), (right_edge, right_end) in zip(left_boundaries, right_boundaries)
    )


def _cell_matches(actual: Any, expected: str) -> bool:
    actual_text = str(actual or "").strip()
    if not actual_text:
        return False
    actual_number = normalize_numeric(actual_text)
    expected_number = normalize_numeric(expected)
    if actual_number["kind"] in {"NUMBER", "DASH"} and expected_number["kind"] in {"NUMBER", "DASH"}:
        return actual_number == expected_number
    return _normal(actual_text) == _normal(expected)


def _referenced_bbox(tables, header_maps, page, rule_id, label, raw_value, field_key, reference):
    if not isinstance(reference, dict):
        return None
    table_index, row_index = reference.get("table"), reference.get("row")
    if type(table_index) is not int or type(row_index) is not int or min(table_index, row_index) < 0:
        return None
    records = tables.get(page, [])
    if table_index >= len(records):
        return None
    table = records[table_index]
    mapping = reference.get("mapping") or header_maps.get(rule_id, {}).get(page, {}).get(table_index)
    if not mapping or row_index >= len(table["matrix"]):
        return None
    row = table["matrix"][row_index]
    if not any(_normal(cell) == _normal(label) for cell in row if cell is not None):
        return None
    cells = table["cells_by_row"][row_index]
    if field_key is not None:
        column = mapping.get(field_key)
        if column is None or column >= len(row) or column >= len(cells) or not _cell_matches(row[column], raw_value):
            return None
        return _rect_array(fitz.Rect(cells[column])) if cells[column] is not None else None
    rects = [fitz.Rect(cell) for cell in cells if cell is not None]
    if not rects:
        return None
    return _rect_array(fitz.Rect(min(rect.x0 for rect in rects), min(rect.y0 for rect in rects),
                                 max(rect.x1 for rect in rects), max(rect.y1 for rect in rects)))




def _matching_table_rows(
    table_cache: dict[int, list[dict[str, Any]]] | None,
    page_number: int,
    quote: str,
    *,
    anchor: str = "",
) -> list[tuple[list[Any], list[Any], str]]:
    if not table_cache or not quote:
        return []
    matches: list[tuple[list[Any], list[Any], str]] = []
    tokens = [_normal(tok) for tok in re.split(r"\s+", quote.strip()) if _normal(tok)]
    tokens_eligible = (
        len(tokens) >= 2
        and sum(len(tok) for tok in tokens) >= 4
        and (max(len(tok) for tok in tokens) >= 3 or any(ch.isdigit() for ch in "".join(tokens)))
    )
    for table in table_cache.get(page_number, []):
        matrix = table.get("matrix") or []
        cells_by_row = table.get("cells_by_row") or []
        for row_idx, row in enumerate(matrix):
            row_joined = " ".join(str(cell or "").strip() for cell in row if cell is not None)
            matched = _contains(row_joined, quote)
            if not matched and row_idx > 0:
                for hdr_count in range(1, min(3, row_idx) + 1):
                    hdr_joined = " ".join(
                        str(cell or "").strip()
                        for hdr_row in matrix[:hdr_count]
                        for cell in hdr_row
                        if cell is not None
                    )
                    if _contains(f"{hdr_joined} {row_joined}", quote):
                        matched = True
                        break
            if matched:
                cells_row = cells_by_row[row_idx] if row_idx < len(cells_by_row) else []
                matches.append((row, cells_row, row_joined))
    if not matches and tokens_eligible:
        for table in table_cache.get(page_number, []):
            matrix = table.get("matrix") or []
            cells_by_row = table.get("cells_by_row") or []
            for row_idx, row in enumerate(matrix):
                row_joined = " ".join(str(cell or "").strip() for cell in row if cell is not None)
                norm_row = _normal(row_joined)
                if norm_row and all(tok in norm_row for tok in tokens):
                    cells_row = cells_by_row[row_idx] if row_idx < len(cells_by_row) else []
                    matches.append((row, cells_row, row_joined))
    if len(matches) > 1 and anchor:
        anchored = [item for item in matches if _contains(item[2], anchor)]
        if anchored:
            matches = anchored
    return matches


def _value_supported_by_quote(quote: str, raw_value: str) -> bool:
    if not quote or not raw_value:
        return False
    if _contains(quote, raw_value):
        return True
    parts = [part.strip() for part in re.split(r"[；;|\t\n]+", raw_value) if part.strip()]
    if len(parts) < 2:
        return False
    norm_quote = _normal(quote)
    cursor = 0
    for part in parts:
        norm_part = _normal(part)
        if not norm_part:
            continue
        pos = norm_quote.find(norm_part, cursor)
        if pos < 0:
            return False
        cursor = pos + len(norm_part)
    return cursor > 0


def _table_has_header_anchor(
    table_cache: dict[int, list[dict[str, Any]]] | None,
    page_number: int,
    cells_row: list[Any],
    anchor: str,
) -> bool:
    if not table_cache or not anchor:
        return False
    for table in table_cache.get(page_number, []):
        matrix = table.get("matrix") or []
        cells_by_row = table.get("cells_by_row") or []
        for row_idx, row in enumerate(matrix):
            c_row = cells_by_row[row_idx] if row_idx < len(cells_by_row) else []
            if c_row == cells_row and row_idx > 0:
                header_rows: list[list[Any]] = []
                for hdr_row in matrix[:min(6, row_idx)]:
                    if header_rows and any(
                        re.search(r"\d[\d,]*\.\d+|\d{1,3}(?:,\d{3})+", str(c or ""))
                        for c in hdr_row
                    ):
                        break
                    header_rows.append(hdr_row)
                if not header_rows:
                    header_rows = matrix[:min(3, row_idx)]
                hdr_joined = " ".join(
                    str(cell or "").strip()
                    for hdr_row in header_rows
                    for cell in hdr_row
                    if cell is not None
                )
                if _contains(hdr_joined, anchor):
                    return True
                max_cols = max((len(r) for r in header_rows), default=0)
                for col_idx in range(max_cols):
                    col_text = "".join(
                        str(r[col_idx] or "").strip()
                        for r in header_rows
                        if col_idx < len(r)
                    )
                    if col_text and _contains(col_text, anchor):
                        return True
    return False


def _kv_table_value_supported(
    quote: str,
    raw_value: str,
    table_cache: dict[int, list[dict[str, Any]]] | None,
    page_number: int,
) -> bool:
    """Verify semicolon-delimited table-row summaries against the row quote and page table headers."""
    if not quote or not raw_value or not table_cache:
        return False
    matches = [item for item in _matching_table_rows(table_cache, page_number, quote) if item[1]]
    if len(matches) != 1:
        return False
    cells_row = matches[0][1]
    row_joined = matches[0][2]
    if _contains(row_joined, raw_value):
        return True
    parts = [part.strip() for part in re.split(r"[；;|\t\n]+", raw_value) if part.strip()]
    if len(parts) < 2:
        return False

    def _matches_haystack(norm_haystack: str) -> bool:
        cursor = 0

        def _find_after(candidate: str) -> int:
            norm_val = _normal(candidate)
            if not norm_val:
                return -1
            pos = norm_haystack.find(norm_val, cursor)
            return pos + len(norm_val) if pos >= 0 else -1

        for part in parts:
            split = re.split(r"[：:]", part, maxsplit=1)
            if len(split) == 2 and split[0].strip() and split[1].strip():
                key, val = split[0].strip(), split[1].strip()
                if _table_has_header_anchor(table_cache, page_number, cells_row, key):
                    next_pos = _find_after(val)
                    if next_pos > cursor:
                        cursor = next_pos
                        continue
                return False

            next_pos = _find_after(part)
            if next_pos > cursor:
                cursor = next_pos
                continue

            matched_pos = -1
            for m in re.finditer(r"[\)）\s]+", part):
                key = part[:m.end()].strip()
                val = part[m.end():].strip()
                if key and val and _table_has_header_anchor(table_cache, page_number, cells_row, key):
                    candidate_pos = _find_after(val)
                    if candidate_pos > cursor:
                        matched_pos = candidate_pos
                        break
            if matched_pos <= cursor:
                return False
            cursor = matched_pos

        return cursor > 0

    norm_quote = _normal(quote)
    if _matches_haystack(norm_quote):
        return True
    norm_row_joined = _normal(row_joined)
    if norm_row_joined and norm_row_joined != norm_quote:
        return _matches_haystack(norm_row_joined)
    return False


def _table_quote_bbox(
    table_cache: dict[int, list[dict[str, Any]]] | None,
    page_number: int,
    quote: str,
    row_label: str,
    raw_value: str,
    field_key: str | None,
) -> list[float] | None:
    matches = [item for item in _matching_table_rows(table_cache, page_number, quote, anchor=row_label) if item[1]]
    if len(matches) != 1:
        return None
    row_values, cells_row, row_joined = matches[0]
    if field_key is None:
        if row_label and not (_contains(row_joined, row_label) or _table_has_header_anchor(table_cache, page_number, cells_row, row_label)):
            return None
        rects = [fitz.Rect(cell) for cell in cells_row if cell is not None]
        if not rects:
            return None
        merged = fitz.Rect(rects[0])
        for rect in rects[1:]:
            merged |= rect
        return _rect_array(merged)
    target = _normal(raw_value)
    if not target:
        return None
    exact_cols = [
        idx for idx, cell in enumerate(row_values)
        if idx < len(cells_row) and cells_row[idx] is not None and _normal(cell) == target
    ]
    cols = exact_cols if exact_cols else [
        idx for idx, cell in enumerate(row_values)
        if idx < len(cells_row) and cells_row[idx] is not None and _contains(str(cell or ""), raw_value)
    ]
    if len(cols) == 1:
        return _rect_array(fitz.Rect(cells_row[cols[0]]))
    if _value_supported_by_quote(row_joined, raw_value) or target == _normal(quote):
        parts = [part.strip() for part in re.split(r"[；;|\t\n\s]+", raw_value) if part.strip()]
        matched_rects = [
            fitz.Rect(cells_row[idx])
            for idx, cell in enumerate(row_values)
            if idx < len(cells_row) and cells_row[idx] is not None
            and any(_contains(str(cell or ""), part) for part in parts)
        ]
        rects = matched_rects or [fitz.Rect(cell) for cell in cells_row if cell is not None]
        if not rects:
            return None
        merged = fitz.Rect(rects[0])
        for rect in rects[1:]:
            merged |= rect
        return _rect_array(merged)
    return None


def _evidence(
    document: Any,
    pages: list[dict[str, Any]],
    source: Any,
    *,
    table_cache: dict[int, list[dict[str, Any]]] | None = None,
    header_maps: dict[str, dict[int, dict[int, dict[str, int]]]] | None = None,
    rule_id: str | None = None,
    row_label: str | None = None,
    field_key: str | None = None,
) -> dict[str, Any]:
    if not isinstance(source, dict):
        return {"page": None, "quote": "", "bbox": None, "page_width": None, "page_height": None, "status": "UNVERIFIED"}
    try:
        page_number = int(source.get("page"))
    except (TypeError, ValueError):
        page_number = 0
    quote = str(source.get("quote") or "").strip()
    if not 1 <= page_number <= len(pages) or not quote:
        return {"page": None, "quote": quote, "bbox": None, "page_width": None, "page_height": None, "status": "UNVERIFIED"}
    page_info = pages[page_number - 1]
    raw_value = str(source.get("raw_text") or "").strip()
    if table_cache is not None and header_maps is not None and rule_id and row_label:
        bbox = _referenced_bbox(table_cache, header_maps, page_number, rule_id, row_label, raw_value,
                                field_key, source.get("source_ref"))
        if bbox:
            return {"page": page_number, "quote": quote, "bbox": bbox, "page_width": page_info["width"],
                    "page_height": page_info["height"], "status": "LOCATED", "source_ref": source["source_ref"]}
        if source.get("source_ref") is not None:
            # A stale row index/table index is not itself proof that the cited
            # value is wrong. Recover only when the existing table map identifies
            # one cell for the exact row label, semantic column and value.
            recovered_bbox = _table_bbox(
                table_cache, header_maps, page_number, rule_id, row_label, raw_value, field_key,
            )
            if recovered_bbox:
                return {"page": page_number, "quote": quote, "bbox": recovered_bbox,
                        "page_width": page_info["width"], "page_height": page_info["height"],
                        "status": "LOCATED", "source_ref_recovered": "unique_row_column_value"}
            return {"page": page_number, "quote": quote, "bbox": None, "page_width": page_info["width"],
                    "page_height": page_info["height"], "status": "UNVERIFIED"}
        if field_key is None:
            # Table row text is often reordered by PDF reading order: wrapped
            # labels can be interleaved with values from neighboring cells.
            # The exact row label and a unique mapped table row are stronger
            # evidence than requiring the model's quote to be contiguous.
            bbox = _table_bbox(table_cache, header_maps, page_number, rule_id, row_label, raw_value, field_key)
            if bbox:
                return {"page": page_number, "quote": quote, "bbox": bbox, "page_width": page_info["width"], "page_height": page_info["height"], "status": "LOCATED"}
        elif raw_value and _contains(quote, raw_value):
            bbox = _table_bbox(table_cache, header_maps, page_number, rule_id, row_label, raw_value, field_key)
            if bbox:
                return {"page": page_number, "quote": quote, "bbox": bbox, "page_width": page_info["width"], "page_height": page_info["height"], "status": "LOCATED"}
    if not (_contains(page_info["text"], quote) or _contains(_strip_page_number_lines(page_info["text"]), quote)):
        fallback_bbox = _table_quote_bbox(table_cache, page_number, quote, row_label, raw_value, field_key)
        if fallback_bbox:
            return {
                "page": page_number, "quote": quote, "bbox": fallback_bbox,
                "page_width": page_info["width"], "page_height": page_info["height"],
                "status": "LOCATED",
            }
        return {"page": page_number, "quote": quote, "bbox": None, "page_width": page_info["width"], "page_height": page_info["height"], "status": "UNVERIFIED"}
    if field_key is None and row_label and not _contains(quote, row_label):
        return {"page": page_number, "quote": quote, "bbox": None, "page_width": page_info["width"], "page_height": page_info["height"], "status": "UNVERIFIED"}
    if field_key is not None and raw_value and not _value_supported_by_quote(quote, raw_value):
        return {"page": page_number, "quote": quote, "bbox": None, "page_width": page_info["width"], "page_height": page_info["height"], "status": "UNVERIFIED"}
    page = document[page_number - 1]
    rects: list[fitz.Rect] = []
    if raw_value and raw_value not in {"-", "—", "–", "－"}:
        rects = page.search_for(raw_value, quads=False)
    if len(rects) != 1:
        quote_rects = page.search_for(quote, quads=False)
        rects = quote_rects if len(quote_rects) == 1 else []
    if len(rects) != 1:
        fallback_bbox = _table_quote_bbox(table_cache, page_number, quote, row_label, raw_value, field_key)
        if fallback_bbox:
            return {"page": page_number, "quote": quote, "bbox": fallback_bbox, "page_width": page_info["width"], "page_height": page_info["height"], "status": "LOCATED"}
        return {"page": page_number, "quote": quote, "bbox": None, "page_width": page_info["width"], "page_height": page_info["height"], "status": "QUOTE_ONLY"}
    return {"page": page_number, "quote": quote, "bbox": _rect_array(rects[0]), "page_width": page_info["width"], "page_height": page_info["height"], "status": "LOCATED"}


def _verify_field(
    document: Any,
    pages: list[dict[str, Any]],
    value: Any,
    field_name: str,
    *,
    rule_id: str,
    row_label: str,
    operation: str = "decimal",
    table_cache: dict[int, list[dict[str, Any]]],
    header_maps: dict[str, dict[int, dict[int, dict[str, int]]]],
) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        value = {"raw_text": value}
    raw = str(value.get("raw_text") or "").strip()
    if not raw:
        return None
    source = {"page": value.get("page"), "quote": value.get("quote"), "raw_text": raw, "source_ref": value.get("source_ref")}
    evidence = _evidence(
        document, pages, source, table_cache=table_cache, header_maps=header_maps,
        rule_id=rule_id, row_label=row_label, field_key=field_name,
    )
    unit = str(value.get("unit") or "")
    unit_source = "model" if unit else None
    if not unit:
        reference = value.get("source_ref")
        if isinstance(reference, dict):
            table_index = reference.get("table")
            try:
                page_number = int(value.get("page"))
            except (TypeError, ValueError):
                page_number = 0
            page_tables = table_cache.get(page_number, [])
            if type(table_index) is int and 0 <= table_index < len(page_tables):
                unit = str(page_tables[table_index].get("column_units", {})
                           .get(rule_id, {}).get(field_name) or "")
                if unit:
                    unit_source = "mapped_table_header"
    if operation == "decimal":
        percent = any(token in unit for token in ("%", "％")) or any(
            token in raw for token in ("%", "％")
        )
        normalized = normalize_numeric(raw, percent=percent)
    else:
        normalized = {"value": _normal(raw), "kind": "TEXT"}
    return {
        "raw_text": raw,
        "normalized_value": normalized["value"],
        "value_kind": normalized["kind"],
        "unit": unit,
        "unit_source": unit_source,
        "evidence": evidence,
    }


def _row_evidence_from_field_cells(
    fields: dict[str, Any], row_label: str, pages: list[dict[str, Any]],
    table_cache: dict[int, list[dict[str, Any]]],
) -> dict[str, Any] | None:
    """Locate a row from its verified field cells without relying on a module rule.

    This is useful when PDF text order makes the model's row quote unlocatable,
    while every compared cell has already been tied to the same physical table
    row. The row label must also be present in that source row.
    """
    if not fields or not row_label:
        return None
    references = []
    located_boxes = []
    for value in fields.values():
        if not isinstance(value, dict):
            continue
        evidence = value.get("evidence")
        if not isinstance(evidence, dict):
            continue
        if value.get("value_kind") == "DASH" and evidence.get("status") == "QUOTE_ONLY":
            continue
        if evidence.get("status") != "LOCATED":
            return None
        page = evidence.get("page")
        bbox = evidence.get("bbox")
        if type(page) is int and isinstance(bbox, list) and len(bbox) == 4:
            located_boxes.append((page, bbox, str(evidence.get("quote") or "")))
        reference = evidence.get("source_ref")
        if not isinstance(reference, dict) or type(page) is not int:
            continue
        table_index, row_index = reference.get("table"), reference.get("row")
        if type(table_index) is int and type(row_index) is int:
            references.append((page, table_index, row_index, reference))
    if not references:
        same_pages = {p for p, _, _ in located_boxes}
        if len(same_pages) == 1 and located_boxes:
            page = next(iter(same_pages))
            if 1 <= page <= len(pages):
                page_info = pages[page - 1]
                if max(b[1] for _, b, _ in located_boxes) - min(b[1] for _, b, _ in located_boxes) <= 30:
                    if _normal(row_label) in _normal(page_info.get("text") or ""):
                        y0 = min(b[1] for _, b, _ in located_boxes) - 8
                        y1 = max(b[3] for _, b, _ in located_boxes) + 8
                        band_words = [
                            w[4] for w in (page_info.get("words") or [])
                            if len(w) >= 5 and w[3] >= y0 and w[1] <= y1
                        ]
                        if _normal(row_label) in _normal("".join(band_words)):
                            return {
                                "page": page,
                                "quote": row_label,
                                "bbox": _rect_array(fitz.Rect(
                                    min(b[0] for _, b, _ in located_boxes),
                                    min(b[1] for _, b, _ in located_boxes),
                                    max(b[2] for _, b, _ in located_boxes),
                                    max(b[3] for _, b, _ in located_boxes),
                                )),
                                "page_width": page_info["width"],
                                "page_height": page_info["height"],
                                "status": "LOCATED",
                            }
                for table in table_cache.get(page, []):
                    matrix = table.get("matrix") or []
                    cell_rows = table.get("cells_by_row") or []
                    header_limit = min(3, len(matrix), len(cell_rows))
                    for col_idx in range(int(table.get("columns") or 0)):
                        header_cell = next(
                            (
                                cell_rows[r_hdr][col_idx]
                                for r_hdr in range(header_limit)
                                if col_idx < len(matrix[r_hdr]) and col_idx < len(cell_rows[r_hdr])
                                and cell_rows[r_hdr][col_idx] is not None
                                and _normal(row_label) in _normal(matrix[r_hdr][col_idx])
                            ),
                            None,
                        )
                        if header_cell is None:
                            continue
                        col_rects = [
                            fitz.Rect(cell_rows[r_idx][col_idx])
                            for r_idx in range(min(len(matrix), len(cell_rows)))
                            if col_idx < len(cell_rows[r_idx]) and cell_rows[r_idx][col_idx] is not None
                        ]
                        if all(any(crect.intersects(fitz.Rect(b)) for crect in col_rects) for _, b, _ in located_boxes):
                            return {
                                "page": page,
                                "quote": row_label,
                                "bbox": _rect_array(fitz.Rect(header_cell)),
                                "page_width": page_info["width"],
                                "page_height": page_info["height"],
                                "status": "LOCATED",
                            }
        return None
    locations = {(page, table_index, row_index) for page, table_index, row_index, _ in references}
    if len(locations) != 1:
        return None
    page, table_index, row_index = next(iter(locations))
    if not 1 <= page <= len(pages):
        return None
    page_tables = table_cache.get(page, [])
    if not 0 <= table_index < len(page_tables):
        return None
    table = page_tables[table_index]
    matrix, cell_rows = table.get("matrix", []), table.get("cells_by_row", [])
    if not 0 <= row_index < min(len(matrix), len(cell_rows)):
        return None
    cells = matrix[row_index]
    if _normal(row_label) not in _normal(" ".join(str(cell or "") for cell in cells)):
        return None
    rectangles = [fitz.Rect(cell) for cell in cell_rows[row_index]
                  if cell is not None and len(cell) == 4]
    if not rectangles:
        return None
    page_info = pages[page - 1]
    bbox = _rect_array(fitz.Rect(
        min(rect.x0 for rect in rectangles), min(rect.y0 for rect in rectangles),
        max(rect.x1 for rect in rectangles), max(rect.y1 for rect in rectangles),
    ))
    source_ref = references[0][3]
    quote = " ".join(str(cell or "").strip() for cell in cells if str(cell or "").strip())
    return {
        "page": page,
        "quote": quote,
        "bbox": bbox,
        "page_width": page_info["width"],
        "page_height": page_info["height"],
        "status": "LOCATED",
        "source_ref": source_ref,
        "source_ref_recovered": "shared_verified_field_row",
    }


def _iso_dates(text: str) -> set[str]:
    dates = set()
    chinese_digits = {"〇": "0", "零": "0", "一": "1", "二": "2", "三": "3", "四": "4",
                      "五": "5", "六": "6", "七": "7", "八": "8", "九": "9"}

    def chinese_number(token: str) -> str:
        if not token:
            return token
        if all(character in chinese_digits for character in token):
            return "".join(chinese_digits[character] for character in token)
        if any(character in "十百" for character in token):
            total, section, number = 0, 0, 0
            for character in token:
                if character in chinese_digits:
                    number = int(chinese_digits[character])
                elif character == "十":
                    section += (number or 1) * 10
                    number = 0
                elif character == "百":
                    section += (number or 1) * 100
                    number = 0
            return str(total + section + number)
        return token

    text = re.sub(
        r"([〇零一二三四五六七八九十百]+)(?=[年月日])",
        lambda match: chinese_number(match.group(1)),
        unicodedata.normalize("NFKC", text),
    )
    pattern = re.compile(r"(20\d{2})\s*[年/.-]\s*(\d{1,2})\s*[月/.-]\s*(\d{1,2})\s*日?")
    for year, month, day in pattern.findall(text):
        try:
            dates.add(date(int(year), int(month), int(day)).isoformat())
        except ValueError:
            continue
    # A range may omit the repeated year in its end date.
    ranges = re.findall(
        r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*起?\s*(?:至|到)\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日",
        text,
    )
    for year, start_month, start_day, month, day in ranges:
        try:
            end = date(int(year), int(month), int(day))
            if end >= date(int(year), int(start_month), int(start_day)):
                dates.add(end.isoformat())
        except ValueError:
            pass
    return dates


def _metadata_value_matches(key: str, value: str, quote: str) -> bool:
    if key in {"disclosure_date", "period_end"}:
        target = value.replace("/", "-").strip()
        return bool(re.fullmatch(r"20\d{2}-\d{2}-\d{2}", target) and target in _iso_dates(quote))
    return _contains(quote, value)


def _labeled_period_end_candidates(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Find explicit period-end dates whose source text labels them as reporting periods.

    This is a narrow evidence fallback for a missing or invalid model metadata claim.
    It does not infer a period from arbitrary dates, and callers must reject conflicting
    values across the document.
    """
    date_pattern = r"20\d{2}\s*(?:年\s*\d{1,2}\s*月\s*\d{1,2}\s*日?|[-/.]\s*\d{1,2}\s*[-/.]\s*\d{1,2})"
    label_pattern = re.compile(
        rf"(?P<quote>(?:投资组合报告\s*截止日|报告截止日|报告期末)\s*(?:为|是|[:：])?\s*(?P<date>{date_pattern}))"
    )
    candidates: list[dict[str, Any]] = []
    for page in pages:
        text = str(page.get("text") or "")
        for match in label_pattern.finditer(unicodedata.normalize("NFKC", text)):
            date_text = match.group("date")
            dates = _iso_dates(date_text)
            if len(dates) == 1:
                candidates.append({
                    "page": page.get("page"),
                    "quote": match.group("quote"),
                    "value": next(iter(dates)),
                })
    return candidates


def _unique_labeled_period_end(pages: list[dict[str, Any]]) -> dict[str, Any] | None:
    candidates = _labeled_period_end_candidates(pages)
    if len({item["value"] for item in candidates}) != 1:
        return None
    return candidates[0]


_QUARTER_END_MONTH_DAYS: dict[str, str] = {
    "1": "03-31", "一": "03-31",
    "2": "06-30", "二": "06-30",
    "3": "09-30", "三": "09-30",
    "4": "12-31", "四": "12-31",
}


def _period_from_report_reference(
    year_str: str,
    quarter: str | None,
    half: str | None,
    annual: str | None,
) -> tuple[str, str] | None:
    if quarter and quarter in _QUARTER_END_MONTH_DAYS:
        return f"{year_str}-{_QUARTER_END_MONTH_DAYS[quarter]}", "quarterly"
    if half:
        return f"{year_str}-06-30", "interim"
    if annual:
        return f"{year_str}-12-31", "annual"
    return None


def _strip_toc_lines(text: str) -> str:
    return "\n".join(
        line for line in text.splitlines()
        if not re.search(r"[.…·]{4,}\s*\d+\s*$", line)
    )


def extract_prospectus_portfolio_period(pages: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Extract a prospectus's embedded investment-portfolio period_end and subtype.

    Checks body portfolio cutoff/range/source-report disclosures first, and falls
    back to explicit front-matter portfolio cutoff disclosures when the portfolio
    chapter itself omits a cutoff line.
    """
    date_pattern = r"20\d{2}\s*(?:年\s*\d{1,2}\s*月\s*\d{1,2}\s*日?|[-/.]\s*\d{1,2}\s*[-/.]\s*\d{1,2})"
    body_cutoff_rx = re.compile(
        rf"(?P<quote>(?:本|基金)?投资组合报告\s*(?:所载(?:数据|内容)|有关数据)?\s*"
        rf"(?:取自[^。\n]{{0,45}}?[,，]?\s*(?:所载数据)?)?"
        rf"(?:截止\s*(?:日|日期)?|截至|截止至)\s*(?:为|是|至|[:：])?\s*(?P<date>{date_pattern}))"
    )
    body_range_rx = re.compile(
        rf"(?P<quote>(?:本|基金)?投资组合报告\s*(?:有关数据)?\s*的?\s*期间?\s*(?:为|自)\s*"
        rf"{date_pattern}\s*(?:起\s*)?(?:至|到|-|－|~)\s*(?P<date>{date_pattern}))"
    )
    source_ref_rx = re.compile(
        r"(?P<quote>(?:取自|摘自|来源于|源于|依据|为)\s*《?[^《》。]{0,80}?"
        r"(?P<year>20\d{2})\s*年\s*(?:第?\s*(?P<quarter>[1-4一二三四])\s*季度|(?P<half>中期|半年度)|(?P<annual>年度))报告)"
    )
    heading_rx = re.compile(r"投资组合报告")
    front_cutoff_rx = re.compile(
        rf"(?P<quote>(?:更新\s*)?(?:本\s*基金\s*|基金\s*)?(?:投资组合报告(?:\s*和\s*(?:基金\s*)?业绩表现)?|基金\s*业绩表现)\s*[，,]?\s*"
        rf"(?:所载)?(?:内容|数据)?\s*(?:截止至?|截至|数据截至|截止日(?:为|是)?)\s*(?:为|是|至|[:：])?\s*(?P<date>{date_pattern}))"
    )

    body_candidates: list[dict[str, Any]] = []
    front_candidates: list[dict[str, Any]] = []
    subtype_by_value: dict[str, str] = {}

    for page in pages:
        page_num = int(page.get("page") or 1)
        clean_text = _strip_toc_lines(unicodedata.normalize("NFKC", str(page.get("text") or "")))

        for match in body_cutoff_rx.finditer(clean_text):
            dates = sorted(_iso_dates(match.group("date")))
            if len(dates) == 1:
                quote = re.sub(r"\s+", " ", match.group("quote")).strip()
                subtype = None
                trailing = re.sub(r"\s+", " ", clean_text[match.start():match.end() + 120]).strip()
                ref = source_ref_rx.search(quote) or source_ref_rx.search(trailing)
                if ref:
                    inferred = _period_from_report_reference(
                        ref.group("year"), ref.group("quarter"), ref.group("half"), ref.group("annual"),
                    )
                    if inferred:
                        subtype = inferred[1]
                        subtype_by_value.setdefault(dates[0], subtype)
                body_candidates.append({
                    "page": page_num,
                    "quote": quote,
                    "value": dates[0],
                    "report_subtype": subtype,
                    "source_kind": "body_cutoff",
                })

        for match in body_range_rx.finditer(clean_text):
            dates = sorted(_iso_dates(match.group("date")))
            if len(dates) == 1:
                body_candidates.append({
                    "page": page_num,
                    "quote": re.sub(r"\s+", " ", match.group("quote")).strip(),
                    "value": dates[0],
                    "report_subtype": None,
                    "source_kind": "body_range",
                })

        for heading in heading_rx.finditer(clean_text):
            if page_num <= 10 and "更新基金投资组合报告" in clean_text[max(0, heading.start() - 6):heading.end() + 6]:
                continue
            back_slice = clean_text[max(0, heading.start() - 120):heading.start()]
            sentence_boundary = max(back_slice.rfind("。"), back_slice.rfind("\n"))
            prefix_start = max(0, heading.start() - 120) + (sentence_boundary + 1 if sentence_boundary >= 0 else 0)
            window = clean_text[prefix_start:heading.start() + 500]
            for ref in source_ref_rx.finditer(window):
                inferred = _period_from_report_reference(
                    ref.group("year"), ref.group("quarter"), ref.group("half"), ref.group("annual"),
                )
                if not inferred:
                    continue
                period_val, subtype = inferred
                subtype_by_value.setdefault(period_val, subtype)
                quote = re.sub(r"\s+", " ", ref.group("quote")).strip()
                item = {
                    "page": page_num,
                    "quote": quote,
                    "value": period_val,
                    "report_subtype": subtype,
                    "source_kind": "report_reference",
                }
                if page_num <= 10 and "所载投资组合报告" in clean_text[max(0, heading.start() - 10):heading.end() + 10]:
                    front_candidates.append(item)
                else:
                    body_candidates.append(item)

        if page_num <= 10:
            for match in front_cutoff_rx.finditer(clean_text):
                dates = sorted(_iso_dates(match.group("date")))
                if len(dates) == 1:
                    front_candidates.append({
                        "page": page_num,
                        "quote": re.sub(r"\s+", " ", match.group("quote")).strip(),
                        "value": dates[0],
                        "report_subtype": None,
                        "source_kind": "front_matter",
                    })

    chosen_pool = body_candidates or front_candidates
    if not chosen_pool:
        return None
    distinct_values = {item["value"] for item in chosen_pool}
    if len(distinct_values) != 1:
        return None
    selected = dict(chosen_pool[0])
    if not selected.get("report_subtype"):
        selected["report_subtype"] = subtype_by_value.get(selected["value"])
    return selected


def extract_prospectus_performance_period(pages: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Extract a prospectus's unambiguous fund-performance cutoff date when explicitly stated."""
    date_pattern = r"20\d{2}\s*(?:年\s*\d{1,2}\s*月\s*\d{1,2}\s*日?|[-/.]\s*\d{1,2}\s*[-/.]\s*\d{1,2})"
    cutoff_rx = re.compile(
        rf"(?P<quote>(?:(?:更新\s*)?(?:本\s*基金\s*|基金\s*)?(?:投资组合报告\s*和\s*)?"
        rf"(?:(?:有关\s*)?(?:财务数据和\s*)?净值表现|(?:本\s*基金\s*|基金\s*)?业绩(?:表现)?))"
        rf"\s*[，,]?\s*(?:所载)?(?:内容|数据)?\s*"
        rf"(?:截止至?|截至|数据截至|截止日(?:期)?(?:为|是)?)\s*(?:为|是|至|[:：])?\s*(?P<date>{date_pattern}))"
    )
    candidates: list[dict[str, Any]] = []
    for page in pages:
        page_num = int(page.get("page") or 1)
        clean_text = _strip_toc_lines(unicodedata.normalize("NFKC", str(page.get("text") or "")))
        for match in cutoff_rx.finditer(clean_text):
            dates = sorted(_iso_dates(match.group("date")))
            if len(dates) == 1:
                candidates.append({
                    "page": page_num,
                    "quote": re.sub(r"\s+", " ", match.group("quote")).strip(),
                    "value": dates[0],
                })
    if not candidates:
        return None
    if len({item["value"] for item in candidates}) != 1:
        return None
    return dict(candidates[0])


def _verify_metadata(document: Any, pages: list[dict[str, Any]], raw: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    info: dict[str, Any] = {}
    proofs: dict[str, Any] = {}
    if not isinstance(raw, dict):
        raw = {}
    for key in ("fund_name", "fund_code", "disclosure_date", "period_end"):
        item = raw.get(key)
        if isinstance(item, dict):
            value = str(item.get("value") or "").strip()
            quote = str(item.get("quote") or "").strip()
            evidence = _evidence(document, pages, {"page": item.get("page"), "quote": quote, "raw_text": value})
            if value and evidence["status"] in {"LOCATED", "QUOTE_ONLY"} and _metadata_value_matches(key, value, quote):
                info[key] = value.replace("/", "-") if key in {"disclosure_date", "period_end"} else value
                proofs[key] = evidence
            else:
                info[key] = None
        else:
            info[key] = None
    if not info.get("period_end"):
        candidate = _unique_labeled_period_end(pages)
        if not candidate:
            portfolio_candidate = extract_prospectus_portfolio_period(pages)
            if portfolio_candidate and _metadata_value_matches(
                "period_end", portfolio_candidate["value"], portfolio_candidate["quote"],
            ):
                candidate = portfolio_candidate
        if candidate:
            value = candidate["value"]
            quote = candidate["quote"]
            evidence = _evidence(document, pages, {
                "page": candidate["page"], "quote": quote, "raw_text": value,
            })
            if evidence["status"] in {"LOCATED", "QUOTE_ONLY"} and _metadata_value_matches("period_end", value, quote):
                info["period_end"] = value
                proofs["period_end"] = evidence
    return info, proofs



def _verify_module(
    document: Any,
    pages: list[dict[str, Any]],
    raw_module: Any,
    rule: dict[str, Any],
    rule_text: str,
    source_pages: set[int],
    section_markdown: str,
    table_cache: dict[int, list[dict[str, Any]]],
    header_maps: dict[str, dict[int, dict[int, dict[str, int]]]],
) -> dict[str, Any]:
    if not isinstance(raw_module, dict):
        return {
            "rule_id": rule["rule_id"], "title": rule["title"], "status": "UNRESOLVED_STRUCTURE",
            "scope": {}, "rows": [],
            "schema_normalization": {"identity_fields_unwrapped": 0, "identity_fields_invalid": 0},
            "evidence": [],
        }
    if not raw_module.get("found"):
        applicability = raw_module.get("applicability")
        if isinstance(applicability, dict) and applicability.get("status") == "NOT_APPLICABLE":
            try:
                page_number = int(applicability.get("page"))
            except (TypeError, ValueError):
                page_number = 0
            quote = str(applicability.get("quote") or "").strip()
            proof = _evidence(document, pages, {"page": page_number, "quote": quote, "raw_text": quote})
            if page_number > 0 and proof.get("status") in {"LOCATED", "QUOTE_ONLY"}:
                return {
                    "rule_id": rule["rule_id"], "title": rule["title"], "status": "NOT_APPLICABLE",
                    "scope": {}, "rows": [], "disclosures": [],
                    "applicability": {"status": "NOT_APPLICABLE", "evidence": proof},
                    "schema_normalization": {"identity_fields_unwrapped": 0, "identity_fields_invalid": 0},
                    "evidence": [proof],
                }
        raw_disclosures = raw_module.get("disclosures")
        if (
            source_pages
            and (section_markdown or "").strip()
            and not raw_module.get("rows")
            and isinstance(raw_disclosures, list)
            and raw_disclosures
            and all(isinstance(item, dict) and item.get("status") == "NOT_DISCLOSED" for item in raw_disclosures)
        ):
            disclosure_warnings: list[str] = []
            verified_disclosures = _verify_disclosures(
                raw_disclosures, section_markdown, pages, source_pages,
                diagnostics=disclosure_warnings, document=document, table_cache=table_cache,
            )
            if verified_disclosures and not disclosure_warnings:
                scope_raw = raw_module.get("scope") if isinstance(raw_module.get("scope"), dict) else {}
                return {
                    "rule_id": rule["rule_id"],
                    "title": rule["title"],
                    "status": "EXTRACTED",
                    "scope": {str(key): value for key, value in scope_raw.items() if value is not None},
                    "rows": [],
                    "disclosures": verified_disclosures,
                    "applicability": {"status": "APPLICABLE"},
                    "completeness_warnings": [],
                    "source_coverage": raw_module.get("source_coverage"),
                    "schema_normalization": {"identity_fields_unwrapped": 0, "identity_fields_invalid": 0},
                    "evidence": [],
                }
        return {
            "rule_id": rule["rule_id"], "title": rule["title"], "status": "UNRESOLVED_STRUCTURE",
            "scope": {}, "rows": [], "disclosures": [],
            "applicability": {"status": "UNRESOLVED", "evidence": None},
            "review_message": "未定位到该模块，且没有可核验的原文证明其不适用；不能把搜索未命中当作无披露。",
            "schema_normalization": {"identity_fields_unwrapped": 0, "identity_fields_invalid": 0},
            "evidence": [],
        }
    rows = raw_module.get("rows")
    if not isinstance(rows, list):
        return {
            "rule_id": rule["rule_id"], "title": rule["title"], "status": "UNRESOLVED_STRUCTURE",
            "scope": {}, "rows": [],
            "schema_normalization": {"identity_fields_unwrapped": 0, "identity_fields_invalid": 1},
            "evidence": [],
        }
    def _coalesce_stub_rows(raw_rows: list[Any]) -> list[Any]:
        populated_by_key: dict[str, dict[str, Any]] = {}
        stubs_by_key: dict[str, list[dict[str, Any]]] = {}
        cloned = [dict(item) if isinstance(item, dict) else item for item in raw_rows]
        for item in cloned:
            if not isinstance(item, dict):
                continue
            rk = _normal(str(item.get("row_key") or ""))
            if not rk:
                continue
            item_fields = item.get("fields")
            if isinstance(item_fields, dict) and item_fields:
                populated_by_key.setdefault(rk, item)
            else:
                stubs_by_key.setdefault(rk, []).append(item)
        for rk, target in populated_by_key.items():
            for stub in stubs_by_key.get(rk, []):
                if target.get("row_page") is None and stub.get("row_page") is not None:
                    target["row_page"] = stub["row_page"]
                if not target.get("row_quote") and stub.get("row_quote"):
                    target["row_quote"] = stub["row_quote"]
                if not target.get("row_label") and stub.get("row_label"):
                    target["row_label"] = stub["row_label"]
        coalesced: list[Any] = []
        for item in cloned:
            if isinstance(item, dict):
                rk = _normal(str(item.get("row_key") or ""))
                item_fields = item.get("fields")
                if rk and (not isinstance(item_fields, dict) or not item_fields) and rk in populated_by_key:
                    continue
            coalesced.append(item)
        return coalesced

    rows = _coalesce_stub_rows(rows)
    completeness_warnings = list(raw_module.get("source_warnings") or [])
    scope_raw = raw_module.get("scope") if isinstance(raw_module.get("scope"), dict) else {}
    validated_rows = []
    prose_facts = all(operation == "semantic" for operation in rule.get("field_operations", {}).values()) and bool(rule.get("field_operations"))
    disclosure_warnings: list[str] = []
    auxiliary_warnings: list[str] = []
    verified_disclosures = _verify_disclosures(
        raw_module.get("disclosures"), section_markdown, pages, source_pages,
        diagnostics=disclosure_warnings, document=document, table_cache=table_cache,
        auxiliary_diagnostics=auxiliary_warnings if rows else None,
    )
    completeness_warnings.extend(disclosure_warnings)
    unresolved = bool(completeness_warnings) or (not rows and not verified_disclosures)
    normalized_identity_fields = 0
    invalid_identity_fields = 0
    for index, raw_row in enumerate(rows):
        if not isinstance(raw_row, dict):
            unresolved = True
            invalid_identity_fields += 1
            continue
        identity: dict[str, Any] = {}
        row_warnings: list[str] = []
        identity_keys = _row_identity_keys(rule)
        _KEY_ALIASES = {"period_start": "start_date", "period_end": "end_date", "year": "period_year"}
        for key in identity_keys:
            raw_val = raw_row.get(key)
            if raw_val is None and key in _KEY_ALIASES:
                raw_val = raw_row.get(_KEY_ALIASES[key])
            if raw_val is None:
                identity[key] = None
                continue
            value, was_wrapped = _model_scalar(raw_val)
            if was_wrapped:
                normalized_identity_fields += 1
            if (was_wrapped and value is None) or (raw_val is not None and value is None):
                unresolved = True
                invalid_identity_fields += 1
                row_warnings.append(key)
            identity[key] = value

        row_label = identity["row_label"] or ""
        row_quote_value, row_quote_wrapped = _model_scalar(raw_row.get("row_quote"))
        if row_quote_wrapped or (raw_row.get("row_quote") is not None and row_quote_value is None):
            unresolved = True
            invalid_identity_fields += 1
            row_warnings.append("row_quote")
        row_quote = row_quote_value or ""
        row_page = raw_row.get("row_page")
        fields_in = raw_row.get("fields") if isinstance(raw_row.get("fields"), dict) else {}
        fields: dict[str, Any] = {}
        for field_key in rule["fields"]:
            field_value = fields_in.get(field_key)
            if field_value is None and len(rule["fields"]) == 1:
                label_alias = rule["fields"].get(field_key)
                if isinstance(label_alias, str) and label_alias in fields_in:
                    field_value = fields_in.get(label_alias)
            is_empty_dict = (
                isinstance(field_value, dict)
                and field_value.get("raw_text") is None
                and field_value.get("quote") is None
            )
            if field_value is None or is_empty_dict:
                if not rule["rule_id"].startswith("performance."):
                    unresolved = True
                continue
            validated = _verify_field(
                document, pages, field_value, str(field_key),
                rule_id=rule["rule_id"], row_label=row_label,
                operation=rule.get("field_operations", {}).get(str(field_key), "decimal"),
                table_cache=table_cache, header_maps=header_maps,
            )
            if validated is None:
                unresolved = True
                continue
            if prose_facts:
                raw_field = field_value if isinstance(field_value, dict) else {}
                validated["evidence"] = _verify_prose_fact(
                    document, pages, section_markdown, source_pages, raw_field.get("page"),
                    raw_field.get("quote"), validated["raw_text"],
                    anchor=row_quote if raw_field.get("page") == row_page else "",
                    table_cache=table_cache,
                )
            is_quote_dash = (
                validated["value_kind"] == "DASH" and validated["evidence"]["status"] == "QUOTE_ONLY"
            )
            if validated["value_kind"] == "UNRESOLVED" or (
                validated["evidence"]["status"] != "LOCATED" and not is_quote_dash
            ):
                unresolved = True
            fields[str(field_key)] = validated
        if prose_facts:
            row_evidence = _verify_prose_fact(
                document, pages, section_markdown, source_pages, row_page, row_quote, row_quote,
                table_cache=table_cache,
            )
            if row_evidence["status"] != "LOCATED" and not row_quote:
                located_field_ev = next(
                    (
                        dict(fv["evidence"])
                        for fv in fields.values()
                        if isinstance(fv, dict)
                        and isinstance(fv.get("evidence"), dict)
                        and fv["evidence"].get("status") == "LOCATED"
                    ),
                    None,
                )
                if located_field_ev is not None:
                    row_evidence = located_field_ev
        else:
            row_evidence = _evidence(
                document, pages,
                {"page": row_page, "quote": row_quote, "raw_text": row_label, "source_ref": raw_row.get("source_ref")},
                table_cache=table_cache, header_maps=header_maps,
                rule_id=rule["rule_id"], row_label=row_label,
            )
        if row_evidence["status"] != "LOCATED":
            row_evidence = (
                _row_evidence_from_field_cells(fields, row_label, pages, table_cache)
                or (
                    _row_evidence_from_field_cells(fields, str(identity.get("label") or ""), pages, table_cache)
                    if identity.get("label") and str(identity.get("label")) != row_label
                    else None
                )
                or row_evidence
            )
        if row_evidence["status"] != "LOCATED" and not prose_facts and row_label and row_evidence["status"] == "QUOTE_ONLY":
            label_evidence = _evidence(
                document, pages,
                {"page": row_page, "quote": row_label, "raw_text": row_label},
                table_cache=table_cache, header_maps=header_maps,
                rule_id=rule["rule_id"], row_label=row_label,
            )
            if label_evidence["status"] == "LOCATED":
                row_evidence = label_evidence
        if not row_label or row_evidence["status"] != "LOCATED":
            unresolved = True
        matching_plan = rule.get("row_matching", {})
        nonliteral_identity_fields = {
            *matching_plan.get("scope_fields", []),
            *matching_plan.get("hierarchy_fields", []),
        }
        identity_values = [
            identity.get(key) for key in identity_keys
            if key not in {"row_key", "row_id", "row_label", "parent_key"}
            and key not in nonliteral_identity_fields
            and identity.get(key) and _normal(identity.get(key)) != _normal(row_label)
        ]
        # A located row label alone does not prove that its code/name/rank came
        # from that row. Always validate every supplied identity token against
        # the row quote so a bad key cannot silently become a single-sided row.
        quote_dates = set(quoted_dates(row_quote))
        for value in identity_values:
            identity_dates = set(quoted_dates(value))
            normalized_value = _normal(value)
            normalized_quote = _normal(row_quote)
            year_match = re.fullmatch(r"(20\d{2})年?", normalized_value)
            if (
                normalized_value in normalized_quote
                or (identity_dates and identity_dates <= quote_dates)
                or (year_match and any(d.startswith(f"{year_match.group(1)}-") for d in quote_dates))
            ):
                continue
            # Row identity can be supplied by a table caption or section label
            # immediately surrounding the physical row (for example a share
            # class heading above a year-by-year table). Accept that contextual
            # proof only on the row's cited PDF page; date identities still
            # need to be present in the row quote so a neighboring period cannot
            # be mistaken for this row's period.
            page_text = next((str(page.get("text") or "") for page in pages
                              if int(page.get("page", 0) or 0) == int(row_page or 0)), "")
            normalized_page = _normal(page_text)
            contextual_match = False
            if not identity_dates and normalized_value and normalized_value in normalized_page:
                if re.fullmatch(r"[a-z0-9]+", normalized_value):
                    contextual_match = re.search(
                        rf"(?<![a-z0-9]){re.escape(normalized_value)}(?![a-z0-9])",
                        unicodedata.normalize("NFKC", page_text).casefold(),
                    ) is not None
                else:
                    contextual_match = True
            if contextual_match:
                continue
            unresolved = True
            row_warnings.append("row_quote_identity_mismatch")
            break
        row_key = identity["row_key"] or ""
        validated_row = {
            "row_id": row_key or identity["row_id"] or f"unmapped:{index}",
            "row_key": row_key,
            "label": row_label,
            "parent_key": identity["parent_key"] or None,
            "rank_evidence": row_evidence,
            "row_evidence": row_evidence,
            "fields": fields,
            "schema_warnings": sorted(set(row_warnings)),
            "source_recovered": bool(raw_row.get("source_recovered")),
        }
        for key in identity_keys:
            if key in {"row_key", "row_id", "row_label", "parent_key"}:
                continue
            value = identity.get(key)
            if value is None:
                value = scope_raw.get(key)
            if value is not None:
                validated_row[key] = value
        validated_rows.append(validated_row)
    required_fields = tuple(rule["fields"])
    if rule["rule_id"].startswith("performance."):
        if (not validated_rows and not verified_disclosures) or any(not row["fields"] for row in validated_rows):
            unresolved = True
    elif (not validated_rows and not verified_disclosures) or any(not all(key in row["fields"] for key in required_fields) for row in validated_rows):
        unresolved = True
    scope = {str(key): value for key, value in scope_raw.items() if value is not None}
    return {
        "rule_id": rule["rule_id"],
        "title": rule["title"],
        "status": "UNRESOLVED_STRUCTURE" if unresolved else "EXTRACTED",
        "scope": scope,
        "rows": validated_rows,
        "disclosures": verified_disclosures,
        "applicability": {"status": "APPLICABLE"},
        "completeness_warnings": completeness_warnings,
        **({"auxiliary_warnings": auxiliary_warnings} if auxiliary_warnings else {}),
        "source_coverage": raw_module.get("source_coverage"),
        "schema_normalization": {
            "identity_fields_unwrapped": normalized_identity_fields,
            "identity_fields_invalid": invalid_identity_fields,
        },
        "evidence": [],
    }


def _quote_rects_in_section(pdf_page, quote: str, markdown: str, page_text: str):
    """Locate a repeated quote only within its uniquely identified subsection."""
    chapter = _normal(_chapter_plain_text(markdown))
    needle = _normal(quote)
    if not needle or chapter.count(needle) != 1:
        return []
    quote_start = chapter.index(needle)
    headings = []
    offset = 0
    for line in markdown.splitlines():
        heading = parse_heading(line)
        if heading and offset <= quote_start:
            headings.append(heading)
        offset += len(_normal(_chapter_plain_text(line)))

    body = _normal(page_text)
    page_headings = []
    offset = 0
    for line in page_text.splitlines():
        heading = parse_heading(line)
        if heading:
            page_headings.append((offset, heading))
        offset += len(_normal(line))

    for heading in reversed(headings):
        title = _normal(heading.title)
        if not title or body.count(title) != 1:
            continue
        start = body.index(title) + len(title)
        following = next(((pos, item) for pos, item in page_headings if pos >= start), None)
        end = following[0] if following else len(body)
        if body[start:end].count(needle) != 1:
            continue
        anchors = pdf_page.search_for(heading.title)
        if not anchors:
            continue
        lower = max(rect.y1 for rect in anchors)
        upper = pdf_page.rect.height
        if following:
            boundary = pdf_page.search_for(following[1].title)
            if not boundary or body.count(_normal(following[1].title)) != 1:
                continue
            upper = min(rect.y0 for rect in boundary)
        rects = [rect for rect in pdf_page.search_for(quote)
                 if rect.y0 >= lower - .5 and rect.y1 <= upper + .5]
        if rects:
            return [*anchors, *rects]
    return []


def _table_contains_quote(
    table_cache: dict[int, list[dict[str, Any]]] | None,
    page: int,
    quote: str,
) -> bool:
    return bool(_matching_table_rows(table_cache, page, quote))


def _verify_disclosures(
    raw: Any,
    section_markdown: str,
    pages: list[dict[str, Any]],
    source_pages: set[int],
    *,
    diagnostics: list[str] | None = None,
    document: Any = None,
    table_cache: dict[int, list[dict[str, Any]]] | None = None,
    auxiliary_diagnostics: list[str] | None = None,
    anchor: str = "",
) -> list[dict[str, Any]]:
    """Keep a model claim only when its exact quote exists in both chapter and cited page."""
    if not isinstance(raw, list):
        return []
    page_text = {int(page["page"]): str(page.get("text", "")) for page in pages}
    verified = []
    chapter_text = _chapter_plain_text(section_markdown)
    for index, item in enumerate(raw):
        status = item.get("status") if isinstance(item, dict) else None

        def reject(reason: str) -> None:
            target = (
                auxiliary_diagnostics
                if auxiliary_diagnostics is not None and status in {"NOT_DISCLOSED", "UNCERTAIN"}
                else diagnostics
            )
            if target is not None:
                target.append(f"披露证据第 {index + 1} 条未通过：{reason}")

        if not isinstance(item, dict) or status not in {"NO_DATA", "NOT_DISCLOSED", "UNCERTAIN"}:
            reject("披露状态格式无效")
            continue
        scope = item.get("scope") if isinstance(item.get("scope"), dict) else {}
        period_end = str(item.get("period_end") or "").strip()
        quote = str(item.get("quote") or "").strip()
        raw_page = item.get("page")
        try:
            page = int(raw_page)
        except (KeyError, TypeError, ValueError):
            page = None
        if status == "NOT_DISCLOSED" and auxiliary_diagnostics is None and (
            raw_page is None
            or (page is not None and page not in source_pages and page in page_text)
        ):
            verified.append({
                "status": "NOT_DISCLOSED",
                "period_end": period_end or None,
                "scope": {str(key): str(value).strip() for key, value in scope.items() if value is not None},
                "page": None,
                "quote": "",
                "evidence": None,
            })
            continue
        if page is None:
            reject("物理页码无效")
            continue
        if not quote or page not in source_pages or page not in page_text:
            reject("缺少引用或引用页不属于当前章节")
            continue
        if not _contains(chapter_text, quote):
            reject("引文未在归集章节中找到")
            continue
        page_matched = (
            _contains(page_text[page], quote)
            or _contains(_strip_page_number_lines(page_text[page]), quote)
            or _table_contains_quote(table_cache, page, quote)
        )
        if not page_matched:
            reject("引文未在所引 PDF 页中找到")
            continue
        evidence = {"page": page, "quote": quote, "bbox": None, "status": "QUOTE_ONLY"}
        if document is not None:
            pdf_page = document[page - 1]
            rects = pdf_page.search_for(quote)
            unique_quote = _normal(page_text[page]).count(_normal(quote)) == 1
            if rects and not unique_quote:
                rects = _quote_rects_in_section(pdf_page, quote, section_markdown, page_text[page])
                unique_quote = bool(rects)
            if rects and unique_quote:
                box = fitz.Rect(rects[0])
                for rect in rects[1:]:
                    box |= rect
                evidence.update(bbox=_rect_array(box), status="LOCATED")
            else:
                table_ev = _prose_table_row_evidence(
                    document, pages, source_pages, page, quote, table_cache, anchor=anchor,
                )
                if table_ev is not None:
                    evidence = table_ev
            evidence.setdefault("page_width", pdf_page.rect.width)
            evidence.setdefault("page_height", pdf_page.rect.height)
        verified.append({
            "status": item["status"],
            "period_end": period_end or None,
            "scope": {str(key): str(value).strip() for key, value in scope.items() if value is not None},
            "page": page,
            "quote": quote,
            "evidence": evidence,
        })
    return verified


def _chapter_plain_text(markdown: str) -> str:
    """Remove serialization marks while retaining all quoted text and numbers."""
    text = re.sub(r"<!--.*?-->", "", markdown, flags=re.S)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"^\s*#{1,6}\s+", "", text, flags=re.M)
    return unescape(text).replace("**", "").replace("`", "")


def _pdf_text_boxes(pdf_page, needle):
    text_parts, boxes = [], []
    for block in pdf_page.get_text("rawdict").get("blocks", []):
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                for char in span.get("chars", []):
                    text = _normal(char["c"])
                    text_parts.append(text)
                    boxes.extend([char["bbox"]] * len(text))
    text = "".join(text_parts)
    for match in re.finditer(re.escape(needle), text):
        rects = boxes[match.start():match.end()]
        yield fitz.Rect(min(x[0] for x in rects), min(x[1] for x in rects),
                        max(x[2] for x in rects), max(x[3] for x in rects))


def _strip_page_number_lines(text: str) -> str:
    """Strip standalone footer/header page-number lines for cross-page prose matching."""
    return "\n".join(
        line for line in str(text or "").splitlines()
        if not re.fullmatch(r"\s*(?:第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?|\d{1,4})\s*", line)
    )


def _prose_table_row_evidence(
    document: Any,
    pages: list[dict[str, Any]],
    source_pages: set[int],
    page: Any,
    quote: str,
    table_cache: dict[int, list[dict[str, Any]]] | None,
    *,
    anchor: str = "",
) -> dict[str, Any] | None:
    if not table_cache:
        return None
    try:
        page_num = int(page)
    except (TypeError, ValueError):
        return None
    if page_num not in source_pages or not 1 <= page_num <= len(pages):
        return None
    page_info = pages[page_num - 1]
    matches = [item for item in _matching_table_rows(table_cache, page_num, quote, anchor=anchor) if item[1]]
    if len(matches) != 1:
        return None
    rects = [fitz.Rect(cell) for cell in matches[0][1] if cell is not None]
    if not rects:
        return None
    merged = fitz.Rect(
        min(rect.x0 for rect in rects),
        min(rect.y0 for rect in rects),
        max(rect.x1 for rect in rects),
        max(rect.y1 for rect in rects),
    )
    return {
        "page": page_num,
        "quote": quote,
        "bbox": _rect_array(merged),
        "page_width": page_info.get("width") or (document[page_num - 1].rect.width if document else None),
        "page_height": page_info.get("height") or (document[page_num - 1].rect.height if document else None),
        "status": "LOCATED",
    }


def _cross_page_prose_evidence(
    document: Any,
    pages: list[dict[str, Any]],
    source_pages: set[int],
    page: Any,
    quote: str,
) -> dict[str, Any] | None:
    if document is None:
        return None
    page_map = {int(p["page"]): p for p in pages}
    needle = _normal(quote)
    if len(needle) < 12:
        return None
    try:
        preferred = int(page) if page is not None else None
    except (TypeError, ValueError):
        preferred = None
    candidates = [preferred] if preferred in source_pages else sorted(source_pages)
    for page_num in candidates:
        next_num = page_num + 1
        if next_num not in source_pages or page_num not in page_map or next_num not in page_map:
            continue
        left_norm = _normal(_strip_page_number_lines(page_map[page_num].get("text", "")))
        right_norm = _normal(_strip_page_number_lines(page_map[next_num].get("text", "")))
        split_at = None
        for idx in range(6, len(needle) - 5):
            suffix = needle[idx:]
            if left_norm.endswith(needle[:idx]) and (right_norm.startswith(suffix) or suffix in right_norm[:160]):
                split_at = idx
                break
        if split_at is None:
            continue
        prefix_boxes = list(_pdf_text_boxes(document[page_num - 1], needle[:split_at]))
        if len(prefix_boxes) != 1:
            continue
        page_info = page_map[page_num]
        return {
            "page": page_num,
            "quote": quote,
            "bbox": _rect_array(prefix_boxes[0]),
            "page_width": page_info.get("width") or document[page_num - 1].rect.width,
            "page_height": page_info.get("height") or document[page_num - 1].rect.height,
            "status": "LOCATED",
        }
    return None


def _verify_prose_fact(
    document, pages, section, source_pages, page, quote, literal, *,
    anchor="", table_cache=None,
):
    def _attempt(quote_str: str, lit_str: str) -> dict[str, Any] | None:
        value_ok = bool(lit_str and quote_str and _value_supported_by_quote(quote_str, lit_str))
        if not value_ok and lit_str and quote_str and table_cache:
            try:
                page_num = int(page)
            except (TypeError, ValueError):
                page_num = None
            if page_num is not None and page_num in source_pages:
                value_ok = _kv_table_value_supported(quote_str, lit_str, table_cache, page_num)
        if not value_ok:
            return None
        result = _verify_disclosures(
            [{"status": "UNCERTAIN", "page": page, "quote": quote_str}],
            section, pages, source_pages, document=document, table_cache=table_cache, anchor=anchor,
        )
        if result:
            evidence = result[0]["evidence"]
            if evidence["status"] != "LOCATED":
                pdf_page = document[evidence["page"] - 1]
                needle = _normal(quote_str)
                boxes = list(_pdf_text_boxes(pdf_page, needle))
                if len(boxes) > 1 and needle in _normal(anchor) and _contains(_chapter_plain_text(section), anchor):
                    anchors = list(_pdf_text_boxes(pdf_page, _normal(anchor)))
                    if len(anchors) == 1:
                        boxes = [box for box in boxes if anchors[0].contains(box)]
                # Identical complete statements can be repeated in sibling sections.
                # A representative location is safe when all copies are in scope.
                chapter_count = _normal(_chapter_plain_text(_without_image_ocr(section))).count(needle)
                if len(boxes) == 1 or (boxes and len(boxes) == chapter_count and quote_str.endswith("。")):
                    evidence.update(status="LOCATED", bbox=_rect_array(boxes[0]))
            if evidence["status"] != "LOCATED" and table_cache:
                table_ev = _prose_table_row_evidence(
                    document, pages, source_pages, evidence.get("page") or page, quote_str, table_cache, anchor=anchor,
                )
                if table_ev is not None:
                    return table_ev
            return evidence
        plain_section = _chapter_plain_text(section)
        if _contains(plain_section, quote_str):
            table_ev = _prose_table_row_evidence(
                document, pages, source_pages, page, quote_str, table_cache, anchor=anchor,
            )
            if table_ev is not None:
                return table_ev
            cross_ev = _cross_page_prose_evidence(document, pages, source_pages, page, quote_str)
            if cross_ev is not None:
                return cross_ev
        else:
            norm_plain = _normal(plain_section)
            q_tokens = [_normal(tok) for tok in re.split(r"\s+", quote_str) if _normal(tok)]
            if q_tokens and all(tok in norm_plain for tok in q_tokens):
                table_ev = _prose_table_row_evidence(
                    document, pages, source_pages, page, quote_str, table_cache, anchor=anchor,
                )
                if table_ev is not None:
                    return table_ev
        return None

    raw_quote = str(quote or "").strip()
    raw_literal = str(literal or "").strip()
    ev = _attempt(raw_quote, raw_literal)
    if ev is not None and ev.get("status") == "LOCATED":
        return ev
    stripped_quote = raw_quote.rstrip("。；;.,，")
    if stripped_quote != raw_quote and len(stripped_quote) >= 6:
        stripped_literal = raw_literal.rstrip("。；;.,，")
        retry_ev = _attempt(stripped_quote, stripped_literal or raw_literal)
        if retry_ev is not None and (ev is None or retry_ev.get("status") == "LOCATED"):
            return retry_ev
    if ev is not None:
        return ev
    return {"page": None, "bbox": None, "quote": str(quote or ""), "status": "UNVERIFIED"}


_EMPTY_NEGATION_RE = re.compile(
    r"^(?:(?:根据本基金合同(?:的)?规定|注|说明)?\s*[：:，,]?\s*)?"
    r"(?:(?:本基金|基金|本报告期(?:末|内)?|截至本报告期末|报告期末|期末)[^。；\n]{0,36})?"
    r"(?:未持有|不持有|无持有|未投资|不投资|未参与|不参与|未进行|不进行|未发生|没有|不存在|不适用|无)"
    r"[^。；\n]*[。.]?$"
)


def _deterministic_empty_module(
    context: dict[str, Any],
    pages: list[dict[str, Any]],
    active_rule: dict[str, Any],
    rule_scope: str,
    records: dict[str, dict[str, Any]],
    gaps: list[str],
    period_info: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Resolve unambiguous tableless negative-disclosure sections locally without an LLM call."""
    if rule_scope != "investment" or records or gaps:
        return None
    section_markdown = str(context.get("section_markdown") or "").strip()
    physical_pages = context.get("physical_pages") or []
    if not section_markdown or not physical_pages or markdown_rows(section_markdown):
        return None
    period_end = (period_info or {}).get("value")
    if not period_end:
        return None
    page_text = {int(page["page"]): str(page.get("text", "")) for page in pages}
    chapter_text = _chapter_plain_text(section_markdown)
    source_pages = {int(item["physical_page"]) for item in physical_pages if item.get("physical_page") is not None}
    current_page = next(iter(source_pages)) if len(source_pages) == 1 else None
    last_heading = ""
    just_saw_heading = False
    neg_quotes: list[tuple[int, str]] = []
    title_norm = _normal(active_rule.get("title") or "")

    for raw_line in section_markdown.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        page_marker = re.match(r"^<!--\s*(?:source-pages|page):\s*(\d+)\s*-->$", line)
        if page_marker:
            current_page = int(page_marker.group(1))
            continue
        if line.startswith("<!--") or line.startswith("!["):
            continue
        if re.match(r"^第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?$", line):
            continue
        heading_match = re.match(r"^#{1,6}\s+(.+)$", line)
        subheading_title = None if heading_match else _parenthesized_subheading(line)
        if heading_match or (subheading_title and not _EMPTY_NEGATION_RE.fullmatch(subheading_title)):
            last_heading = (heading_match.group(1) if heading_match else subheading_title).strip()
            just_saw_heading = True
            continue
        if (just_saw_heading and len(line) <= 4 and not re.search(r"[。；，,.：:0-9A-Za-z]", line)
                and not _EMPTY_NEGATION_RE.fullmatch(line)
                and (
                    (title_norm and title_norm in _normal(last_heading + line))
                    or (current_page in page_text and _contains(page_text[current_page], last_heading + line))
                )):
            just_saw_heading = False
            continue
        just_saw_heading = False
        if len(line) > 120 or re.search(r"(?:但|然而|其中|除外|如下|见下表|附注)", line):
            return None
        cleaned_digits = re.sub(r"第[一二三四五六七八九十\d]+[季度年]|前[一二三四五六七八九十\d]+名", "", line)
        if re.search(r"\d", cleaned_digits):
            return None
        if not _EMPTY_NEGATION_RE.fullmatch(line):
            return None
        if current_page is None or current_page not in source_pages or current_page not in page_text:
            return None
        if not _contains(chapter_text, line) or not _contains(page_text[current_page], line):
            return None
        neg_quotes.append((current_page, line))

    if not neg_quotes or sum(len(quote) for _, quote in neg_quotes) > 240:
        return None

    scope_fields = list((active_rule.get("row_matching") or {}).get("scope_fields", []))
    scope_dict = {**{field: "all" for field in scope_fields}, "disclosure_scope": "all", "limit": None}
    return {
        "rule_id": active_rule["rule_id"],
        "found": True,
        "scope": scope_dict,
        "disclosures": [
            {
                "status": "NO_DATA",
                "period_end": str(period_end),
                "scope": dict(scope_dict),
                "page": page_num,
                "quote": quote,
            }
            for page_num, quote in neg_quotes
        ],
        "rows": [],
    }


def _absent_investment_fast_path(
    rule_id: str,
    active_rule: dict[str, Any],
    rule_text: str,
    execution_plan: dict[str, Any] | None,
    role: str,
    rule_scope: str,
    contexts: dict[str, Any],
    pages: list[dict[str, Any]],
    candidate_numbers: set[int] | list[int],
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Short-circuit LLM calls when an investment subsection is absent and no keyword appears."""
    if rule_scope != "investment" or contexts.get(rule_id) or len(contexts) < 3:
        return None
    keywords: list[str] = []
    for alias in _rule_search_aliases(rule_text, execution_plan, role=role):
        norm = _normal(alias)
        if len(norm) >= 2:
            keywords.append(norm)
    core_title = re.sub(
        r"(?:投资明细|投资组合|投资|明细|组合|情况说明|附注)$",
        "",
        str(active_rule.get("title") or "").strip(),
    )
    norm_core = _normal(core_title)
    if len(norm_core) >= 2:
        keywords.append(norm_core)
    if not keywords:
        return None
    candidate_set = set(candidate_numbers)
    candidate_text = _normal(
        "\n".join(str(page.get("text") or "") for page in pages if page.get("page") in candidate_set)
    )
    if any(keyword in candidate_text for keyword in dict.fromkeys(keywords)):
        return None
    return ({"rule_id": rule_id, "found": False, "rows": [], "disclosures": []}, {})


_SYSTEM_PREAMBLE = (
    "你是基金披露文件章节信息识别器。只处理指定章节，先读完整章节再按规则分类。"
    "章节可跨页，行序和物理页不决定业务身份。横线保持为横线，不变为零。"
    "逐行覆盖所有实际披露内容，包括合计和续页；不推断、不重算、不把目录当正文。"
    "若章节以文字明确说明某范围没有披露数据，也要在 disclosures 返回事实状态、期间、适用范围、原文页码和逐字引用；不得因为 rows 为空而省略。"
    "status 只能是 NO_DATA（原文明确表示该范围无数据）、NOT_DISCLOSED（该范围未披露）、UNCERTAIN（无法判断）；每条引用必须来自本章节。"
    "模块未定位时，applicability 只能依据可核验的原文引用返回 NOT_APPLICABLE；章节或关键词搜索未命中不等于不适用，无法举证时返回 UNCERTAIN。"
    "只有 applicability.status 为 NOT_APPLICABLE 且程序能在 PDF 原文定位其引用时，才将该模块作为目标文件范围外处理。"
    "disclosures.scope 必须使用示例中的固定字段和语义值，不新增中文字段名或用整段标题作为键值。"
    "不按市场拆分的章节范围用 all；不区分指数/积极投资时 investment_scope 用 all；前N名用 top_n 且 limit 为N，其余完整披露用 all。"
    "period_end 根据章节期间或文档元数据原文确定，不用送出日期代替；正文未复述年份可结合明确的报告期间。"
    "规则中的比对条件由后续程序执行，你仅提取当前文件的披露信息。"
    "有表格数据时也必须识别顶层 scope：按模块规则确定投资范围、全量或前N名及limit，并填写每行的investment_scope；不要把整体投资误当成范围未知。"
    "前N名是披露条数范围 disclosure_scope，不能写入逐行 investment_scope 或 market_scope。"
    "只返回一个 JSON 对象，不输出 Markdown。"
)

_DOCUMENT_INFO_TASK = (
    "附带 document_info：基金名、基金代码、披露日期、报告期末；日期用 YYYY-MM-DD。"
    "报告期末依据正文明确报告期间，不能把封面更新日期或送出日期当作报告期末；找不到写 null。"
)


def _source_mode_task(rule_scope: str) -> str:
    """Return the system task instructions for verified source-catalogue extraction."""
    task = (
        "源表行已由程序确认字段列。你只确认业务行身份、父子关系和统计范围。"
        "每个源表 source_id 恰好返回一次，不合并、不遗漏、不补造。"
        "无需生成 fields、金额、比例、页码或引用，程序会从源表取回。"
        "执行计划声明且可从表格列映射的身份字段由程序从原始表格取回。"
        "row_key 必须是跨文件稳定的业务身份标识；遵循当前规则对项目含义和名称对应的说明，规则明确为同一项目的不同原文名称必须使用同一标识。"
        "规则未说明且无法从上下文确认身份时，不猜测同义关系，应保留待复核；不能只按序号或数值相同来确定身份。"
        "row_key 不直接复制原文行名；"
        "parent_key 必须引用父行的 row_key。row_label 始终保留该行原文标签。"
    )
    if rule_scope == "historical_performance":
        task += (
            "严禁输出「份额组1」「份额组2」等占位名称；"
            "必须依据【章节标题上下文】、表前标题或独立份额列填写实际基金份额名称（如 A类/B类 或完整份额简称）。"
        )
    return task


def _build_source_batch_prompts(
    source_batches: list[dict[str, Any]],
    *,
    role: str,
    filename: str,
    rule_id: str,
    rule_text: str,
    schema: dict[str, Any],
    metadata_text: str,
    rule_scope: str,
) -> list[str]:
    """Format deterministic source-catalogue batches with heading context and row budgets."""
    prompts: list[str] = []
    schema_json = json.dumps(schema, ensure_ascii=False)
    for batch_index, batch in enumerate(source_batches, start=1):
        batch_source = (
            "【章节标题上下文】\n" + "\n".join(batch["section_headings"])
            + "\n【当前逻辑表表头】\n" + json.dumps(batch["table"], ensure_ascii=False)
            + "\n【本批源表行；每个 source_id 仅返回一次】\n"
            + json.dumps(batch["rows"], ensure_ascii=False, separators=(",", ":"))
        )
        batch_task = (
            f"当前为第 {batch_index}/{len(source_batches)} 批。只分类本批列出的源表行；"
            "章节标题和表头提供语义上下文，不代表额外源行。每个本批 source_id 恰好返回一次，"
            "不得补入其他批次行。父子关系无法从本批及标题上下文确认时留空，不猜测。"
        )
        if rule_scope == "historical_performance":
            batch_task += (
                "严禁输出「份额组1」「份额组2」等占位名称；"
                "必须从【章节标题上下文】中的分组标题或表前小标题提取实际基金份额名称。"
            )
        prompts.append(
            f"文档角色：{role}；文件：{filename}。\n模块：{rule_id}。\n【模块规则】\n"
            f"{rule_text}\n【JSON 结构】\n{schema_json}\n"
            f"{batch_task}\n{batch_source}\n【文档元数据原文，仅用于确认报告期间】\n{metadata_text}"
        )
    return prompts


def _needs_annual_benchmark_supplement(
    rule_id: str,
    source_mode: bool,
    records: dict[str, dict[str, Any]],
    module: dict[str, Any],
) -> bool:
    """Return True when annual performance fell back to free-text and omitted benchmark values parsed in records."""
    if rule_id != "performance.annual_performance" or source_mode or not records:
        return False
    records_have_benchmark = any(
        isinstance((rec.get("fields") or {}).get("benchmark_return_rate"), dict)
        and str(rec["fields"]["benchmark_return_rate"].get("raw_text") or "").strip()
        for rec in records.values()
    )
    if not records_have_benchmark:
        return False
    return not any(
        isinstance((row.get("fields") or {}).get("benchmark_return_rate"), dict)
        and str(row["fields"]["benchmark_return_rate"].get("raw_text") or "").strip()
        for row in (module.get("rows") or [])
        if isinstance(row, dict)
    )


async def _extract_chapters(
    filename, role, provider, contexts, pages, rule_texts, tables, header_maps,
    candidate_numbers, trace_callback, force_refresh, document_hash, document,
    execution_plans: dict[str, dict[str, Any]] | None = None,
    rule_scope: str = "investment",
    common_rules: str | None = None,
):
    if execution_plans is None:
        _, execution_plans, _ = load_investment_rule_definitions(scope=rule_scope)
    if common_rules is None:
        common_rules = _common_rule_text(rule_scope)
    cache = ChapterCache()
    namespace = getattr(provider, "cache_namespace", None)
    use_cache = isinstance(namespace, dict) and os.getenv("PROSPECTUS_CACHE_ENABLED", "1") != "0"
    batch_concurrency = max(1, int(os.getenv("PROSPECTUS_SOURCE_BATCH_CONCURRENCY", "4")))
    provider_semaphore = asyncio.Semaphore(batch_concurrency)
    metadata_pages = {1, 2, 3}
    chapter_pages = [page["physical_page"] for context in contexts.values() for page in context.get("physical_pages", [])]
    if chapter_pages:
        metadata_pages.add(max(1, min(chapter_pages) - 1))
    metadata_text = "\n\n".join(
        f"[PHYSICAL PAGE {page['page']}]\n{page['text']}"
        for page in pages if page["page"] in metadata_pages
    )
    period_info = _unique_labeled_period_end(pages) or extract_prospectus_portfolio_period(pages)

    async def extract(rule):
        rule_id = rule["rule_id"]
        execution_plan = (execution_plans or {}).get(rule_id)
        active_rule = _rule_for_execution_plan(rule, execution_plan)
        context = contexts.get(rule_id, {})
        prose_facts = set(active_rule["field_operations"].values()) == {"semantic"}
        records = {} if prose_facts else source_catalogue(context, active_rule, tables, header_maps, document_hash, role)
        gaps = [] if prose_facts else source_gaps(context, records, active_rule)
        fast_empty = _deterministic_empty_module(
            context, pages, active_rule, rule_scope, records, gaps, period_info,
        )
        if fast_empty is not None:
            checked = _verify_module(
                document, pages, fast_empty, active_rule, rule_texts[rule_id],
                {p["physical_page"] for p in context.get("physical_pages", [])},
                context.get("section_markdown", ""), tables, header_maps,
            )
            if checked["status"] == "EXTRACTED":
                _trace_event(
                    trace_callback,
                    "chapter_fast_path_completed",
                    role=role,
                    details={"rule_id": rule_id, "disclosures": len(fast_empty["disclosures"])},
                )
                return fast_empty, {}
        fast_absent = _absent_investment_fast_path(
            rule_id, active_rule, rule_texts[rule_id], execution_plan,
            role, rule_scope, contexts, pages, candidate_numbers,
        )
        if fast_absent is not None:
            _trace_event(
                trace_callback,
                "chapter_fast_path_completed",
                role=role,
                details={"rule_id": rule_id, "reason": "absent_subsection_no_keyword_hit"},
            )
            return fast_absent
        source_mode = bool(records) and not gaps
        row_matching = active_rule.get("row_matching", {})
        declared_scope_fields = row_matching.get("scope_fields", []) if isinstance(row_matching, dict) else []
        scope = {field: "unknown" for field in declared_scope_fields}
        scope.update({"disclosure_scope": "unknown", "limit": None})
        disclosure_scope = dict(scope)
        identity_fields = [
            field for field in _row_identity_keys(active_rule)
            if field not in {"row_key", "row_id", "row_label", "parent_key"}
        ]
        schema = {
            "rule_id": rule_id, "found": True,
            "applicability": {
                "status": "APPLICABLE | NOT_APPLICABLE | UNCERTAIN",
                "page": 1,
                "quote": "若模块明确不适用，填写支持判断的连续原文；否则为 null",
            },
            "scope": scope, "rows": [],
        }
        schema["disclosures"] = [{
            "status": "NO_DATA | NOT_DISCLOSED | UNCERTAIN",
            "period_end": "原文期间，优先 YYYY-MM-DD；不能确认则 null",
            "scope": disclosure_scope,
            "page": 1,
            "quote": "支持该状态的连续原文",
        }]
        if source_mode:
            source_row = {"source_id": "必须来自源表", "row_label": "原文行名", "row_key": None,
                          "parent_key": None}
            source_row.update({field: None for field in identity_fields if field not in source_row})
            schema["rows"] = [source_row]
            source_text = (
                "【章节 Markdown，包含续页、表注与子章节】\n" + context.get("section_markdown", "")
                + "\n【PDF 源表行】\n" + render_catalogue(records)
            )
            task = _source_mode_task(rule_scope)
        else:
            schema.update(_module_retry_schema(active_rule))
            numbers = {page["physical_page"] for page in context.get("physical_pages", [])} or candidate_numbers
            source_text = _format_chapter_contexts({rule_id: context}) if context else ""
            if not context:
                source_text += "\n".join(f"[PHYSICAL PAGE {page['page']}]\n{page['text']}" for page in pages if page["page"] in numbers)
            task = (
                "本章节未能建立完整源表目录，按示例返回行和 fields。每个单元格包含原文 raw_text、unit、page、quote。"
                "逐字引用必须来自对应物理页且连续；row_quote 覆盖行标签及身份字段，不生成坐标。"
                "row_key 必须是跨文件稳定的业务身份标识；遵循当前规则对项目含义和名称对应的说明，规则明确为同一项目的不同原文名称必须使用同一标识。"
                "规则未说明且无法从上下文确认身份时，不猜测同义关系，应保留待复核；不能只按序号或数值相同来确定身份。"
                f"规则声明的行身份字段（{', '.join(identity_fields) or 'row_key'}）必须是标量，不能是对象。"
            )
            if rule_id == "performance.annual_performance" and records:
                task += (
                    "若章节同时包含跨年财务指标表与带「业绩比较基准收益率」的净值表现比较表，不得只提取财务指标表，"
                    "必须同时提取比较表中的「过去一年」行（含净值增长率与业绩比较基准收益率）及各适用年度行。"
                )
            if prose_facts:
                task += (
                    "本规则按段落事实抽取。每条事实的 raw_text、quote 与 row_quote 使用同一段连续原文，"
                    "引文中包含能定位该事实的短原文 row_label；引用只选实际物理页上的内容。"
                    "row_key 按语义事实身份生成，不含结论、原句、页码或章节编号，以便另一文档独立对齐。"
                    "重复事实只取一条最明确的引文。"
                )
        schema["document_info"] = {
            key: {"value": "原文值或 null", "page": 1, "quote": "逐字原文"}
            for key in ("fund_name", "fund_code", "disclosure_date", "period_end")
        }
        task += _DOCUMENT_INFO_TASK
        source_text += "\n【文档元数据原文，仅用于确认报告期间，不作为本章节的披露引文】\n" + metadata_text
        system = _SYSTEM_PREAMBLE + task
        prompt = f"文档角色：{role}；文件：{filename}。\n模块：{rule_id}。\n【模块规则】\n{rule_texts[rule_id]}\n【JSON 结构】\n{json.dumps(schema, ensure_ascii=False)}\n{source_text}"
        batch_prompts: list[str] = []
        source_batches = []
        fast_table_groups: list[dict[str, Any]] = []
        if source_mode and can_use_table_fast_path(records, active_rule):
            fast_table_groups = table_classification_groups(context, records, tables)
            if fast_table_groups:
                scope_fields = list(row_matching.get("scope_fields", []))
                tbl_schema = {
                    "rule_id": rule_id, "found": True,
                    "applicability": schema["applicability"],
                    "scope": schema["scope"],
                    "disclosures": schema["disclosures"],
                    "table_classifications": [{
                        "table_id": "tbl_1",
                        **{sf: "原文或规则范围值，未知写 unknown，不区分写 all" for sf in scope_fields},
                    }],
                    "document_info": schema["document_info"],
                }
                compact_groups = [
                    {
                        "table_id": g["table_id"],
                        "section_headings": g["section_headings"],
                        "headers": g["headers"],
                        "pages": g["pages"],
                        "row_count": g["row_count"],
                        "sample_rows": g["sample_rows"],
                    }
                    for g in fast_table_groups
                ]
                fast_prompt = (
                    f"文档角色：{role}；文件：{filename}。\n模块：{rule_id}。\n【模块规则】\n{rule_texts[rule_id]}\n"
                    f"【JSON 结构】\n{json.dumps(tbl_schema, ensure_ascii=False)}\n"
                    "【大表整表分类任务】以下各逻辑表的所有证券行均已由程序解析出完整单元格和坐标。"
                    "请勿逐行重述，仅依据每张逻辑表的章节标题、表头和样例行，在 table_classifications 中为每个 table_id "
                    "返回一次对应的适用范围字段（例如 investment_scope 区分 指数投资/积极投资/all，market_scope 区分 境内/港股通/all），并识别顶层 scope 与 document_info。\n"
                    f"【逻辑表列表】\n{json.dumps(compact_groups, ensure_ascii=False)}\n"
                    f"【文档元数据原文，仅用于确认报告期间】\n{metadata_text}"
                )
                if len(system) + len(fast_prompt) <= MAX_ANALYSIS_CHARS:
                    batch_prompts = [fast_prompt]
                else:
                    fast_table_groups = []
        if source_mode and not fast_table_groups and len(system) + len(prompt) > SOURCE_BATCH_CHARS:
            source_batches = source_catalogue_batches(context, records, tables, SOURCE_BATCH_CHARS)
            if source_batches:
                batch_prompts = _build_source_batch_prompts(
                    source_batches, role=role, filename=filename, rule_id=rule_id,
                    rule_text=rule_texts[rule_id], schema=schema,
                    metadata_text=metadata_text, rule_scope=rule_scope,
                )
        if batch_prompts and any(len(system) + len(item) > MAX_ANALYSIS_CHARS for item in batch_prompts):
            raise ValueError(f"PDF_ANALYSIS_LIMIT_EXCEEDED: {rule_id}; a source batch exceeds the configured limit")
        if not batch_prompts and len(system) + len(prompt) > MAX_ANALYSIS_CHARS:
            raise ValueError(f"PDF_ANALYSIS_LIMIT_EXCEEDED: {rule_id}; no content was truncated")
        safe_id = rule_id.replace(".", "_")
        prefix = f"{role}/chapters/{safe_id}"
        _trace_artifact(trace_callback, f"{prefix}/sources.json", {"rows": records, "unmapped_markdown_rows": gaps}, role=role)
        key = cache.key({**namespace, "document_hash": document_hash,
        "common_rules": hashlib.sha256(common_rules.encode("utf-8")).hexdigest()}, system, batch_prompts[0] if fast_table_groups else prompt) if use_cache else None
        hit = cache.load(key) if key and not force_refresh else None
        request = {"provider": type(provider).__name__, "model": getattr(provider, "model_name", None),
                   "system_prompt": system, "user_prompt": prompt if not batch_prompts else None,
                   "source_mode": source_mode, "batch_count": len(batch_prompts) or 1, "cache_key": key}
        _trace_artifact(trace_callback, f"{prefix}/model_request.json", request, role=role)
        last_module, last_info = None, {}
        for attempt in range(2):
            started = time.monotonic()
            _trace_artifact(trace_callback, f"{prefix}/attempt_{attempt + 1}/model_request.json",
                            {**request, "user_prompt": prompt if not batch_prompts else None}, role=role)
            _trace_event(trace_callback, "chapter_request_started", role=role, details={"rule_id": rule_id, "attempt": attempt + 1,
                         "prompt_chars": max([len(system) + len(item) for item in batch_prompts] or [len(system) + len(prompt)]),
                         "source_rows": len(records), "batch_count": len(batch_prompts) or 1, "cache_hit": bool(hit)})
            try:
                prompts = [prompt] if hit else (batch_prompts or [prompt])
                async def run_prompt(batch_index: int, batch_prompt: str):
                    batch_started = time.monotonic()
                    if hit:
                        batch_response = hit["response"]
                    else:
                        async with provider_semaphore:
                            batch_response = await provider.generate_text(system, batch_prompt)
                    response_text = str(batch_response)
                    _trace_artifact(trace_callback,
                                    f"{prefix}/attempt_{attempt + 1}/batch_{batch_index:03d}/model_request.json",
                                    {"system_prompt": system, "user_prompt": batch_prompt}, role=role)
                    _trace_artifact(trace_callback,
                                    f"{prefix}/attempt_{attempt + 1}/batch_{batch_index:03d}/model_response.txt",
                                    response_text, role=role)
                    _trace_event(trace_callback, "chapter_response_received", role=role, details={"rule_id": rule_id,
                                 "attempt": attempt + 1, "batch_index": batch_index, "batch_count": len(prompts),
                                 "duration_ms": round((time.monotonic() - batch_started) * 1000),
                                 "response_chars": len(response_text), "cache_hit": bool(hit), **getattr(batch_response, "metrics", {})})
                    parsed = _json_object(batch_response)
                    module_part = parsed.get("module", parsed)
                    if isinstance(parsed.get("modules"), list):
                        module_part = next((item for item in parsed["modules"] if item.get("rule_id") == rule_id), {})
                    if fast_table_groups and not hit:
                        if not isinstance(module_part, dict) or not isinstance(module_part.get("found"), bool) or not isinstance(module_part.get("table_classifications"), list):
                            raise ValueError("AI_INVALID_RESPONSE: expected found boolean and table_classifications list")
                    elif not isinstance(module_part, dict) or not isinstance(module_part.get("found"), bool) or not isinstance(module_part.get("rows"), list):
                        raise ValueError("AI_INVALID_RESPONSE: expected found boolean and rows list")
                    return module_part, parsed.get("document_info") or {}, response_text

                batch_results = await asyncio.gather(*(
                    run_prompt(batch_index, batch_prompt)
                    for batch_index, batch_prompt in enumerate(prompts, start=1)
                ))
                parsed_modules = [item[0] for item in batch_results]
                responses = [item[2] for item in batch_results]
                last_info = next((item[1] for item in batch_results if item[1]), last_info)
                if fast_table_groups and not hit:
                    module = expand_table_classifications(parsed_modules[0], fast_table_groups, records, active_rule)
                elif source_batches:
                    module = merge_source_batch_modules(parsed_modules, records)
                else:
                    module = parsed_modules[0]
                supplemented = False
                if source_mode:
                    module = bind_sources(module, records, active_rule)
                    last_module = module
                    if module["source_warnings"]:
                        raise ValueError("AI_SOURCE_COVERAGE: " + " ".join(module["source_warnings"]))
                else:
                    module["rule_id"] = rule_id
                    if gaps and rule_scope != "historical_performance":
                        module["source_warnings"] = [f"章节有 {len(gaps)} 行未建立完整源表映射，需复核。"]
                    if not hit and _needs_annual_benchmark_supplement(rule_id, source_mode, records, module):
                        sup_batches = source_catalogue_batches(context, records, tables, SOURCE_BATCH_CHARS)
                        if sup_batches:
                            sup_row = {"source_id": "必须来自源表", "row_label": "原文行名", "row_key": None, "parent_key": None}
                            sup_row.update({field: None for field in identity_fields if field not in sup_row})
                            sup_schema = {
                                "rule_id": rule_id, "found": True,
                                "applicability": schema["applicability"],
                                "scope": schema["scope"], "rows": [sup_row],
                                "disclosures": schema["disclosures"],
                                "document_info": schema["document_info"],
                            }
                            sup_system = _SYSTEM_PREAMBLE + _source_mode_task(rule_scope) + _DOCUMENT_INFO_TASK
                            sup_prompts = _build_source_batch_prompts(
                                sup_batches, role=role, filename=filename, rule_id=rule_id,
                                rule_text=rule_texts[rule_id], schema=sup_schema,
                                metadata_text=metadata_text, rule_scope=rule_scope,
                            )
                            if all(len(sup_system) + len(item) <= MAX_ANALYSIS_CHARS for item in sup_prompts):
                                async def run_sup(sup_prompt: str) -> dict[str, Any]:
                                    async with provider_semaphore:
                                        resp = await provider.generate_text(sup_system, sup_prompt)
                                    parsed_sup = _json_object(resp)
                                    part = parsed_sup.get("module", parsed_sup)
                                    if isinstance(parsed_sup.get("modules"), list):
                                        part = next((it for it in parsed_sup["modules"] if it.get("rule_id") == rule_id), {})
                                    return part if isinstance(part, dict) and isinstance(part.get("rows"), list) else {"rows": []}
                                sup_parts = await asyncio.gather(*(run_sup(item) for item in sup_prompts))
                                merged_sup = bind_sources(merge_source_batch_modules(sup_parts, records), records, active_rule)
                                if merged_sup.get("rows") and not merged_sup.get("source_warnings"):
                                    module["rows"] = [*module.get("rows", []), *merged_sup["rows"]]
                                    supplemented = True
                checked = _verify_module(document, pages, module, active_rule, rule_texts[rule_id],
                                         {p["physical_page"] for p in context.get("physical_pages", [])},
                                         context.get("section_markdown", ""), tables, header_maps)
                if source_mode and checked["status"] != "EXTRACTED":
                    raise ValueError("AI_EVIDENCE: 行身份、父子键或源单元格证据未通过校验，请按原文重返全部行")
                if not source_mode and context and module.get("disclosures") and checked.get("completeness_warnings"):
                    raise ValueError("AI_EVIDENCE: " + " ".join(checked["completeness_warnings"]))
                info, _ = _verify_metadata(document, pages, last_info)
                if key and not hit and checked["status"] == "EXTRACTED":
                    try:
                        cache_response = json.dumps({"module": module, "document_info": last_info}, ensure_ascii=False) if (source_batches or fast_table_groups or supplemented) else responses[0]
                        cache.save(key, cache_response)
                    except OSError as cache_error:
                        _trace_event(trace_callback, "chapter_cache_write_failed", role=role,
                                     details={"rule_id": rule_id, "error": str(cache_error)})
                return module, last_info
            except Exception as exc:
                hit = None
                _trace_event(trace_callback, "chapter_attempt_failed", role=role, details={"rule_id": rule_id, "attempt": attempt + 1,
                             "error": f"{type(exc).__name__}: {exc}"})
                if attempt == 1:
                    partial = last_module or {"rule_id": rule_id, "found": True, "rows": []}
                    partial["source_warnings"] = [*partial.get("source_warnings", []), f"章节识别未完成：{exc}"]
                    return partial, last_info
                # Only this chapter is retried; successful siblings remain intact.
                if batch_prompts:
                    hint = (
                        "\n上次输出未通过校验，请确保按 table_classifications 返回全部分组："
                        if fast_table_groups
                        else "\n上次输出未通过校验，请确保只返回本批所有 source_id："
                    )
                    batch_prompts = [item + hint + str(exc) for item in batch_prompts]
                else:
                    prompt += "\n上次输出未通过校验，请完整重新返回本章节：" + str(exc)
        raise AssertionError("unreachable")

    tasks = [asyncio.create_task(extract(rule)) for rule in _rule_definitions(execution_plans, scope=rule_scope)]
    try:
        outcomes = await asyncio.gather(*tasks)
    except BaseException:
        # Finish cancellation before analyze_document closes the shared PDF.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    document_info = next((info for _, info in outcomes if info), {})
    if not document_info and period_info and period_info.get("value"):
        document_info = {
            "period_end": {
                "value": period_info["value"],
                "page": period_info.get("page"),
                "quote": period_info.get("quote"),
            }
        }
    return {"document_info": document_info, "modules": [outcome[0] for outcome in outcomes]}


def _resolve_absent_investment_modules(
    modules: list[dict[str, Any]],
    by_id: dict[str, Any],
    chapter_contexts: dict[str, Any],
    document_info: dict[str, Any],
    rule_scope: str,
) -> None:
    """Mark genuinely absent investment subsections as NOT_DISCLOSED when sibling sections extracted cleanly."""
    if rule_scope != "investment":
        return
    if not any(module.get("status") == "EXTRACTED" and module.get("rows") for module in modules):
        return
    period_end = document_info.get("period_end")
    for module in modules:
        rule_id = module.get("rule_id")
        if module.get("status") != "UNRESOLVED_STRUCTURE" or module.get("rows"):
            continue
        if rule_id in chapter_contexts:
            continue
        raw = by_id.get(rule_id)
        if not isinstance(raw, dict) or raw.get("rows"):
            continue
        warnings = raw.get("source_warnings") or []
        if not all(isinstance(warning, str) and "AI_EVIDENCE:" in warning for warning in warnings):
            continue
        module["status"] = "EXTRACTED"
        module["rows"] = []
        module["disclosures"] = [{
            "status": "NOT_DISCLOSED",
            "period_end": period_end,
            "scope": {},
            "page": None,
            "quote": "",
            "evidence": None,
        }]
        module["applicability"] = {"status": "APPLICABLE"}
        module["completeness_warnings"] = []
        module.pop("review_message", None)


async def analyze_document(
    *, filename: str, content: bytes, role: str, provider: Any,
    trace_callback: Callable[[dict[str, Any]], None] | None = None,
    force_refresh: bool = False,
    rule_snapshot: dict[str, Any] | None = None,
    convert_fn: Callable[[bytes], Any] | None = None,
    pages_cache: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Verify continuous PDF Markdown before chapter/model extraction."""
    if role not in {"prospectus", "periodic_report"}:
        raise ValueError("DOCUMENT_ROLE_INVALID")
    pdf_started = time.monotonic()
    _trace_event(trace_callback, "pymupdf_started", role=role, details={"filename": Path(filename).name})
    cache_key = hashlib.sha256(content).hexdigest() if pages_cache is not None else None
    pages_was_cached = bool(cache_key is not None and cache_key in pages_cache)
    document, pages = _read_pdf(content, filename, pages_cache=pages_cache)
    _trace_event(trace_callback, "pymupdf_completed", role=role, details={
        "page_count": len(pages),
        "text_chars": sum(len(page["text"]) for page in pages),
        "cache_hit": pages_was_cached,
        "duration_ms": round((time.monotonic() - pdf_started) * 1000),
    })
    _trace_artifact(trace_callback, f"{role}/pymupdf_pages.json", pages, role=role)
    try:
        active_rules = rule_snapshot or capture_investment_rule_snapshot()
        rule_scope = active_rules.get("scope")
        if rule_scope not in {"investment", "historical_performance"} or not isinstance(active_rules.get("rule_texts"), dict):
            raise ValueError("RULE_SNAPSHOT_INVALID")
        rule_texts = active_rules["rule_texts"]
        execution_plans = active_rules.get("execution_plans", {})
        common_rules = str(active_rules.get("common_rules", ""))
        if trace_callback:
            _trace_artifact(trace_callback, "rules/rule_snapshot.json", {
                "scope": active_rules.get("scope"),
                "rules_version": active_rules.get("rules_version"),
                "protocol_version": active_rules.get("protocol_version"),
                "prompt_version": active_rules.get("prompt_version"),
                "files": active_rules.get("files", {}),
            }, role=role)
        _trace_artifact(trace_callback, "rules/common_rules.md", common_rules, role=role)
        for rule_id, rule_text in rule_texts.items():
            _trace_artifact(
                trace_callback,
                f"rules/{rule_id.replace('.', '_')}.md",
                rule_text,
                role=role,
            )
        conversion_started = time.monotonic()
        _trace_event(trace_callback, "pdf_markdown_started", role=role, details={"filename": Path(filename).name})
        converted = await (convert_fn(content) if convert_fn is not None else run_pdf(verified_conversion, content))
        _trace_artifact(trace_callback, f"{role}/pdf_markdown/document.md", converted["markdown"], role=role)
        _trace_artifact(trace_callback, f"{role}/pdf_markdown/reader.md", converted["reader_markdown"], role=role)
        _trace_artifact(trace_callback, f"{role}/pdf_markdown/verification.json", {
            "verification": converted["verification"], "warnings": converted["warnings"],
            "archive_path": converted["archive_path"], "cache_hit": converted["cache_hit"], "version": converted["version"]}, role=role)
        require_ready(converted)
        pre_sections = _anydoc_sections(
            converted["reader_markdown"], rule_texts, execution_plans, scope=rule_scope, role=role,
        )
        if rule_scope == "historical_performance":
            allowed_assets: set[str] | None = set()
        else:
            allowed_assets = {
                asset
                for section in pre_sections.values()
                if not markdown_rows(section)
                for asset in re.findall(r"!\[[^\]]*\]\((assets/[^)]+)\)", section)
            }
        converted = await enrich_package_images(converted, role=role, allowed_assets=allowed_assets)
        _trace_artifact(trace_callback, f"{role}/pdf_markdown/enriched_reader.md", converted["reader_markdown"], role=role)
        _trace_artifact(trace_callback, f"{role}/pdf_markdown/image_ocr.json", converted.get("image_extractions", []), role=role)
        markdown = converted["reader_markdown"]
        _trace_event(trace_callback, "pdf_markdown_completed", role=role, details={
            "markdown_chars": len(markdown),
            "archive_path": converted["archive_path"], "cache_hit": converted["cache_hit"],
            "duration_ms": round((time.monotonic() - conversion_started) * 1000),
        })
        chapter_started = time.monotonic()
        markdown_sections = (
            _anydoc_sections(markdown, rule_texts, execution_plans, scope=rule_scope, role=role)
            if converted.get("image_extractions")
            else pre_sections
        )
        chapter_contexts = _chapter_contexts(markdown_sections, pages, rule_texts, execution_plans, scope=rule_scope)
        _trace_artifact(trace_callback, f"{role}/chapter_contexts.json", chapter_contexts, role=role)
        _trace_event(trace_callback, "chapter_aggregation_completed", role=role, details={
            "sections": {key: len(value.get("section_markdown", "")) for key, value in chapter_contexts.items()},
            "duration_ms": round((time.monotonic() - chapter_started) * 1000),
        })
        candidate_numbers = _candidate_pages(pages, rule_texts, execution_plans)
        for context in chapter_contexts.values():
            candidate_numbers.update(page["physical_page"] for page in context.get("physical_pages", []))
        for section in markdown_sections.values():
            candidate_numbers.update(_physical_pages_in_markdown(section, pages))
        tables_started = time.monotonic()
        native_tables = page_tables(converted)
        table_cache = {p: native_tables.get(p, []) for p in candidate_numbers}
        merge_cross_page_continuation_rows(table_cache)
        aliases_by_rule = {
            rule["rule_id"]: _header_aliases(execution_plans.get(rule["rule_id"]))
            for rule in _rule_definitions(execution_plans, scope=rule_scope)
        }
        fields_by_rule = {
            rule["rule_id"]: set(_rule_for_execution_plan(
                rule, execution_plans.get(rule["rule_id"]),
            )["fields"])
            for rule in _rule_definitions(execution_plans, scope=rule_scope)
        }
        header_maps = _header_column_maps(
            table_cache,
            aliases_by_rule,
            required_fields_by_rule=fields_by_rule,
            column_tolerance=_cross_page_column_tolerance(common_rules),
        )
        table_snapshot = {
            str(page_number): [
                {
                    "matrix": table["matrix"],
                    "columns": table["columns"],
                    "cells_by_row": [
                        [list(map(float, cell)) if cell is not None else None for cell in row]
                        for row in table["cells_by_row"]
                    ],
                    "unit_context": table.get("unit_context", ""),
                    "column_units": table.get("column_units", {}),
                }
                for table in tables
            ]
            for page_number, tables in table_cache.items()
        }
        _trace_artifact(trace_callback, f"{role}/pymupdf_tables.json", {
            "candidate_pages": sorted(candidate_numbers),
            "tables": table_snapshot,
            "header_maps": header_maps,
        }, role=role)
        _trace_event(trace_callback, "table_extraction_completed", role=role, details={
            "candidate_pages": len(candidate_numbers),
            "tables_found": sum(len(tables) for tables in table_cache.values()),
            "duration_ms": round((time.monotonic() - tables_started) * 1000),
        })
        raw_result = await _extract_chapters(
            filename, role, provider, chapter_contexts, pages, rule_texts,
            table_cache, header_maps, candidate_numbers, trace_callback, force_refresh,
            hashlib.sha256(content).hexdigest(), document, execution_plans, rule_scope,
            common_rules=common_rules,
        )
        _trace_artifact(trace_callback, f"{role}/model_candidate.json", raw_result, role=role)
        by_id = {item["rule_id"]: item for item in raw_result["modules"]}
        verification_started = time.monotonic()
        document_info, metadata_evidence = _verify_metadata(document, pages, raw_result.get("document_info"))
        modules = []
        for rule in _rule_definitions(execution_plans, scope=rule_scope):
            active_rule = _rule_for_execution_plan(rule, execution_plans.get(rule["rule_id"]))
            module_context = chapter_contexts.get(rule["rule_id"], {})
            source_pages = {
                int(source_page["physical_page"])
                for source_page in module_context.get("physical_pages", [])
                if source_page.get("physical_page") is not None
            }
            modules.append(_verify_module(
                document, pages, by_id.get(rule["rule_id"]), active_rule,
                rule_texts[rule["rule_id"]], source_pages,
                module_context.get("section_markdown", ""), table_cache, header_maps,
            ))
        _resolve_absent_investment_modules(modules, by_id, chapter_contexts, document_info, rule_scope)
        section_order = {rule_id: position for position, rule_id in enumerate(markdown_sections)}
        modules.sort(key=lambda module: section_order.get(module["rule_id"], len(section_order)))
        result = {
            "filename": Path(filename).name,
            "page_count": len(pages),
            "page_dimensions": [{"width": page["width"], "height": page["height"]} for page in pages],
            "document_info": document_info,
            "metadata_evidence": metadata_evidence,
            "extraction_provenance": {
                "table_structure": "AnyDoc",
                "chapter_aggregation": "AnyDoc section content with PyMuPDF source blocks",
                "page_and_bbox_evidence": "PyMuPDF",
                "cross_page_markdown_sections": sorted(markdown_sections),
            },
            "modules": modules,
        }
        _trace_artifact(trace_callback, f"{role}/verified_result.json", result, role=role)
        _trace_event(trace_callback, "evidence_verification_completed", role=role, details={
            "modules": {module["rule_id"]: module["status"] for module in modules},
            "identity_fields_unwrapped": sum(module.get("schema_normalization", {}).get("identity_fields_unwrapped", 0) for module in modules),
            "identity_fields_invalid": sum(module.get("schema_normalization", {}).get("identity_fields_invalid", 0) for module in modules),
            "duration_ms": round((time.monotonic() - verification_started) * 1000),
            "located_fields": sum(
                1
                for module in modules
                for row in module.get("rows", [])
                for field in row.get("fields", {}).values()
                if field.get("evidence", {}).get("status") == "LOCATED"
            ),
            "source_recovered_rows": sum(
                1
                for module in modules
                for row in module.get("rows", [])
                if row.get("source_recovered")
            ),
        })
        return result
    except Exception as exc:
        _trace_event(trace_callback, "document_analysis_failed", role=role, details={
            "error": f"{type(exc).__name__}: {exc}",
        })
        raise
    finally:
        document.close()
