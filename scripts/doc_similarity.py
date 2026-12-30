"""Content-based checks on extracted documents: duplicate copies, likely old/new versions, and certificates.

Everything here reads what extraction already produced (docs.jsonl + blocks.jsonl). File names are never
used to decide; they are only shown to the person who decides. Results are reminders for the internal
MAT ledger: nothing is removed, superseded or moved automatically.

    python doc_similarity.py --out <run folder>      # print what would be reported, read-only
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Any

SHINGLE = 8            # characters per fingerprint piece
SAMPLE_MOD = 4         # keep one piece in four (stable, by hash) to bound memory on large vaults
MIN_PIECES = 25        # documents with less text than this are too short to compare
COMMON_SHARE = 0.03    # pieces found in more than this share of documents are boilerplate (site menus, footers)
COMMON_FLOOR = 6       # ...but never treat a piece as boilerplate below this many documents
SAME = 0.90            # Jaccard of text pieces: same content (copy, or the same file in two formats)
VERSION = 0.50         # Jaccard of text pieces: likely an older/newer edition
CONTAINED = 0.85       # share of the smaller document found in the larger: part of a bigger catalogue
CONTAIN_SIZE = 2.0     # ...and the larger one is at least this many times bigger
MODEL_MIN = 3          # cross-language rule needs this many models on each side
MODEL_SAME = 0.80      # Jaccard of model sets for the cross-language rule
PAGE_RATIO = 0.75      # page counts within this ratio for the cross-language rule
NUMBERS_SAME = 0.90    # figures shared by a copy or a likely older/newer edition
PRODUCT_CODES_MAX = 50 # above this many codes a document is a catalogue; editions add and drop codes
NUMBERS_LANG = 0.70    # figures shared by the same document in another language

SKIP_STATUSES = {"dropped", "removed"}

CERT_SIGNALS: dict[str, re.Pattern[str]] = {
    "证书编号": re.compile(r"证书(?:编号|号码|号)|注册号|certificate\s*(?:no|number|#)|cert\.?\s*no|registration\s*no", re.I),
    "有效期": re.compile(r"有效期|有效日期|valid\s*(?:until|till|through|to)|expir(?:y|ation|es)|date\s*of\s*expiry", re.I),
    "发证": re.compile(r"发证|颁发|签发|认证机构|issued\s*(?:by|on|date)|date\s*of\s*issue|certification\s*body", re.I),
    "认证机构": re.compile(r"(?<![A-Za-z])(?:SGS|T[ÜU]V|CNAS|Intertek|Bureau\s*Veritas|CQC|CQM|UKAS|IAF|DNV|NQA|BSI|CCC)(?![A-Za-z])"),
    "标准号": re.compile(r"(?<![A-Za-z0-9])(?:ISO|IATF|GB/T|GB|EN|IEC|OHSAS)\s*\d{3,5}(?![0-9])", re.I),
    "专利号": re.compile(r"专利号|ZL\s*\d{4}\s*\d|授权公告号|patent\s*no", re.I),
}
CERT_MIN_SIGNALS = 3   # distinct signals needed
CERT_OWN = {"证书编号", "有效期", "专利号"}  # at least one of these: what only the certificate itself carries
CERT_MAX_PAGES = 6     # longer documents (catalogues, manuals) only mention certificates
CERT_MAX_CHARS = 8000  # the longest real certificate seen (ISO three-in-one, 6 pages) is about 7,000 characters
CERT_FORMATS = {".pdf", ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".heic"}
COMPANY_MODULE = "10_公司概述"


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").casefold()
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"[\W_]+", "", text)


def _pieces(text: str) -> set[int]:
    flat = _norm(text)
    out: set[int] = set()
    for i in range(0, max(0, len(flat) - SHINGLE + 1)):
        h = int.from_bytes(hashlib.blake2b(flat[i:i + SHINGLE].encode("utf-8"), digest_size=8).digest(), "big")
        if h % SAMPLE_MOD == 0:
            out.add(h)
    return out


def _numbers(text: str) -> set[str]:
    """Figures in the text. They survive translation and change between sibling products (size, power)."""
    flat = unicodedata.normalize("NFKC", text or "")
    # Digit runs, not decimals: PDF and Excel extraction split "0.76" / "1.14" differently.
    return {n for n in re.findall(r"\d+", flat) if len(n) >= 2}


def _shape(code: str) -> str:
    return re.sub(r"[A-Z]", "A", re.sub(r"\d", "9", code))


def _product_code(code: str) -> bool:
    return len(code) >= 3 and code[0].isalpha() and bool(re.search(r"\d", code))


def different_products(a: set[str], b: set[str]) -> bool:
    """Each side names a code of the same pattern that the other lacks (SW-2001 / SW-1001, G3H / G3F).

    That is how sibling products on one template differ. A code that is part of the other (G2H inside
    BL-GD-G2H) is the same product written two ways. Catalogues list many codes and gain or lose some
    between editions, so the check only applies to short lists.
    """
    if not a or not b or min(len(a), len(b)) > PRODUCT_CODES_MAX:
        return False
    only_a = [c for c in a - b if _product_code(c)]
    only_b = [c for c in b - a if _product_code(c)]
    for x in only_a:
        for y in only_b:
            if x in y or y in x:
                continue
            if _shape(x) == _shape(y) and x[:2] == y[:2]:
                return True
    return False


def _overlap(a: set[Any], b: set[Any]) -> float:
    return len(a & b) / len(a | b) if (a or b) else 0.0


def _int(value: Any) -> int:
    try:
        return int(str(value).strip() or 0)
    except ValueError:
        return 0


def _models(text: str) -> set[str]:
    try:
        from kb_index import extract_models
    except Exception:  # pragma: no cover - kb_index always ships with the skill
        return set()
    return {m.upper().replace(" ", "") for m in extract_models(text)}


def _comparable(doc: dict[str, Any]) -> bool:
    return (doc.get("origin") != "website" and not doc.get("unpublished")
            and doc.get("item_id") != "knowledge-points" and doc.get("tier") in {"T1", "T2", "T3"})


def doc_texts(docs: dict[str, dict[str, Any]], blocks: list[dict[str, Any]]) -> dict[str, str]:
    parts: dict[str, list[str]] = defaultdict(list)
    for block in blocks:
        doc_id = block.get("doc_id")
        if doc_id in docs and block.get("status") not in SKIP_STATUSES and block.get("text"):
            parts[doc_id].append(str(block["text"]))
    return {doc_id: "\n".join(chunks) for doc_id, chunks in parts.items()}


def _extension(doc: dict[str, Any]) -> str:
    return Path(str(doc.get("original_name") or doc.get("package_path") or "")).suffix.casefold()


def version_pairs(docs: dict[str, dict[str, Any]], blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pairs of documents whose extracted content looks like copies, editions or parts of one another."""
    texts = doc_texts(docs, blocks)
    cards: dict[str, dict[str, Any]] = {}
    for doc_id, doc in docs.items():
        if not _comparable(doc):
            continue
        text = texts.get(doc_id, "")
        cards[doc_id] = {"pieces": _pieces(text), "models": _models(text), "pages": _int(doc.get("pages")),
                         "numbers": _numbers(text),
                         "cert": is_certificate(certificate_signals(text))}
    usable = {d: c for d, c in cards.items() if len(c["pieces"]) >= MIN_PIECES}

    owners: dict[int, list[str]] = defaultdict(list)
    for doc_id, card in usable.items():
        for piece in card["pieces"]:
            owners[piece].append(doc_id)
    limit = max(COMMON_FLOOR, int(len(usable) * COMMON_SHARE))
    shared: dict[tuple[str, str], int] = defaultdict(int)
    for holders in owners.values():
        if len(holders) < 2 or len(holders) > limit:
            continue
        holders = sorted(holders)
        for i, a in enumerate(holders):
            for b in holders[i + 1:]:
                shared[(a, b)] += 1

    pairs: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def disjoint_models(a: dict[str, Any], b: dict[str, Any]) -> bool:
        return bool(a["models"]) and bool(b["models"]) and not (a["models"] & b["models"])

    for (a, b), common in shared.items():
        ca, cb = usable[a], usable[b]
        # Same template, different products: never one group.
        if disjoint_models(ca, cb) or different_products(ca["models"], cb["models"]):
            continue
        union = len(ca["pieces"]) + len(cb["pieces"]) - common
        jaccard = common / union if union else 0.0
        small, large = sorted((len(ca["pieces"]), len(cb["pieces"])))
        contained = common / small if small else 0.0
        # Sibling products on one template share wording but not figures (size, power); copies and
        # editions keep almost all figures.
        figures = _overlap(ca["numbers"], cb["numbers"]) >= NUMBERS_SAME
        # Certificates of one company share almost all wording (QMS / EMS / OHSMS); only true copies count.
        both_certs = ca["cert"] and cb["cert"]
        if jaccard >= SAME and figures:
            kind = "same_format" if _extension(docs[a]) != _extension(docs[b]) else "same"
        elif both_certs:
            continue
        elif jaccard >= VERSION and figures:
            kind = "version"
        elif contained >= CONTAINED and large >= small * CONTAIN_SIZE:
            kind = "contained"
        else:
            continue
        seen.add((a, b))
        pairs.append({"a": a, "b": b, "kind": kind, "text": round(jaccard, 2), "contained": round(contained, 2),
                      "small": a if len(ca["pieces"]) <= len(cb["pieces"]) else b})

    # Different languages share no text; fall back on model lists and page counts.
    with_models = sorted(d for d, c in cards.items() if len(c["models"]) >= MODEL_MIN)
    by_model: dict[str, list[str]] = defaultdict(list)
    for doc_id in with_models:
        for model in cards[doc_id]["models"]:
            by_model[model].append(doc_id)
    candidates: set[tuple[str, str]] = set()
    for holders in by_model.values():
        if 2 <= len(holders) <= limit:
            for i, a in enumerate(holders):
                for b in holders[i + 1:]:
                    candidates.add((a, b))
    for a, b in sorted(candidates - seen):
        ma, mb = cards[a]["models"], cards[b]["models"]
        model_j = len(ma & mb) / len(ma | mb)
        pa, pb = cards[a]["pages"], cards[b]["pages"]
        if pa and pb:
            pages_close = min(pa, pb) / max(pa, pb) >= PAGE_RATIO
        else:  # Word / Excel carry no page count; the amount of figures stands in for length
            na, nb = len(cards[a]["numbers"]), len(cards[b]["numbers"])
            pages_close = bool(na and nb and min(na, nb) / max(na, nb) >= PAGE_RATIO)
        if (model_j >= MODEL_SAME and pages_close and not different_products(ma, mb)
                and _overlap(cards[a]["numbers"], cards[b]["numbers"]) >= NUMBERS_LANG):
            pairs.append({"a": a, "b": b, "kind": "models", "models": round(model_j, 2)})
    return pairs


