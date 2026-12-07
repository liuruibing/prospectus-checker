from __future__ import annotations

import calendar
import re
import unicodedata
from datetime import date
from typing import Any

import pymupdf as fitz

from app.extraction import extract_prospectus_performance_period, extract_prospectus_portfolio_period


_DATE_PATTERN = re.compile(
    r"(?P<year>20\d{2}|[〇零0oO一二三四五六七八九]{4})\s*年\s*"
    r"(?P<month>\d{1,2}|[一二三四五六七八九十]{1,3})\s*月"
    r"(?:\s*(?P<day>\d{1,2}|[一二三四五六七八九十]{1,3})\s*日)?"
)
_CHINESE_DIGITS = {
    "〇": 0, "零": 0, "0": 0, "o": 0, "O": 0,
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}


def _chinese_integer(value: str) -> int:
    if value.isdigit():
        return int(value)
    if all(char in _CHINESE_DIGITS for char in value):
        return int("".join(str(_CHINESE_DIGITS[char]) for char in value))
    if "十" in value:
        left, _, right = value.partition("十")
        tens = _CHINESE_DIGITS.get(left, 1) if left else 1
        ones = _CHINESE_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    raise ValueError(f"UNSUPPORTED_CHINESE_NUMBER: {value}")


def _date_interval(match: re.Match[str]) -> tuple[date, date] | None:
    try:
        year = _chinese_integer(match.group("year"))
        month = _chinese_integer(match.group("month"))
        day_text = match.group("day")
        if day_text:
            parsed = date(year, month, _chinese_integer(day_text))
            return parsed, parsed
        return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])
    except (ValueError, OverflowError):
        return None


def _serialize_interval(interval: tuple[date, date] | None) -> dict[str, str] | None:
    if not interval:
        return None
    return {"start": interval[0].isoformat(), "end": interval[1].isoformat()}


def _matching_date(
    text: str,
    labels: tuple[str, ...] = (),
    *,
    allow_unlabelled: bool = True,
) -> tuple[tuple[date, date] | None, str | None]:
    label_positions = sorted(
        (position, label)
        for label in labels
        if (position := text.find(label)) >= 0
    )
    for position, _label in label_positions:
        snippet = text[position:position + 120]
        match = _DATE_PATTERN.search(snippet)
        if match:
            interval = _date_interval(match)
            if interval:
                return interval, snippet[:match.end()].strip()
    if not allow_unlabelled:
        return None, None
    matches = list(_DATE_PATTERN.finditer(text))
    for match in reversed(matches):
        interval = _date_interval(match)
        if interval:
            return interval, match.group(0)
    return None, None


def _strip_running_page_prefix(value: str) -> str:
    return re.sub(r"^(?:第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?|\d+\s*/\s*\d+)+", "", value).strip()


