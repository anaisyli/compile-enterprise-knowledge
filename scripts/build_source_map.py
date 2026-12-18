#!/usr/bin/env python3
"""Generate a deterministic, zero-token Markdown source map for a vault.

Strict classification rules (never guess by scanning full body text):
  1. Explicit `Category:` / `Categories:` / `分类：` line in the product page;
  2. Explicit `<ProductName> · <CategoryName>` subtitle line in the product page;
  3. Exact `## <ProductName>` heading match inside a category page (`产品分类-*.md`).
  If none matches, place under `未分类产品资料` rather than guessing.

Supports:
  - Product map (default) or full multi-module map (`--all-modules`);
  - Printing to stdout, writing via `--output`, or updating `产品-总览.md` in place (`--update-overview`).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from kb_common import parse_frontmatter
from kb_index import extract_models


SOURCE_ROOT = Path("02_源资料/10_净化原文")
SKIP_HEADINGS = {"Skip to content", "来源", "另见", "导航", "目录"}
CATEGORY_FIELD_RE = re.compile(r"(?im)^(?:.*?\b)?Categor(?:y|ies)\s*[:：]\s*([^\n]+?)\s*$")
CATEGORY_ZH_RE = re.compile(r"(?im)^(?:产品)?分类\s*[:：]\s*([^\n]+?)\s*$")
DOT_SUBTITLE_RE = re.compile(r"(?m)^([^\n·]{2,60})\s*·\s*([A-Za-z][A-Za-z0-9 &/\-]{2,50})\s*$")
MODULE_LABELS = {
    "10_公司概述": "10_公司概述",
    "20_产品介绍": "20_产品介绍",
    "30_解决方案": "30_解决方案",
    "40_合作案例": "40_合作案例",
    "50_行业知识与洞察": "50_行业知识与洞察",
    "60_FAQ": "60_FAQ",
    "70_其他": "70_其他",
}


def _clean_product_name(stem: str) -> tuple[str, int]:
    """Strip common folder prefixes, site suffixes, and dedup hashes; return (clean_name, rank)."""
    body = re.sub(r"^(?:单品目录|产品详情|产品页|产品系列|产品)-", "", stem)
    rank = 1
    if "Research Catalog" in body:
        rank = 0
    elif re.search(r"_[0-9a-f]{6}$", body):
        rank = 3
    clean = re.sub(r"\s*[–—-]\s*(?:Research Catalog|b2bpeptides)(?:_[0-9a-f]{6})?$", "", body).strip()
    clean = re.sub(r"_[0-9a-f]{6}$", "", clean).strip()
    return clean or stem, rank


def _match_known_category(raw_cat: str, known_by_lower: dict[str, str]) -> str:
    """Resolve an explicit category string against known category names (preferring more specific over 'Peptides')."""
    parts = [p.strip() for p in re.split(r"[,，;/|]+", raw_cat) if p.strip()]
    specific: list[str] = []
    generic: list[str] = []
    for part in parts:
        low = part.casefold()
        if low in known_by_lower:
            name = known_by_lower[low]
            if low in {"peptides", "powder", "all products", "products"}:
                generic.append(name)
            else:
                specific.append(name)
    if specific:
        return specific[0]
    if generic:
        return generic[0]
    # If the page explicitly names a category not yet in category pages, keep it (except generic 'Peptides').
    for part in parts:
        if part.casefold() not in {"peptides", "powder", "all products", "products"}:
            return part
    return ""


def _extract_explicit_category(raw: str, prod_name: str, known_by_lower: dict[str, str]) -> str:
    """Extract category ONLY from explicit Category/分类 fields or `<Product> · <Category>` subtitle."""
    body = raw.split("\n---\n", 1)[-1] if raw.startswith("---\n") else raw
    # 1. Explicit `Category: ...` or `Categories: ...`
    for m in CATEGORY_FIELD_RE.finditer(body):
        cat = _match_known_category(m.group(1), known_by_lower)
        if cat:
            return cat
    for m in CATEGORY_ZH_RE.finditer(body):
        cat = _match_known_category(m.group(1), known_by_lower)
        if cat:
            return cat
    # 2. Explicit `<ProductName> · <CategoryName>` subtitle near the top of the product section
    norm_prod = re.sub(r"[\s\-_]+", "", prod_name).casefold()
    for m in DOT_SUBTITLE_RE.finditer(body):
        left, right = m.group(1).strip(), m.group(2).strip()
        norm_left = re.sub(r"[\s\-_]+", "", left).casefold()
        if norm_left == norm_prod or norm_prod in norm_left or norm_left in norm_prod:
            cat = _match_known_category(right, known_by_lower)
            if cat:
                return cat
    return ""


def scan_product_sources(vault: Path) -> dict[str, Any]:
    """Collect deduplicated product source pages and non-product module files under 02_源资料/10_净化原文."""
    src_root = vault / SOURCE_ROOT
    if not src_root.is_dir():
        return {"categories": [], "products": [], "modules": {}}

    categories: dict[str, dict[str, Any]] = {}
    products: dict[str, dict[str, Any]] = {}
    module_docs: dict[str, list[dict[str, Any]]] = {}

    # Pass 1: collect category pages and their explicit `## <ProductName>` headings
    all_mds = [md for md in sorted(src_root.rglob("*.md")) if not md.name.startswith("00_")]
    parsed_docs: list[tuple[Path, str, dict[str, str], list[str], tuple[str, ...], str]] = []
    for md in all_mds:
        raw = md.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        fm = parse_frontmatter(raw)
        status = fm.get("status", "有效")
        if status in {"已失效", "待重整"}:
            continue
        rel_parts = md.relative_to(src_root).parts
        rel_no_ext = md.relative_to(vault).with_suffix("").as_posix()
        headings = [
            line[3:].strip()
            for line in raw.splitlines()
            if line.startswith("## ") and line[3:].strip() not in SKIP_HEADINGS
        ]
        parsed_docs.append((md, raw, fm, headings, rel_parts, rel_no_ext))
        if "产品分类" in rel_parts or md.stem.startswith("产品分类-"):
            cat_name, rank = _clean_product_name(re.sub(r"^产品分类-", "", md.stem))
            key = cat_name.casefold()
            entry = categories.setdefault(key, {"name": cat_name, "files": [], "heading_products": set()})
            entry["files"].append((rank, rel_no_ext, md.stem))
            for h in headings:
                entry["heading_products"].add(re.sub(r"[\s\-_]+", "", h).casefold())

    known_by_lower = {k: v["name"] for k, v in categories.items()}

    # Pass 2: classify product pages strictly via explicit Category/subtitle/heading, and index other modules
    for md, raw, fm, headings, rel_parts, rel_no_ext in parsed_docs:
        if "产品分类" in rel_parts or md.stem.startswith("产品分类-"):
            continue
        module = fm.get("module", "") or "70_其他"
        is_single_product = (
            "单品目录" in rel_parts
            or md.stem.startswith(("单品目录-", "产品详情-"))
        )
        if not is_single_product:
            module_docs.setdefault(module, []).append({
                "title": fm.get("title") or md.stem,
                "path": rel_no_ext,
                "stem": md.stem,
                "headings": headings[:5],
            })
            continue

        prod_name, rank = _clean_product_name(md.stem)
        key = prod_name.casefold()
        entry = products.setdefault(key, {"name": prod_name, "rank": rank, "files": [], "category": "", "category_rank": 99})
        if rank < entry["rank"]:
            entry["name"] = prod_name
            entry["rank"] = rank
        site_tag = "RC" if "Research Catalog" in md.stem else ("B2B" if "b2bpeptides" in md.stem else (rel_parts[0] if len(rel_parts) > 1 else "原文"))
        entry["files"].append((rank, site_tag, rel_no_ext, md.stem, headings[:3]))

        explicit_cat = _extract_explicit_category(raw, prod_name, known_by_lower)
        if explicit_cat and rank < entry["category_rank"]:
            entry["category"] = explicit_cat
            entry["category_rank"] = rank

    # Pass 3: backfill remaining uncategorized products ONLY from exact `## <ProductName>` heading in category pages
    for item in products.values():
        item["files"].sort(key=lambda x: x[0])
        if item["category"]:
            continue
        norm_p = re.sub(r"[\s\-_]+", "", item["name"]).casefold()
        matched_cats = [
            c_info["name"]
            for c_key, c_info in categories.items()
            if c_key not in {"peptides", "powder", "all products", "products"} and norm_p in c_info["heading_products"]
        ]
        if len(matched_cats) == 1:
            item["category"] = matched_cats[0]
        else:
            item["category"] = "未分类产品资料"

    cat_list = []
    for c_info in sorted(categories.values(), key=lambda x: x["name"].casefold()):
        c_info["files"].sort(key=lambda x: x[0])
        cat_list.append({"name": c_info["name"], "files": [f[1] for f in c_info["files"]]})

    prod_list = [
        {
            "name": item["name"],
            "category": item["category"],
            "files": [{"tag": f[1], "path": f[2], "stem": f[3], "headings": f[4]} for f in item["files"]],
        }
        for item in sorted(products.values(), key=lambda x: x["name"].casefold())
    ]
    return {"categories": cat_list, "products": prod_list, "modules": module_docs}


def render_markdown(data: dict[str, Any], *, all_modules: bool = False) -> str:
    by_cat: dict[str, list[dict[str, Any]]] = {}
    for p in data["products"]:
        by_cat.setdefault(p["category"], []).append(p)

    lines = ["## 各大类具体单品原件地图（点击直达具体产品页）", ""]
    for cat_name in sorted(by_cat, key=lambda x: (x == "未分类产品资料", x.casefold())):
        items = by_cat[cat_name]
        lines.append(f"### {cat_name}（共 {len(items)} 款）")
        lines.append("")
        for item in items:
            seen_tags: set[str] = set()
            links = []
            for f in item["files"]:
                if f["tag"] in seen_tags:
                    continue
                seen_tags.add(f["tag"])
                hint = f"（{' / '.join(f['headings'][:2])}）" if f["headings"] else ""
                links.append(f"[[{f['path']}|{f['tag']} 详情页]]{hint}")
            lines.append(f"- **{item['name']}**：{'；'.join(links)}")
        lines.append("")

    if all_modules and data.get("modules"):
        lines.extend(["## 其他模块原件地图（按模块列出文件与主要小节）", ""])
        for mod_key in sorted(data["modules"]):
            docs = data["modules"][mod_key]
            if not docs:
                continue
            lines.append(f"### {MODULE_LABELS.get(mod_key, mod_key)}（{len(docs)} 份）")
            lines.append("")
            for d in docs[:30]:
                sec = f"（{' / '.join(d['headings'][:3])}）" if d["headings"] else ""
                lines.append(f"- [[{d['path']}|{d['title']}]]{sec}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def update_overview_file(vault: Path, data: dict[str, Any]) -> Path:
    """Replace the `## 二、各大类具体单品原件地图` or `## 各大类具体单品原件地图` block inside 产品-总览.md."""
    ov = vault / "03_正式知识/10_客户知识/20_产品介绍/产品-总览.md"
    if not ov.is_file():
        raise FileNotFoundError(f"找不到 {ov}")
    block = render_markdown(data, all_modules=False).strip()
    txt = ov.read_text(encoding="utf-8")
    pattern = re.compile(r"## (?:二、)?各大类具体单品原件地图.*?(?=\n## |\Z)", flags=re.S)
    if pattern.search(txt):
        new_block = block.replace("## 各大类具体单品原件地图", "## 二、各大类具体单品原件地图", 1) if "## 二、各大类具体单品原件地图" in txt else block
        txt = pattern.sub(lambda _m: new_block, txt, count=1)
    else:
        txt = txt.rstrip() + "\n\n" + block + "\n"
    ov.write_text(txt, encoding="utf-8")
    return ov


def _clean_snippet(lines: list[str], max_chars: int = 90) -> str:
    """Extract a concise, readable first-line summary from a section body."""
    cleaned: list[str] = []
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith((">", "![[", "---", "<!--")):
            continue
        s = re.sub(r"!\[\[[^\]]+\]\]", "", s)
        s = re.sub(r"\[\[([^\]|]+)\|([^\]]+)\]\]", r"\2", s)
        s = re.sub(r"\[\[([^\]]+)\]\]", r"\1", s)
        s = re.sub(r"</?[A-Za-z][^>]*>", " ", s)
        s = re.sub(r"\s+", " ", s).strip(" |-•*")
        if not s or s.lower() in {"request information", "read more", "description", "additional information"}:
            continue
        cleaned.append(s)
        if sum(len(x) for x in cleaned) >= max_chars:
            break
    joined = " / ".join(cleaned)
    return (joined[:max_chars].rstrip() + "…") if len(joined) > max_chars else joined


def scan_section_outline(vault: Path) -> list[dict[str, Any]]:
    """Extract per-section / per-page / per-slide / per-sheet outline entries across ALL source formats.

    Covers Word, Excel, PPT, PDF catalogs, website pages, and local docs uniformly so an agent
    can group cross-file sections (e.g. Word section 3 + PPT slide 12 + PDF page 8) by topic
    using minimal tokens.
    """
    src_root = vault / SOURCE_ROOT
    if not src_root.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for md in sorted(src_root.rglob("*.md")):
        if md.name.startswith("00_"):
            continue
        raw = md.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        fm = parse_frontmatter(raw)
        if fm.get("status", "有效") in {"已失效", "待重整"}:
            continue
        rel_no_ext = md.relative_to(vault).with_suffix("").as_posix()
        rel_folder = md.relative_to(src_root).parent.as_posix()
        module = fm.get("module", "") or "70_其他"
        title = fm.get("title") or md.stem
        body = raw.split("\n---\n", 1)[-1] if raw.startswith("---\n") else raw

        sections_list: list[tuple[str, list[str]]] = []
        cur_head = "正文"
        cur_lines: list[str] = []
        for line in body.splitlines():
            if line.startswith("## "):
                if cur_lines and cur_head not in SKIP_HEADINGS:
                    sections_list.append((cur_head, cur_lines))
                cur_head = line[3:].strip()
                cur_lines = []
            elif not line.startswith("# "):
                cur_lines.append(line)
        if cur_lines and cur_head not in SKIP_HEADINGS:
            sections_list.append((cur_head, cur_lines))

        sec_summaries = []
        for head, lines in sections_list:
            text_blob = "\n".join(lines)
            snippet = _clean_snippet(lines)
            models = extract_models(f"{head}\n{text_blob}")[:6]
            if not snippet and not models:
                continue
            sec_summaries.append({
                "heading": head,
                "link": f"[[{rel_no_ext}#{head}|{title} · {head}]]",
                "snippet": snippet,
                "models": models,
            })
        if sec_summaries:
            entries.append({
                "title": title,
                "path": rel_no_ext,
                "folder": rel_folder,
                "module": module,
                "section_count": len(sec_summaries),
                "sections": sec_summaries,
            })
    return entries


def render_section_outline(entries: list[dict[str, Any]]) -> str:
    """Render compact cross-format section outline grouped by folder/document."""
    lines = [
        "# 全库跨格式小节清单（供轻归类连线用）",
        "",
        f"> 共扫描 **{len(entries)}** 份有效源文档（覆盖 Word / Excel / PPT / PDF 画册 / 官网 / 本地资料）。",
        "",
    ]
    for doc in entries:
        lines.append(f"## {doc['title']}（`{doc['folder']}`｜模块：`{doc['module']}`｜共 {doc['section_count']} 节/页）")
        lines.append("")
        for sec in doc["sections"]:
            m_str = f"｜型号：{', '.join(sec['models'])}" if sec["models"] else ""
            lines.append(f"- {sec['link']}：{sec['snippet']}{m_str}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a zero-token source map or cross-format section outline.")
    parser.add_argument("--vault", required=True, help="Knowledge base vault folder")
    parser.add_argument("--outline", action="store_true", help="Export cross-format per-section/page/slide/sheet outline across all source files")
    parser.add_argument("--all-modules", action="store_true", help="Also include non-product module source maps")
    parser.add_argument("--update-overview", action="store_true", help="Update 03_正式知识/10_客户知识/20_产品介绍/产品-总览.md in place")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of Markdown")
    parser.add_argument("--output", help="Write Markdown/JSON to this file path")
    args = parser.parse_args()
    vault = Path(args.vault).resolve()
    if args.outline:
        entries = scan_section_outline(vault)
        out = json.dumps(entries, ensure_ascii=False, indent=2) if args.json else render_section_outline(entries)
        if args.output:
            Path(args.output).resolve().write_text(out, encoding="utf-8")
        else:
            print(out)
        return 0
    data = scan_product_sources(vault)
    if args.update_overview:
        target = update_overview_file(vault, data)
        print(json.dumps({"updated": str(target), "categories": len(data["categories"]), "products": len(data["products"])}, ensure_ascii=False, indent=2))
        return 0
    out = json.dumps(data, ensure_ascii=False, indent=2) if args.json else render_markdown(data, all_modules=args.all_modules)
    if args.output:
        Path(args.output).resolve().write_text(out, encoding="utf-8")
    else:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