def version_groups(docs: dict[str, dict[str, Any]], blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Join pairs into groups; a group's kind is the loosest relation inside it."""
    pairs = version_pairs(docs, blocks)
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    order = ["same", "same_format", "version", "models", "contained"]
    joined = [p for p in pairs if p["kind"] != "contained"]
    for p in joined:
        parent[find(p["a"])] = find(p["b"])
    groups: dict[str, dict[str, Any]] = {}
    for p in joined:
        root = find(p["a"])
        g = groups.setdefault(root, {"docs": set(), "kind": "same", "pairs": []})
        g["docs"].update((p["a"], p["b"]))
        g["pairs"].append(p)
        if order.index(p["kind"]) > order.index(g["kind"]):
            g["kind"] = p["kind"]
    out = [{"kind": g["kind"], "docs": sorted(g["docs"]), "pairs": g["pairs"]} for g in groups.values()]
    # One line per smaller document: "this part sits inside these bigger ones".
    parts: dict[str, dict[str, Any]] = {}
    for p in pairs:
        if p["kind"] != "contained":
            continue
        part = p["small"]
        entry = parts.setdefault(part, {"kind": "contained", "part": part, "docs": [part], "pairs": []})
        entry["docs"].append(p["b"] if p["a"] == part else p["a"])
        entry["pairs"].append(p)
    out += list(parts.values())
    return sorted(out, key=lambda g: (order.index(g["kind"]), g["docs"]))


def certificate_signals(text: str) -> list[str]:
    return [name for name, pattern in CERT_SIGNALS.items() if pattern.search(text or "")]


def is_certificate(signals: list[str]) -> bool:
    """Datasheets also name standards and test bodies; a certificate also carries its own number, validity or patent no."""
    return len(signals) >= CERT_MIN_SIGNALS and bool(set(signals) & CERT_OWN)


def certificate_docs(docs: dict[str, dict[str, Any]], blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Short documents whose text reads like a certificate, report or patent but sit outside the company module."""
    texts = doc_texts(docs, blocks)
    found = []
    for doc_id, doc in sorted(docs.items()):
        if not _comparable(doc) or doc.get("module") == COMPANY_MODULE:
            continue
        pages = _int(doc.get("pages"))
        text = texts.get(doc_id, "")
        # Certificates arrive as scans, photos or PDFs; Word/Markdown/Excel files that mention certificates are
        # handbooks, FAQs or knowledge notes. Page counts are missing for some files, so length decides too.
        if pages > CERT_MAX_PAGES or len(text) > CERT_MAX_CHARS or _extension(doc) not in CERT_FORMATS:
            continue
        signals = certificate_signals(text)
        if is_certificate(signals):
            found.append({"doc_id": doc_id, "module": doc.get("module", ""), "signals": signals})
    return found


KIND_TEXT = {
    "same": "内容相同（副本）",
    "same_format": "内容相同、格式不同",
    "version": "内容和数字大部分相同（疑似新旧版，也可能是同系列不同款）",
    "models": "型号和页数几乎一致（疑似另一语言版或新旧版）",
    "contained": "一份几乎全部包含在另一份里（疑似总册与分册）",
}


def describe_groups(groups: list[dict[str, Any]], docs: dict[str, dict[str, Any]], show=lambda name: name) -> list[str]:
    lines = []
    def name(d: str) -> str:
        return show(docs[d].get("original_name") or docs[d].get("title") or d) + f"（{docs[d].get('pages') or '?'} 页）"

    for g in groups:
        if g["kind"] == "contained":
            lines.append(f"{KIND_TEXT['contained']}：{name(g['part'])} 在 " + "；".join(name(d) for d in g["docs"][1:]) + " 里")
            continue
        names = "；".join(show(docs[d].get("original_name") or docs[d].get("title") or d) + f"（{docs[d].get('pages') or '?'} 页）"
                         for d in g["docs"])
        lines.append(f"{KIND_TEXT[g['kind']]}：{names}")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only: list likely copies/editions and misplaced certificates.")
    parser.add_argument("--out", required=True, help="Run folder (holds 04_知识库构建)")
    args = parser.parse_args()
    build = Path(args.out) / "04_知识库构建"
    missing = [name for name in ("docs.jsonl", "blocks.jsonl") if not (build / name).is_file()]
    if missing:
        raise SystemExit(f"{build} 里没有 {'、'.join(missing)}：先跑完 run_pipeline.py 第 2 步再预览。")
    docs = {}
    with open(build / "docs.jsonl", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                d = json.loads(line)
                docs[d["doc_id"]] = d
    blocks = []
    with open(build / "blocks.jsonl", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                b = json.loads(line)
                blocks.append({k: b.get(k) for k in ("doc_id", "status", "text")})
    groups = version_groups(docs, blocks)
    certs = certificate_docs(docs, blocks)
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps({"documents": len(docs), "groups": len(groups),
                      "group_lines": describe_groups(groups, docs),
                      "certificates": [f"{docs[c['doc_id']].get('original_name')}｜{c['module']}｜{'、'.join(c['signals'])}"
                                       for c in certs]}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