def _extract_product_name(text: str, role: str) -> str | None:
    compact = _strip_running_page_prefix(re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)))
    fund_suffix = r"(?:\((?:LOF|QDII|FOF|MOM|ETF)\))?"
    if role == "product_summary":
        match = re.search(
            rf"(?P<name>[\u4e00-\u9fff][\u4e00-\u9fffA-Za-z0-9（）()·]{{2,100}}?基金{fund_suffix})"
            r"(?:\([^)]{1,40}\))*(?:基金)?产品资料概要",
            compact,
        )
        return _strip_running_page_prefix(match.group("name")) if match else None
    if role == "prospectus":
        lines = [_strip_running_page_prefix(re.sub(r"\s+", "", unicodedata.normalize("NFKC", line))) for line in text.splitlines()]
        lines = [line for line in lines if line]
        end_rx = re.compile(r"基金(?:\([A-Za-z0-9/+\-]{1,12}\))?$")
        for index, line in enumerate(lines):
            marker = line.find("招募说明书")
            if marker < 0:
                continue
            title_prefix = _strip_running_page_prefix(line[:marker].removesuffix("更新的").removesuffix("更新"))
            if end_rx.search(title_prefix) and len(title_prefix) >= 4:
                return title_prefix
            # Many prospectus covers put the fund name and document title on
            # adjacent lines. Prefer that title block over the running header,
            # which may be followed by a page number and manager name.
            if index:
                previous = _strip_running_page_prefix(lines[index - 1])
                if end_rx.search(previous) and len(previous) >= 4:
                    return previous
        wrapped = re.search(
            rf"(?P<name>[\u4e00-\u9fff][\u4e00-\u9fffA-Za-z0-9（）()·]{{2,120}}?基金{fund_suffix})(?:更新的|更新)?招募说明书",
            compact,
        )
        return _strip_running_page_prefix(wrapped.group("name")) if wrapped else None
    if role == "periodic_report":
        match = re.search(
            rf"(?P<name>[\u4e00-\u9fff][\u4e00-\u9fffA-Za-z0-9（）()·]{{2,100}}?基金(?:\([A-Za-z0-9/+\-]{{1,12}}\))?)"
            r"(?:20\d{2}|二[〇零0oO][一二三四五六七八九0-9]{2})年"
            r"(?:第\s*[1-4一二三四]\s*季度|半年度|年度|中期)?报告",
            compact,
        )
        return _strip_running_page_prefix(match.group("name")) if match else None
    return None


def _extract_labeled_fund_name(text: str, label: str) -> str | None:
    """Read a labelled fund name from document identity tables."""
    lines = [
        re.sub(r"\s+", "", unicodedata.normalize("NFKC", line))
        for line in text.splitlines()
    ]
    stop_labels = (
        "基金简称", "基金全称", "基金名称", "基金代码", "基金主代码", "基金管理人", "基金托管人", "基金合同生效日",
        "上市交易所", "基金类型", "交易币种", "交易代码", "运作方式", "开放频率",
    )
    for index, line in enumerate(lines):
        marker = line.find(label)
        if marker < 0:
            continue
        value = line[marker + len(label):].lstrip("：:")
        if not value:
            for candidate in lines[index + 1:index + 4]:
                if not candidate:
                    continue
                if any(candidate.startswith(stop) for stop in stop_labels):
                    break
                value = candidate
                break
        if value:
            for stop in stop_labels:
                position = value.find(stop)
                if position > 0:
                    value = value[:position]
            value = value.strip("：:，,；;。．")
            if len(value) >= 2 and not value.isdigit() and value not in stop_labels:
                return value
    return None


def _extract_fund_short_name(text: str) -> str | None:
    return _extract_labeled_fund_name(text, "基金简称")


def _extract_fund_full_name(text: str) -> str | None:
    return _extract_labeled_fund_name(text, "基金全称") or _extract_labeled_fund_name(text, "基金名称")


def _extract_product_name_from_filename(filename: str) -> str | None:
    stem = unicodedata.normalize("NFKC", filename.rsplit("/", 1)[-1])
    stem = re.sub(r"(?i)\.pdf$", "", stem)
    stem = re.sub(r"^20\d{2}[-_.年]\d{1,2}(?:[-_.月]\d{1,2}日?)?[_\s-]*", "", stem)
    stem = re.sub(r"^(?:定期报告|招募说明书|产品资料概要|基金产品资料概要)[_\s-]*", "", stem)
    match = re.search(
        r"(?P<name>[\u4e00-\u9fffA-Za-z0-9（）()·]{4,120}?基金)"
        r"(?=20\d{2}年|(?:更新的?|更新)?招募说明书|(?:基金)?产品资料概要|"
        r"年度报告|半年度报告|中期报告|第[1-4]季度报告|[_\-.]|$)",
        stem,
    )
    return match.group("name").strip(" _-.") if match else None


def _extract_fund_code(text: str) -> str | None:
    compact = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    for pattern in (
        r"基金主代码[:：]?([0-9]{6})",
        r"(?:基金代码|主代码)[:：]?([0-9]{6})(?![（(]后端[）)])",
        r"下属基金代码[:：]?([0-9]{6})",
        r"(?:基金代码|主代码)[:：]?([0-9]{6})",
    ):
        match = re.search(pattern, compact)
        if match:
            return match.group(1)
    return None


