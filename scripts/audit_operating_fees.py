"""统计本地产品资料概要中的基金运作相关费用，输出 JSON 供人工复核。"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pymupdf

from app.chapter_sources import markdown_rows
from app.pdf_document import verified_conversion


def inspect_pdf(path: Path) -> dict:
    result = {"file": str(path), "status": "unresolved", "pages": [], "rows": [], "section": ""}
    with pymupdf.open(path) as pdf:
        pages = [page.get_text() for page in pdf]
    starts = [index for index, text in enumerate(pages) if "基金运作相关费用" in text]
    if len(starts) != 1:
        result["reason"] = f"章节标题命中 {len(starts)} 次"
        return result
    start = starts[0]
    section = "\f".join(pages[start:]).split("基金运作相关费用", 1)[1]
    end = re.search(r"(?:基金运作综合费用测算|四[、.、]\s*风险)", section)
    if not end:
        result["reason"] = "未确认章节终点"
        return result
    section = section[:end.start()]
    result["section"] = section
    result["pages"] = list(range(start + 1, start + 2 + section.count("\f")))
    converted = verified_conversion(path.read_bytes())
    if not converted["verification"]["ok"]:
        result["reason"] = "PDF 转换未通过完整性检查"
        return result
    reader = converted["reader_markdown"]
    heading = reader.find("基金运作相关费用")
    if heading < 0:
        result["reason"] = "Markdown 未识别章节"
        return result
    body = reader[heading:]
    end_md = re.search(r"(?:基金运作综合费用测算|四[、.、]\s*风险)", body)
    if not end_md:
        result["reason"] = "Markdown 未确认章节终点"
        return result
    for block in re.findall(r"(?is)<table\b[^>]*>.*?</table>", body[:end_md.start()]):
        rows = markdown_rows(block)
        if rows and any("费用类别" in cell or "费用项目" in cell for cell in rows[0]):
            result["rows"].extend(row for row in rows[1:] if row)
    if not result["rows"]:
        result["reason"] = "费用表结构未识别，需要人工核对"
        return result
    result["status"] = "extracted"
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="统计本地基金产品资料概要的运作费用")
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    files = sorted(path for path in args.directory.rglob("*.pdf") if "产品资料概要" in path.name)
    results = []
    for path in files:
        try:
            results.append(inspect_pdf(path))
        except Exception as exc:
            results.append({"file": str(path), "status": "unresolved", "reason": f"{type(exc).__name__}: {exc}"})
    counts = Counter(row[0].strip() for item in results for row in item.get("rows", []) if row[0].strip())
    print(json.dumps({"files": len(files), "extracted": sum(r["status"] == "extracted" for r in results),
                      "category_counts": dict(counts), "documents": results}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
