#!/usr/bin/env python3
"""Generate a deterministic, zero-token Markdown source map for a vault's products/items.

Scans `02_源资料/10_净化原文/` to group deduplicated product pages and catalog sections
under their product categories, outputting clickable Obsidian links straight to source
files and sections. Designed for ADR-0005 light-mode `产品-总览.md` pages so both humans
in Obsidian and writing agents share the exact same category -> product -> source map.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from kb_common import parse_frontmatter


SOURCE_ROOT = Path("02_源资料/10_净化原文")
SKIP_HEADINGS = {"Skip to content", "来源", "另见", "导航", "目录"}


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


def scan_product_sources(vault: Path) -> dict[str, Any]:
    """Collect deduplicated product source pages and category pages under 02_源资料/10_净化原文."""
    src_root = vault / SOURCE_ROOT
    if not src_root.is_dir():
        return {"categories": [], "products": []}

    categories: dict[str, dict[str, Any]] = {}
    products: dict[str, dict[str, Any]] = {}

    for md in sorted(src_root.rglob("*.md")):
        if md.name.startswith("00_"):
            continue
        raw = md.read_text(encoding="utf-8", errors="replace")
        fm = parse_frontmatter(raw)
        status = fm.get("status", "有效")
        if status in {"已失效", "待重整"}:
            continue
        module = fm.get("module", "")
        rel_parts = md.relative_to(src_root).parts
        rel_no_ext = md.relative_to(vault).with_suffix("").as_posix()
        headings = [
            line[3:].strip()
            for line in raw.splitlines()
            if line.startswith("## ") and line[3:].strip() not in SKIP_HEADINGS
        ]

        if "产品分类" in rel_parts or md.stem.startswith("产品分类-"):
            cat_name, rank = _clean_product_name(re.sub(r"^产品分类-", "", md.stem))
            key = cat_name.casefold()
            entry = categories.setdefault(key, {"name": cat_name, "files": [], "text": ""})
            entry["files"].append((rank, rel_no_ext, md.stem))
            entry["text"] += "\n" + raw.casefold()
            continue

        is_product = (
            module == "20_产品介绍"
            or "单品目录" in rel_parts
            or "产品画册" in rel_parts
            or md.stem.startswith(("单品目录-", "产品-", "产品系列-"))
        )
        if not is_product:
            continue

        prod_name, rank = _clean_product_name(md.stem)
        key = prod_name.casefold()
        entry = products.setdefault(key, {"name": prod_name, "rank": rank, "files": [], "category": ""})
        if rank < entry["rank"]:
            entry["name"] = prod_name
            entry["rank"] = rank
        site_tag = "RC" if "Research Catalog" in md.stem else ("B2B" if "b2bpeptides" in md.stem else (rel_parts[0] if len(rel_parts) > 1 else "原文"))
        entry["files"].append((rank, site_tag, rel_no_ext, md.stem, headings[:3]))
        if not entry["category"]:
            low = raw.casefold()
            for c_key, c_info in categories.items():
                if c_key in low:
                    entry["category"] = c_info["name"]
                    break

    # Backfill product categories from category page mentions
    for item in products.values():
        item["files"].sort(key=lambda x: x[0])
        if item["category"]:
            continue
        pname = item["name"].casefold()
        for c_info in categories.values():
            if pname and pname in c_info["text"]:
                item["category"] = c_info["name"]
                break
        if not item["category"]:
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
    return {"categories": cat_list, "products": prod_list}


def render_markdown(data: dict[str, Any]) -> str:
    by_cat: dict[str, list[dict[str, Any]]] = {}
    for p in data["products"]:
        by_cat.setdefault(p["category"], []).append(p)

    lines = ["## 各大类具体单品原件地图（点击直达具体产品页）", ""]
    for cat_name in sorted(by_cat, key=lambda x: (x == "未分类产品资料", x.casefold())):
        items = by_cat[cat_name]
        lines.append(f"### {cat_name}（共 {len(items)} 项）")
        lines.append("")
        for item in items:
            seen_tags: set[str] = set()
            links = []
            for f in item["files"]:
                if f["tag"] in seen_tags and len(links) >= 2:
                    continue
                seen_tags.add(f["tag"])
                hint = f"（{' / '.join(f['headings'][:2])}）" if f["headings"] else ""
                links.append(f"[[{f['path']}|{f['tag']} 详情页]]{hint}")
            lines.append(f"- **{item['name']}**：{'；'.join(links)}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a zero-token category -> product -> source file map.")
    parser.add_argument("--vault", required=True, help="Knowledge base vault folder")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of Markdown")
    parser.add_argument("--output", help="Optional output file path")
    args = parser.parse_args()
    vault = Path(args.vault).resolve()
    data = scan_product_sources(vault)
    out = json.dumps(data, ensure_ascii=False, indent=2) if args.json else render_markdown(data)
    if args.output:
        Path(args.output).resolve().write_text(out, encoding="utf-8")
    else:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