def _extract_fund_codes(text: str) -> list[str]:
    """Collect explicitly labelled master/share codes and front/back-end codes."""
    compact = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    labels = list(re.finditer(r"基金主代码|下属基金代码|基金代码|主代码|交易代码", compact))
    codes: list[str] = []
    for index, match in enumerate(labels):
        end = labels[index + 1].start() if index + 1 < len(labels) else min(len(compact), match.end() + 32)
        value = re.search(r"[0-9]{6}", compact[match.end():end])
        if value:
            codes.append(value.group(0))
    codes.extend(re.findall(r"([0-9]{6})(?=[（(](?:前端|后端)[）)])", compact))
    return list(dict.fromkeys(codes))


def _extract_front_back_codes(text: str) -> list[str]:
    """Collect explicitly labelled front-end and back-end fee trading codes."""
    compact = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    codes: list[str] = []
    for match in re.finditer(r"(?:前端|后端)(?:交易|收费)?代码", compact):
        value = re.search(r"[0-9]{6}", compact[match.end():match.end() + 24])
        if value:
            codes.append(value.group(0))
    codes.extend(re.findall(r"([0-9]{6})(?=[（(](?:前端|后端)[）)])", compact))
    return list(dict.fromkeys(codes))


def _filename_date_candidate(filename: str) -> tuple[date, str] | None:
    """Read only an explicit ISO date prefix; keep it separate from PDF dates."""
    basename = filename.rsplit("/", 1)[-1]
    match = re.match(r"^(20\d{2})[-_.](\d{1,2})[-_.](\d{1,2})(?=[_ .-]|$)", basename)
    if not match:
        return None
    try:
        parsed = date(*(int(part) for part in match.groups()))
    except ValueError:
        return None
    return parsed, match.group(0)


def _apply_consistent_batch_fund_names(documents: list[dict[str, Any]]) -> None:
    """Use one name field for each coded fund when every batch document has it."""
    by_code: dict[str, list[dict[str, Any]]] = {}
    for document in documents:
        code = document.get("fund_code")
        if code:
            by_code.setdefault(str(code), []).append(document)

    for group in by_code.values():
        if all(document.get("fund_short_name") for document in group):
            field = "fund_short_name"
        elif all(document.get("fund_full_name") for document in group):
            field = "fund_full_name"
        else:
            field = None
        for document in group:
            document["fund_name"] = (
                document.get(field) if field
                else document.get("fund_full_name") or document.get("fund_short_name") or document.get("fund_name")
            )


def _document_metadata(filename: str, content: bytes, role: str) -> dict[str, Any]:
    filename_date = _filename_date_candidate(filename)
    document = fitz.open(stream=content, filetype="pdf")
    try:
        page_records = [
            {"page": index + 1, "text": document[index].get_text()}
            for index in range(document.page_count)
        ]
        first_pages = [record["text"] for record in page_records[:3]]
        cover_text = first_pages[0] if first_pages else ""
        first_text = "\n".join(first_pages)
        all_text = "\n".join(record["text"] for record in page_records)
        compact_first_text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", first_text))
        compact_cover_text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", cover_text))
        auto_mode = role == "auto"
        classification_text = compact_first_text if auto_mode else compact_cover_text
        filename_text = unicodedata.normalize("NFKC", filename)
        filename_is_summary = "产品资料概要" in filename_text
        filename_is_prospectus = "招募说明书" in filename_text
        summary_position = classification_text.find("产品资料概要")
        prospectus_position = classification_text.find("招募说明书")
        prospectus_title_precedes_summary = (
            prospectus_position >= 0
            and (summary_position < 0 or prospectus_position < summary_position)
        )
        has_summary_context = summary_position >= 0 and any(
            marker in classification_text for marker in ("编制日期", "送出日期", "更新")
        )
        is_product_summary = filename_is_summary or (
            has_summary_context
            and not filename_is_prospectus
            and not prospectus_title_precedes_summary
        )
        is_periodic_report = bool(re.search(
            r"(?:20\d{2}|二[〇零0oO][一二三四五六七八九0-9]{2})年(?:第\s*[1-4一二三四]\s*季度|半年度|中期|年度)报告",
            classification_text,
        )) and not is_product_summary and not filename_is_prospectus
        is_prospectus = filename_is_prospectus or (
            "招募说明书" in classification_text
            and not is_product_summary
            and not is_periodic_report
        )
        detected_roles = [
            name for name, detected in (
                ("prospectus", is_prospectus),
                ("periodic_report", is_periodic_report),
                ("product_summary", is_product_summary),
            ) if detected
        ]
        if role == "auto":
            role = detected_roles[0] if len(detected_roles) == 1 else "unknown"
        report_subtype = (
            "annual" if re.search(r"年度报告", compact_cover_text)
            else "interim" if re.search(r"半年度报告|中期报告", compact_cover_text)
            else "quarterly" if re.search(r"季度报告", compact_cover_text)
            else None
        )
        quarter_match = re.search(r"第\s*([1-4一二三四])\s*季度", compact_cover_text)
        quarter_digit = {"一": "1", "二": "2", "三": "3", "四": "4"}
        report_quarter = quarter_digit.get(quarter_match.group(1), quarter_match.group(1)) if quarter_match else None
        name_text = first_text if auto_mode else cover_text
        full_product_name = (
            _extract_product_name(name_text, role)
            or _extract_fund_full_name(name_text)
            or _extract_product_name_from_filename(filename)
        )
        short_product_name = _extract_fund_short_name(name_text)
        product_name = full_product_name or short_product_name
        # Periodic reports may place the labelled fund-identity table after
        # cover, contents, and introductory pages. Search the complete report
        # text for explicitly labelled identity codes; prospectuses and
        # summaries keep the narrower opening context to avoid picking up
        # unrelated codes from examples later in those documents.
        identity_text = all_text if role == "periodic_report" else first_text
        code = _extract_fund_code(identity_text)
        identity_codes = _extract_fund_codes(identity_text)
        front_back_codes = _extract_front_back_codes(identity_text)
        if code and code not in identity_codes:
            identity_codes.insert(0, code)
        portfolio_period_end_interval: tuple[date, date] | None = None
        portfolio_period_end_quote: str | None = None
        portfolio_report_subtype: str | None = None
        performance_period_end_interval: tuple[date, date] | None = None
        performance_period_end_quote: str | None = None
        if role == "prospectus":
            date_interval, date_quote = _matching_date(first_text if auto_mode else cover_text)
            date_label = "招募说明书封面日期"
            if not date_interval:
                opening_text = "\n".join(record["text"] for record in page_records[:8])
                date_interval, date_quote = _matching_date(
                    opening_text,
                    labels=(
                        "其他所载内容截止日为",
                        "所载内容截止日为",
                        "所载内容截止日期为",
                        "内容截止日为",
                        "更新日期",
                        "公告日期",
                    ),
                    allow_unlabelled=False,
                )
                if not date_interval:
                    date_interval, date_quote = _matching_date(
                        opening_text,
                        labels=("主要人员情况截止日为",),
                        allow_unlabelled=False,
                    )
                if date_interval:
                    date_label = "招募说明书内容截止日"
            display_date_interval, display_date_quote, display_date_label = (
                date_interval, date_quote, date_label
            )
            report_send_date_interval = None
            report_send_date_quote = None
            portfolio_info = extract_prospectus_portfolio_period(page_records)
            if portfolio_info:
                try:
                    parsed_portfolio_date = date.fromisoformat(portfolio_info["value"])
                    portfolio_period_end_interval = (parsed_portfolio_date, parsed_portfolio_date)
                    portfolio_period_end_quote = portfolio_info.get("quote")
                    portfolio_report_subtype = portfolio_info.get("report_subtype")
                except ValueError:
                    pass
            performance_info = extract_prospectus_performance_period(page_records)
            if performance_info:
                try:
                    parsed_performance_date = date.fromisoformat(performance_info["value"])
                    performance_period_end_interval = (parsed_performance_date, parsed_performance_date)
                    performance_period_end_quote = performance_info.get("quote")
                except ValueError:
                    pass
        elif role == "product_summary":
            date_interval, date_quote = _matching_date(
                first_text,
                labels=("编制日期", "编制日", "送出日期"),
                allow_unlabelled=False,
            )
            if not date_interval:
                for match in _DATE_PATTERN.finditer(cover_text):
                    parsed = _date_interval(match)
                    if parsed:
                        date_interval = parsed
                        date_quote = match.group(0)
                        break
            if not date_interval:
                date_interval, date_quote = _matching_date(first_text)
            date_label = "产品资料概要编制日期"
            display_date_interval, display_date_quote, display_date_label = date_interval, date_quote, date_label
            report_send_date_interval, report_send_date_quote = _matching_date(
                first_text,
                labels=("送出日期", "公告日期", "披露日期"),
                allow_unlabelled=False,
            )
        elif role == "periodic_report":
            period_text = first_text if auto_mode else cover_text
            send_date_labels = (
                "报告送出日期", "送出日期", "报告披露日期", "披露日期", "公告日期",
            )
            send_date_positions = [
                position for label in send_date_labels
                if (position := period_text.find(label)) >= 0
            ]
            if send_date_positions:
                period_text = period_text[:min(send_date_positions)]
            display_date_interval, display_date_quote = _matching_date(period_text)
            display_date_label = "报告期末"
            report_send_date_interval, report_send_date_quote = _matching_date(
                first_text,
                labels=send_date_labels,
                allow_unlabelled=False,
            )
            date_interval = display_date_interval or report_send_date_interval
            date_quote = display_date_quote or report_send_date_quote
            date_label = "报告期末" if display_date_interval else "定期报告送出日期"
            if not display_date_interval:
                display_date_interval, display_date_quote = report_send_date_interval, report_send_date_quote
                display_date_label = date_label
        else:
            date_interval = date_quote = report_send_date_interval = report_send_date_quote = None
            display_date_interval = display_date_quote = None
            date_label = display_date_label = ""
        version_date_interval = None
        version_date_quote = None
        version_date_source = None
        if role == "prospectus" and date_interval:
            if date_interval[0] == date_interval[1]:
                version_date_interval = date_interval
                version_date_quote = date_quote
                version_date_source = "pdf"
            elif filename_date and date_interval[0] <= filename_date[0] <= date_interval[1]:
                version_date_interval = (filename_date[0], filename_date[0])
                version_date_quote = f"文件名日期前缀：{filename_date[1]}"
                version_date_source = "filename"
        compact_cover = re.sub(r"\s+", "", unicodedata.normalize("NFKC", cover_text))
        share_match = re.search(r"\([^()]*[\u3400-\u9fff]([A-Z])(?:类(?:份额)?|份额)?\)(?:基金产品资料概要|$)", compact_cover) if role == "product_summary" else None
        share_group_match = (
            re.search(r"\([^()]*[\u3400-\u9fff]([A-Z]/[A-Z])(?:类(?:基金)?份额|基金份额|类)?\)(?:基金产品资料概要|$)", compact_cover)
            if role == "product_summary" and not share_match
            else None
        )
        inception = None
        if role == "product_summary":
            compact_opening = re.sub(r"\s+", "", unicodedata.normalize("NFKC", first_text))
            start_match = re.search(r"基金合同生效日(?:期)?[:：]?(\d{4}年\d{1,2}月\d{1,2}日)", compact_opening)
            if start_match:
                inception, _ = _matching_date(start_match[1])
        return {
            "filename": filename,
            "filename_date_interval": _serialize_interval((filename_date[0], filename_date[0]) if filename_date else None),
            "filename_date_quote": f"文件名日期前缀：{filename_date[1]}" if filename_date else None,
            "filename_date_precision": "day" if filename_date else None,
            "page_count": document.page_count,
            "is_product_summary": is_product_summary,
            "is_prospectus": is_prospectus,
            "is_periodic_report": is_periodic_report,
            "detected_roles": detected_roles,
            "report_subtype": report_subtype,
            "report_quarter": report_quarter,
            "fund_name": product_name,
            "fund_full_name": full_product_name,
            "fund_short_name": short_product_name,
            "fund_code": code,
            "fund_codes": identity_codes,
            "front_back_codes": front_back_codes,
            "share_class": share_match[1] if share_match else None,
            "share_group": share_group_match[1] if share_group_match else None,
            "inception_date": inception[0].isoformat() if inception else None,
            "date_label": date_label,
            "date_interval": _serialize_interval(date_interval),
            "date_quote": date_quote,
            "date_precision": "day" if date_interval and date_interval[0] == date_interval[1] else "month",
            "version_date_interval": _serialize_interval(version_date_interval),
            "version_date_quote": version_date_quote,
            "version_date_source": version_date_source,
            "version_date_precision": "day" if version_date_interval and version_date_interval[0] == version_date_interval[1] else None,
            "report_send_date_interval": _serialize_interval(report_send_date_interval),
            "report_send_date_quote": report_send_date_quote,
            "portfolio_period_end_interval": _serialize_interval(portfolio_period_end_interval),
            "portfolio_period_end_quote": portfolio_period_end_quote,
            "portfolio_report_subtype": portfolio_report_subtype,
            "performance_period_end_interval": _serialize_interval(performance_period_end_interval),
            "performance_period_end_quote": performance_period_end_quote,
            "display_date_label": display_date_label,
            "display_date_interval": _serialize_interval(display_date_interval),
            "display_date_quote": display_date_quote,
            "display_date_precision": (
                "day" if display_date_interval and display_date_interval[0] == display_date_interval[1]
                else "month"
            ),
        }
    finally:
        document.close()


def _days_between_intervals(
    left: tuple[date, date], right: tuple[date, date],
) -> int:
    if left[0] <= right[1] and right[0] <= left[1]:
        return 0
    if left[1] < right[0]:
        return (right[0] - left[1]).days
    return (left[0] - right[1]).days


def _read_interval(value: dict[str, str] | None) -> tuple[date, date] | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value["start"]), date.fromisoformat(value["end"])
    except (KeyError, TypeError, ValueError):
        return None


def preflight_documents(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate document roles and collect identity/date facts for rule execution."""
    prospectus = _document_metadata(
        str(payload["prospectus_filename"]), payload["prospectus_content"], "prospectus"
    )
    periodic_report = _document_metadata(
        str(payload["periodic_filename"]), payload["periodic_content"], "periodic_report"
    )
    status = "READY"
    message = None
    if prospectus.get("is_product_summary") or prospectus.get("is_periodic_report"):
        status = "WRONG_TARGET_TYPE"
        message = "左侧文件识别为定期报告或产品资料概要，请上传招募说明书。"
    elif periodic_report.get("is_product_summary"):
        status = "WRONG_DOCUMENT_TYPE"
        message = "右侧文件识别为产品资料概要，请切换到“产品资料概要核对”模式后重新提交。"
    elif periodic_report.get("is_prospectus"):
        status = "WRONG_DOCUMENT_TYPE"
        message = "右侧文件识别为招募说明书，请上传定期报告。"
    left_interval = _read_interval(prospectus.get("date_interval"))
    right_interval = _read_interval(periodic_report.get("date_interval"))
    date_gap_days = _days_between_intervals(left_interval, right_interval) if left_interval and right_interval else None

    return {
        "status": status,
        "blocked": status != "READY",
        "message": message,
        # Diagnostic only: this compares a prospectus cover date with a
        # report-period date, which are different business facts. The
        # applicability decision belongs to the compiled Markdown rules.
        "date_gap_days": date_gap_days,
        "prospectus": prospectus,
        "periodic_report": periodic_report,
    }


def preflight_summary_documents(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate summary task roles and collect identity/date facts for rule execution."""
    documents = payload["documents"]
    summary = _document_metadata(documents["product_summary"]["filename"], documents["product_summary"]["content"], "product_summary")
    report_doc = documents.get("periodic_report")
    report = _document_metadata(report_doc["filename"], report_doc["content"], "periodic_report") if report_doc else None
    status, message = "READY", None
    if not summary.get("is_product_summary"):
        status, message = "WRONG_TARGET_TYPE", "左侧文件未识别为产品资料概要，请检查上传文件。"
    elif report and report.get("is_product_summary"):
        status, message = "WRONG_REFERENCE_TYPE", "主要依据文件识别为产品资料概要，应上传定期报告。"
    elif report and (report.get("is_prospectus") or not report.get("is_periodic_report")):
        status, message = "WRONG_REFERENCE_TYPE", "主要依据文件未识别为定期报告，请检查上传文件。"
    if "prospectus" in documents:
        prospectus = _document_metadata(documents["prospectus"]["filename"], documents["prospectus"]["content"], "prospectus")
        if status == "READY" and not prospectus.get("is_prospectus"):
            status, message = "WRONG_SUPPLEMENT_TYPE", "补充依据文件未识别为招募说明书，请检查上传文件。"
    else:
        prospectus = None
    if "previous_product_summary" in documents:
        previous_product_summary = _document_metadata(
            documents["previous_product_summary"]["filename"],
            documents["previous_product_summary"]["content"],
            "product_summary",
        )
        if status == "READY" and not previous_product_summary.get("is_product_summary"):
            status, message = "WRONG_SUPPLEMENT_TYPE", "上一期产品资料概要文件未识别为产品资料概要，请检查上传文件。"
    else:
        previous_product_summary = None
    extra = {}
    for role, doc in documents.items():
        if role.startswith("summary_report_"):
            extra[role] = _document_metadata(doc["filename"], doc["content"], "periodic_report")
            if status == "READY" and not extra[role].get("is_periodic_report"):
                status, message = "WRONG_SUPPLEMENT_TYPE", f"补充文件 {doc['filename']} 的实际类型与所选用途不符。"
    return {
        "status": status,
        "blocked": status != "READY",
        "message": message,
        "product_summary": summary,
        "periodic_report": report,
        "prospectus": prospectus,
        "previous_product_summary": previous_product_summary,
        **extra,
    }


def preflight_historical_documents(payload: dict[str, Any]) -> dict[str, Any]:
    """Read role and identity metadata for a prospectus plus independent reports.

    This performs document-type checks only. Report subtype, applicable dates,
    and source eligibility remain declared by the active Markdown execution
    plan and are evaluated by the comparison layer.
    """
    documents = payload.get("documents")
    if not isinstance(documents, dict) or "prospectus" not in documents:
        raise ValueError("HISTORICAL_PROSPECTUS_REQUIRED")
    if len(documents) < 2:
        raise ValueError("HISTORICAL_REPORT_REQUIRED")
    results = {}
    for role, item in documents.items():
        if role != "prospectus" and not role.startswith("historical_report_"):
            raise ValueError("HISTORICAL_DOCUMENT_ROLE_INVALID")
        normalized_role = "prospectus" if role == "prospectus" else "periodic_report"
        metadata = _document_metadata(str(item["filename"]), item["content"], normalized_role)
        is_valid = metadata.get("is_prospectus") if role == "prospectus" else metadata.get("is_periodic_report")
        results[role] = {**metadata, "blocked": not bool(is_valid)}
    return {
        "status": "READY" if all(not item["blocked"] for item in results.values()) else "WRONG_DOCUMENT_TYPE",
        "blocked": any(item["blocked"] for item in results.values()),
        "message": None if all(not item["blocked"] for item in results.values()) else "文件类别与历年业绩核对要求不符。",
        "documents": results,
    }
