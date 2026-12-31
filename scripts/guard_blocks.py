#!/usr/bin/env python3
"""Keep strange content out: scan every block before anything is rendered.

A hit removes the sentence it is in, or the whole row of a table; nothing is masked
inside a sentence, because a masked sentence can still identify a customer. Words only
a person can judge are grouped by term, so one decision settles every block that uses it.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from kb_common import (
    BUILD_DIRECTORY,
    ROLE_ORDER,
    short_hash,
    load_config,
    load_json,
    load_jsonl,
    normalize_space,
    run_lock,
    write_json,
    write_jsonl,
    write_text,
)


# Prices and payment terms are never kept, whoever asks. A price word only counts with an
# amount beside it: "价格有竞争力" is marketing, "单价 6.8" is a quote. MOQ and lead time are
# what companies print on their own websites, so they stay in prose; in a quotation's rows
# they were offered to one customer, and ROW_PATTERNS removes them there.
HARD_PATTERNS = {
    "price": re.compile(
        r"(?i)(?:\b(?:usd|rmb|cny|eur|gbp)\s*[:：]?\s*\d|\bus\$\s*\d|"
        r"(?:[€£¥￥]|\$(?!\d+(?:\.\d+)?\s*(?:\\[a-z]+|\^|_|\$)))\s*\d|"
        # A currency code is a whole word: "2026 European", "Euro 6" and "8.8Gbps" are not money.
        r"\d\s*(?:(?:usd|rmb|cny|eur|gbp)(?![a-z])|元/|美元)|"
        # The amount follows the word closely; "报价单-3f2a" is a file title, not a quote.
        r"(?:单价|报价(?!单)|价格|含税|unit\s*price|(?<![a-z])price)[\s:：为是约在]{0,3}(?:usd|rmb|cny|us\$|\$|¥|￥)?\s*\d)"
    ),
    # Only terms agreed for a deal: a share, an amount, a deadline. A company saying which ways
    # it accepts payment ("We accept T/T, L/C, PayPal") states a public policy and stays (ADR-0010).
    # \b fails beside Chinese, so Latin terms are bounded by letters only.
    "payment_term": re.compile(
        r"(?i)\d+\s*%\s*(?:t/t\s*)?(?:in\s+)?(?:deposit|advance|down\s*payment|before\s+(?:shipment|delivery|loading)|balance)"
        r"|(?<![a-z])(?:deposit|advance\s+payment|down\s*payment)\s*(?:of\s*)?(?:usd|rmb|us\$|\$|¥|￥)?\s*\d"
        r"|(?<![a-z])balance\s+(?:before|against)\s+(?:the\s+)?(?:shipment|delivery|loading|b/?l\b|copy|bill\s+of\s+lading)"
        r"|\d+\s*%\s*against\s+(?:the\s+)?(?:b/?l\b|copy|invoice|shipment|bill\s+of\s+lading)"
        r"|(?:预付|定金|订金|尾款|首付)[^。；;\n]{0,12}\d|\d[^。；;\n]{0,12}(?:定金|订金|尾款|预付款)"
        r"|(?:账期|月结)\s*\d+\s*天|(?<![a-z])net\s*\d+\s*days?(?![a-z])"
    ),
    # A trade term tied to a place (FOB Ningbo, Price term: EXW SHENZHEN, FOB 宁波) belongs to one deal.
    # Listing the terms a company offers (FOB/CFR/CIF, "FOB, CIF and EXW") is public policy and stays.
    # The term is a whole word: 4CIF and DCIF are video resolutions, "16 CFR" is a US regulation.
    "trade_term": re.compile(
        # The place is set apart by a space or a colon: "CIF分辨率" is a word, "FOB 宁波" a deal.
        r"(?<![A-Za-z0-9])(?<!\d )(?i:exw|fob|cif|cfr|ddp|dap|ddu)(?![A-Za-z0-9])(?:\s*[:：|]\s*|\s+)"
        r"(?:(?i:port\s+of\s+)?"
        r"(?!(?i:prices?|terms?|incoterms?|shipping|and|or|is|means|stands|part|to|from|for|available|basis|on|at"
        r"|exw|fob|cif|cfr|ddp|dap|ddu|free|ex|cost|carriage|delivered|china)\b)[A-Z][A-Za-z]{2,}"
        r"|(?![价条术贸报方是或和与等及、的])[一-龥]{2,3}港?)"
    ),
    # An order number needs the number; "请提供订单号" or "订单号: N/A" names none.
    "order_number": re.compile(
        r"(?i)\bP\.?O\.?\s*(?:#|no\.?|number)?\s*[:：]?\s*\d{3,}|\bFPO\d{3,}|订单(?:号|编号)\s*[:：#]?\s*[A-Za-z]{0,4}-?\d[\w\-]{3,}"
    ),
}
# A $ pair holding formula marks is LaTeX ($\geq$, $240 \, m$, $100\%$), not dollars.
MATH_SPAN = re.compile(r"\$(?=[^$\n]*[\\^_{}])[^$\n]{1,200}\$")
# Salespeople write notes into product columns, so the cells of a quotation get stricter rules.
# Only a quotation: an FAQ or spec sheet says 成本、价格、数量、市场 as ordinary words (ADR-0010).
ROW_PATTERNS = {
    # A number with a money or per-unit word is a cost only inside a quotation; elsewhere
    # "2 元器件", "8块硬盘" and size runs like "8/M" are ordinary text.
    "bare_cost": re.compile(
        r"(?i)\d\s*(?:/\s*(?:m|米|kg|公斤|件|码|yd|yard|pcs?)\b|/\s*(?:米|公斤|件|码)|元|块|毛钱|毛\b|一米|每件|每米|一条|一件)"
    ),
    "quantity": re.compile(
        r"(?i)\d+\s*(?:pcs?\b|sets?\b|套|箱)|"
        r"\d+\s*(?:副|颗|个|条|粒|枚|双|根|片)\s*/\s*(?:件|条|个|双|套)|"
        r"数量|外箱|内盒|/\s*ctn|\bcarton|五层|无订"
    ),
    # In a quotation these were offered to one customer.
    "quoted_terms": re.compile(r"(?i)(?<![a-z])(?:moq|fob|cif|exw|ddp)(?![a-z])|起订量?|交期|交货期|lead\s*time|价格|报价(?!单)|单价"),
    # These words are ordinary in company prose ("控制成本"), so they only apply to cells.
    "cost_word": re.compile(r"(?i)\bcost\b|目标价|成本|加工费|制版|样品费|打样费|计费|收费|运费"),
    "material_usage": re.compile(r"门幅|单耗|用料|用量|\d\s*(?:米|码|个|条)?\s*/\s*件|净\s*\d"),
    "internal_note": re.compile(
        r"客人|客户|客供|我司|自编|样衣房|不能通过|指定|按照|同款|原样|代工|投诉|返工|大货|清单$|"
        r"师傅|报给|\bQQ\b|之前|同上|不要|小单|包装(?!盒|贺卡)|PP\s*袋|市场"
    ),
}
EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@([A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,})(?![A-Za-z0-9])")
MOBILE_CN = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
# The number must follow its label, or any spec on the same page would count as a phone.
LABELLED_PHONE = re.compile(r"(?i)(?:\b(?:tel|phone|mobile|whatsapp|fax)\b|电话|手机)[:：\s.]*\+?\d[\d\s().\-]{6,}")

FREE_MAIL = {
    "gmail.com", "qq.com", "163.com", "126.com", "hotmail.com", "outlook.com", "yahoo.com",
    "foxmail.com", "sina.com", "icloud.com", "live.com", "msn.com", "aol.com",
}
COMPANY_EN = re.compile(
    r"\b([A-Z][A-Za-z&.'\-]+(?:\s+[A-Z][A-Za-z&.'\-]+){0,4}\s+"
    r"(?:Ltd\.?|Limited|LLC|Inc\.?|GmbH|S\.?p\.?A\.?|Corp\.?|Co\.,?|S\.?r\.?l\.?|B\.?V\.?))"
)
COMPANY_CN = re.compile(r"([一-龥]{2,14}(?:有限公司|实业|贸易公司|商贸|洋行))")
SENDER = re.compile(r"(?im)^(?:from|发件人)[:：]\s*\"?([^<\n\"]{3,40})\"?\s*<")

# Ordinary trade vocabulary cannot name a customer on its own.
GENERIC_WORDS = set(
    """
    garments garment fabric fabrics polyester cotton fleece polar sherpa jacket jackets shirt shirts
    pants textile textiles apparel clothing fashion trading company group limited ltd co inc date
    quotation quote sales manager account prepared for your the and of to price address tel fax
    mobile email website china zhejiang shaoxing floor building road code size color style item
    quatation quoattion quoation list copy styles all new order orders cost costing sheet winter summer
    spring fall autumn version update updated final customer client sample samples program rfq factory
    single format foreign linking updating suppliers clients product products details design designs
    tech pack hoodie shirt fishing page xlsx xls csv pdf docx doc pptx ppt png jpg jpeg zip rar
    mail web http https www phone whatsapp wechat
    devices device stable capacity including range security terminal assembly compatible release
    status dissipation distribution environments fully latest may other packaging plate thank will
    clear maintain provided reference structure analytics button charging designed drawing
    instructions name plug signal solution tools using working active advertising cases comply
    data equipped expansion height reliable soft apps catalogue leading brilliant innovative
    provider zone zoning zoom you're
    """.split()
)
SKIP_TERM = re.compile(r"^[\d\s.,:/\-+#()%]+$")
WORD = re.compile(r"[A-Za-z][A-Za-z'&\-]{2,}")
CN_COMPANY_TAIL = re.compile(r"(?:香港|国际|集团)?(?:有限公司|贸易公司|贸易|实业|商贸|洋行|服饰|纺织)+$")
CN_REGION_HEAD = re.compile(r"^(?:中国|香港|浙江|江苏|上海|广东|绍兴|杭州|宁波|深圳|柯桥)+")
# Audit and test reports carry ratings, logos, and other companies' names.
REPORT_PAGE = re.compile(r"(?i)test report|audit report|inspection report|certificate no|检测报告|审核报告|验货报告|验厂报告|综合评级|证书编号")
REPORT_TEMPLATE = re.compile(r"(?i)模板|\btemplate\b")
QUESTION = re.compile(r"(?i)(?:[?？]\s*$|^\s*q\d*[:：.\s])")
# A label name: capitalised, no digits (style codes have them).
BRAND_LIKE = re.compile(r"[A-Z][A-Za-z&'\-]{2,}")
BRAND_ROLES = ("style", "name", "description")
SENTENCE_END = re.compile(r"[。！？；;!?]+|\.(?=\s)|\n")
# Only a real page or slide is marked whole; a Word section that mentions a report is not one.
PAGED = re.compile(r"^(?:page|slide) \d+")
VOCABULARY_DIRECTORY = Path(__file__).resolve().parents[1] / "assets"
MESSAGE_ID_DOMAIN = re.compile(r"^[0-9a-f]{8}\.[0-9a-f]{8}$")
TWO_PART_SUFFIX = {"com.cn", "com.au", "co.uk", "co.jp", "com.hk", "com.tw", "com.br", "com.mx", "co.kr"}
NAME_TOKEN = re.compile(r"[A-Za-z][A-Za-z&'\'.\-]{3,}")
SPREADSHEET_NAME = re.compile(r"(?i)\.xlsx?$")

MIN_REPEAT_PAGES = 3
REPEAT_SHARE = 0.6
GARBLED_SHARE = 0.5
SITE_MIN_PAGES = 8
SITE_COMMON_MIN = 3
SITE_COMMON_SHARE = 0.05
SITE_REPEAT_SHARE = 0.8
# A guessed customer name in this many documents is almost surely an ordinary word.
WIDESPREAD_MIN = 5
WIDESPREAD_SHARE = 0.03
# Repetition alone proves nothing: catalogs repeat real specifications on every page.
# Only a repeated line that also looks like a footer counts as page furniture.
FURNITURE = re.compile(r"(?i)https?:|www\.|@|\b(?:tel|fax|whatsapp)\b|电话|^\d{1,3}$|^page\s*\d+$")


def word_pattern(term: str) -> str:
    escaped = re.escape(term)
    return rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])" if term.isascii() else escaped


def usable_term(term: str, own: set[str]) -> bool:
    text = normalize_space(term)
    if len(text) < 3 or len(text) > 60 or SKIP_TERM.match(text):
        return False
    if text.isascii() and len(text) < 4:
        return False
    lowered = text.casefold()
    if any(mark in lowered or lowered in mark for mark in own):
        return False
    return not all(word in GENERIC_WORDS for word in re.findall(r"[a-z]+", lowered) or ["-"])


def registered_domain(domain: str) -> str:
    labels = domain.split(".")
    keep = 3 if ".".join(labels[-2:]) in TWO_PART_SUFFIX else 2
    return ".".join(labels[-keep:])


def terms_from_file_names(routes: dict[str, Any]) -> Counter:
    """Quotations are often named after the customer they went to."""
    found: Counter = Counter()
    for route in routes.values():
        name = route.get("display_name") or ""
        if SPREADSHEET_NAME.search(name):
            found.update(NAME_TOKEN.findall(Path(name).stem))
    return found


def terms_from_transactions(routes: dict[str, Any], text_dirs: list[Path], own_domains: set[str]) -> Counter:
    """Learn names from the emails that were excluded: they say who the customers are."""
    found: Counter = Counter()
    for item_id, route in routes.items():
        if route.get("resource_type") != "transaction":
            continue
        path = next((d / f"{item_id}.json" for d in text_dirs if (d / f"{item_id}.json").is_file()), None)
        if path is None:
            continue
        for unit in load_json(path).get("units", []):
            text = unit["text"]
            for address in {match.group(1).casefold() for match in EMAIL.finditer(text)}:
                domain = registered_domain(address)
                if not MESSAGE_ID_DOMAIN.match(address) and domain not in FREE_MAIL and domain not in own_domains:
                    found[domain.split(".")[0]] += 1
            for pattern in (COMPANY_EN, COMPANY_CN, SENDER):
                for term in {normalize_space(match.group(1)) for match in pattern.finditer(text)}:
                    found[term] += 1
            # Notes use the short name: 谷威, not 谷威贸易香港有限公司.
            for match in COMPANY_CN.finditer(text):
                short = CN_REGION_HEAD.sub("", CN_COMPANY_TAIL.sub("", match.group(1)))
                if len(short) >= 2:
                    found[short] += 1
    return found


def build_terms(
    build: Path, routes: dict[str, Any], text_dirs: list[Path], config: dict[str, Any], decisions: dict[str, Any],
    vocabulary: set[str], quotation_items: set[str] | None = None,
) -> dict[str, list[str]]:
    """quotation_items: files holding a price list; None when unknown (every customer column counts)."""
    own = {normalize_space(term).casefold() for term in config["own_terms"]}
    own_domains = {domain.casefold() for domain in config["own_domains"]}
    allowed = {term.casefold() for term in decisions.get("allow_terms", [])}
    hard = {term for term in config["deny_terms"]} | set(decisions.get("deny_terms", []))

    soft: Counter = Counter()
    # Guessed names: text above a table's header and words in quotation file names. A glossary's
    # title rows or a file called "Touch Display Series.xlsx" land here too, so these can be let
    # through when they turn out to be everywhere. A customer column or an email is not a guess.
    guessed: set[str] = set()
    certain: set[str] = set()
    from_quotes: set[str] = set()
    for record in load_jsonl(build / "removed-terms.jsonl"):
        raw_term = str(record.get("term") or "")
        parts = [normalize_space(part) for part in raw_term.split(" / ") if normalize_space(part)]
        # A slash-separated list of ASCII technical/product category nouns above a table
        # (e.g. "Duplexer / Diplexer / Multiplexer") is a category list, not a customer name.
        if (record.get("origin") == "above_table" and len(parts) >= 3
                and all(re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{1,24}", p) for p in parts)):
            continue
        for line in parts:
            soft[line] += 1
            (guessed if record.get("origin") == "above_table" else certain).add(line)
            # Names sure enough to remove text on sight: the customer column of a price list (ADR-0010).
            if record.get("origin") == "customer_column" and (
                    quotation_items is None or record.get("item_id") in quotation_items):
                from_quotes.add(line)
    learned = terms_from_transactions(routes, text_dirs, own_domains)
    soft.update(learned)
    certain.update(learned)
    from_names = terms_from_file_names(routes)
    soft.update(from_names)
    guessed.update(from_names)

    kept = sorted(
        term for term in soft
        if usable_term(term, own) and term.casefold() not in allowed and term not in hard
        and not (term.isascii() and all(word in vocabulary for word in term.casefold().split()))
        and term.casefold() not in vocabulary
        and (term in learned or not table_label(term))
    )
    # Only names read from the excluded deal emails or a price list's customer column remove
    # text on sight. A name from any other table (an FAQ's header, the rows above a header, a
    # file name) may be an ordinary word: its passages stay, marked, until a person confirms it (ADR-0010).
    return {"hard": sorted(hard), "soft": kept, "guessed": sorted(t for t in kept if t in guessed and t not in certain),
            "confirmed": sorted(t for t in kept if t in learned or t in from_quotes)}


def table_label(term: str) -> bool:
    """A question, a list, or one plain lower-case word: what table cells hold besides names.

    "工作原理是什么？", "尺寸、负载", "tooling" and "labels" were learned as customer names."""
    text = normalize_space(term)
    if re.search(r"[?？]|[吗呢]$|^(?:什么|如何|怎么|哪些|是否)", text) or "、" in text:
        return True
    return text.isascii() and " " not in text and text.islower()


def widespread_terms(guessed: list[str], blocks: list[dict[str, Any]]) -> dict[str, int]:
    """Guessed names found in many documents: a customer is named in a few quotes, a spec word everywhere.

    Returns term -> number of documents. These are let through and listed for a person to judge."""
    documents = {b["doc_id"] for b in blocks}
    floor = max(WIDESPREAD_MIN, int(len(documents) * WIDESPREAD_SHARE))
    found: dict[str, int] = {}
    for term in guessed:
        pattern = re.compile(word_pattern(term), re.IGNORECASE)
        seen = {b["doc_id"] for b in blocks if pattern.search(b["text"])}
        if len(seen) >= floor:
            found[term] = len(seen)
    return found


def compile_terms(terms: list[str]) -> re.Pattern[str] | None:
    if not terms:
        return None
    ordered = sorted(terms, key=len, reverse=True)
    return re.compile("|".join(word_pattern(term) for term in ordered), re.IGNORECASE)


def phone_digits(text: str) -> str:
    """The digits of a phone number, without the China country code or a trunk 0."""
    digits = re.sub(r"\D", "", text)
    if digits.startswith("0086"):
        digits = digits[4:]
    elif digits.startswith("86") and len(digits) >= 12:
        digits = digits[2:]
    return digits.lstrip("0")


def own_phone(number: str, own_phones: set[str]) -> bool:
    """Same number however it is written (+86, spaces, dashes, a trunk 0): the last 8 digits agree."""
    digits = phone_digits(number)
    if len(digits) < 7:
        return False
    # A 7-digit local number listed without its area code still matches "0374-8323888".
    return any(len(own) >= 7 and digits[-min(8, len(digits), len(own)):] == own[-min(8, len(digits), len(own)):]
               for own in own_phones)


def contact_hits(text: str, own_domains: set[str], own_contacts: list[str]) -> list[str]:
    """Contacts that are not the company's own. Its own published address, phone and email stay (ADR-0010).

    Own means a domain in own_domains, or an address or number listed in own_contacts. A free-mail
    address (dgbailin@126.com) can only be own by being listed: its domain is everyone's."""
    hits = []
    own_emails = {contact.strip().casefold() for contact in own_contacts if "@" in contact}
    own_phones = {phone_digits(contact) for contact in own_contacts if "@" not in contact}
    own_phones = {digits for digits in own_phones if len(digits) >= 7}
    for match in EMAIL.finditer(text):
        domain = match.group(1).casefold()
        if domain in own_domains or registered_domain(domain) in own_domains or match.group(0).casefold() in own_emails:
            continue
        hits.append("email")
        break
    for match in list(MOBILE_CN.finditer(text)) + list(LABELLED_PHONE.finditer(text)):
        # "Tel: +86-021-68170260/58172498" holds two numbers; each on the line must be the company's own.
        segment = match.group(0) if match.re is MOBILE_CN else text[match.start():].split("\n", 1)[0]
        numbers = re.findall(r"\+?\d[\d\s().\-]{5,}\d", segment) or [match.group(0)]
        if not all(own_phone(number, own_phones) for number in numbers):
            hits.append("phone")
            break
    return hits


PHONE_NUMBER = re.compile(r"\+?\d[\d\s().\-]{5,}\d")


SITE_CONTACT_PAGE = re.compile(r"(?i)contact|about|联系|关于")


def found_own_contacts(blocks: list[dict[str, Any]], own_domains: set[str],
                       contact_pages: set[str] | None = None) -> list[str]:
    """The company's own contacts, read from what it published (ADR-0010):

    - an email or phone on the same line as its own domain ("www.bl28.com E-mail:dgbailin@126.com");
    - on its own website: one on the contact or about page, or on two pages or more (header, footer).
      A news or case page quoting a test lab or an agent once does not make that contact the company's.
    Nobody has to list them in kb-config.json first; own_contacts there still adds more."""
    found: dict[str, None] = {}
    site: dict[str, set[str]] = {}

    def contacts(line: str) -> list[str]:
        out = [match.group(0).casefold() for match in EMAIL.finditer(line)]
        for match in list(MOBILE_CN.finditer(line)) + list(LABELLED_PHONE.finditer(line)):
            segment = match.group(0) if match.re is MOBILE_CN else line[match.start():].split("\n", 1)[0]
            out.extend(number.strip() for number in PHONE_NUMBER.findall(segment) if len(phone_digits(number)) >= 7)
        return out

    if not own_domains:
        return []
    own = re.compile("|".join(re.escape(d) for d in sorted(own_domains, key=len, reverse=True)), re.IGNORECASE)
    for block in blocks:
        text = block.get("text") or ""
        for line in text.splitlines():
            if own.search(line):
                for contact in contacts(line):
                    found.setdefault(contact, None)
        if block["doc_id"].startswith("WEB-"):
            for contact in contacts(text):
                site.setdefault(contact, set()).add(block["doc_id"])
    for contact, pages in site.items():
        if len(pages) >= 2 or pages & (contact_pages or set()):
            found.setdefault(contact, None)
    return list(found)


def site_contact_pages(docs: list[dict[str, Any]]) -> set[str]:
    """Website pages whose address or title says contact or about."""
    return {d["doc_id"] for d in docs if d["doc_id"].startswith("WEB-")
            and SITE_CONTACT_PAGE.search(f"{d.get('package_path', '')} {d.get('title', '')}")}


def own_contact_line(line: str, own_domains: set[str], own_contacts: list[str]) -> bool:
    """A line that gives a contact, all of it the company's own (a footer with its own email)."""
    has_contact = EMAIL.search(line) or MOBILE_CN.search(line) or LABELLED_PHONE.search(line)
    return bool(has_contact) and not contact_hits(line, own_domains, own_contacts)


def load_vocabulary(config: dict[str, Any], decisions: dict[str, Any]) -> set[str]:
    words = set(GENERIC_WORDS)
    active_vocabs = set(config.get("vocabularies", []))
    for name in active_vocabs:
        path = VOCABULARY_DIRECTORY / f"vocabulary-{name}.txt"
        words.update(line.strip().casefold() for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    # The company's own style prefixes (ANST in ANST-001) are its words, not unknown names.
    extra_terms = list(decisions.get("allow_terms", [])) + list(config["own_terms"]) + list(config.get("style_prefixes", []))
    for rule in decisions.get("scoped_allow_terms", []):
        if not isinstance(rule, dict):
            continue
        scope = rule.get("scope", "")
        term = rule.get("term", "")
        if term and (scope == "project" or (scope.startswith("industry:") and scope.split(":", 1)[1] in active_vocabs)):
            extra_terms.append(term)
    for term in extra_terms:
        words.add(term.casefold())
        words.update(word.casefold() for word in WORD.findall(term))
    return words


def load_doc_scoped_vocabulary(decisions: dict[str, Any]) -> dict[str, set[str]]:
    """Per-document allow rules (scope == 'doc:<doc_id>') apply only inside that document."""
    by_doc: dict[str, set[str]] = {}
    for rule in decisions.get("scoped_allow_terms", []):
        if not isinstance(rule, dict):
            continue
        scope = rule.get("scope", "")
        term = rule.get("term", "")
        if term and scope.startswith("doc:"):
            doc_id = scope.split(":", 1)[1]
            bucket = by_doc.setdefault(doc_id, set())
            bucket.add(term.casefold())
            bucket.update(word.casefold() for word in WORD.findall(term))
    return by_doc


def unknown_words(text: str, vocabulary: set[str]) -> set[str]:
    """Return words nobody vetted. Compounds pass only when every part is known."""
    found = set()
    for raw in WORD.findall(text):
        word = raw.strip("-&'")
        normalized = word.casefold()
        if normalized in vocabulary:
            continue
        parts = [part for part in normalized.split("-") if part]
        if len(word) >= 2 and not all(part in vocabulary or len(part) == 1 for part in parts):
            found.add(word)
    return found


def apply_cell_decisions(block: dict[str, Any], decisions: dict[str, dict[str, Any]]) -> None:
    """Rewrite a row from its judged cells. Only deletions happen: keep, drop, or a verbatim part."""
    cells: dict[str, str] = {}
    kept_items: list[dict[str, str]] = []
    unjudged: list[str] = []
    raw_items = block.get("cell_items")
    if isinstance(raw_items, list) and raw_items:
        grouped: dict[str, list[str]] = {}
        for item in raw_items:
            role = str(item.get("role") or "")
            piece = normalize_space(str(item.get("text") or ""))
            if not piece:
                continue
            decision = (decisions.get(short_hash(f"{role}|{piece}", 16))
                        or decisions.get(short_hash(piece, 16)))
            if decision is None:
                grouped.setdefault(role, []).append(piece)
                kept_items.append({**item, "text": piece})
                unjudged.append(piece)
            elif decision["decision"] == "keep":
                grouped.setdefault(role, []).append(piece)
                kept_items.append({**item, "text": piece})
            elif decision["decision"] == "part":
                grouped.setdefault(role, []).append(decision["keep_text"])
                kept_items.append({**item, "text": decision["keep_text"]})
        cells = {role: " / ".join(vals) for role, vals in grouped.items() if vals}
        block["cell_items"] = kept_items
    else:
        for role, value in block["cells"].items():
            kept = []
            for piece in value.split(" / "):
                clean = normalize_space(piece)
                decision = (decisions.get(short_hash(f"{role}|{clean}", 16))
                            or decisions.get(short_hash(clean, 16)))
                if decision is None:
                    kept.append(piece)
                    unjudged.append(piece)
                elif decision["decision"] == "keep":
                    kept.append(piece)
                elif decision["decision"] == "part":
                    kept.append(decision["keep_text"])
            if kept:
                cells[role] = " / ".join(kept)
    block["cells"] = cells
    block["text"] = " | ".join(cells[role] for role in ROLE_ORDER if role in cells)
    block["unjudged_text"] = " ".join(unjudged)
    block["judged"] = not unjudged


def hide_brand_cells(block: dict[str, Any], unvetted: list[str]) -> bool:
    """In a product table a capitalised word nobody knows is usually the customer's label
    (a retailer's own label). The cell holding it is taken out; the rest of the row stays.

    Returns False when nothing worth keeping is left."""
    brands = [word for word in unvetted if BRAND_LIKE.fullmatch(word)]
    if not brands:
        return True
    pattern = re.compile("|".join(word_pattern(word) for word in brands))
    hidden = [role for role in BRAND_ROLES if role in block["cells"] and pattern.search(block["cells"][role])]
    if not hidden:
        return True
    for role in hidden:
        block["cells"].pop(role)
    block["text"] = " | ".join(block["cells"][role] for role in ROLE_ORDER if role in block["cells"])
    block["hidden_cells"] = {"roles": hidden, "terms": brands}
    return bool({"description", "fabric", "style"} & set(block["cells"]))


def hard_hits(text: str, hard_terms: re.Pattern[str] | None, own_domains: set[str], own_contacts: list[str]) -> list[str]:
    scan = MATH_SPAN.sub(" ", text)
    hits = [name for name, pattern in HARD_PATTERNS.items() if pattern.search(scan)]
    hits.extend(contact_hits(text, own_domains, own_contacts))
    if hard_terms and hard_terms.search(text):
        hits.append("denied_term")
    return hits


def sentences(text: str) -> list[str]:
    """Pieces that join back into the text; decimals like 9.20 are not sentence ends."""
    pieces, start = [], 0
    for match in SENTENCE_END.finditer(text):
        pieces.append(text[start:match.end()])
        start = match.end()
    if start < len(text):
        pieces.append(text[start:])
    # A line break right after "。" comes out as a piece of its own; it belongs to the sentence
    # before it, or two lines would be glued together when the pieces are joined again.
    joined: list[str] = []
    for piece in pieces:
        if joined and not piece.strip():
            joined[-1] += piece
        else:
            joined.append(piece)
    return [piece for piece in joined if piece.strip()]


def split_on_hits(blocks: list[dict[str, Any]], hard_terms: re.Pattern[str] | None, own_domains: set[str],
                  own_contacts: list[str]) -> list[dict[str, Any]]:
    """Remove the sentence that quotes a price, not the whole paragraph around it.

    The pieces stay in order, so together they are still the source line word for word."""
    result = []
    for block in blocks:
        if block.get("reviewed_removal") or block["kind"] != "text" or not hard_hits(block["text"], hard_terms, own_domains, own_contacts) \
                or hard_hits(block["group"], hard_terms, own_domains, own_contacts):
            result.append(block)
            continue
        runs: list[list[Any]] = []
        for piece in sentences(block["text"]):
            dirty = bool(hard_hits(piece, hard_terms, own_domains, own_contacts))
            if runs and runs[-1][1] == dirty:
                # The pieces carry their own line breaks (see sentences), so joining them
                # gives back the source exactly, one line or several.
                runs[-1][0] += piece
            else:
                runs.append([piece, dirty])
        if len(runs) < 2 or not any(dirty for _, dirty in runs) or all(dirty for _, dirty in runs):
            result.append(block)  # No clean sentence to keep, or the hit spans sentences.
            continue
        for index, (text, _) in enumerate(runs):
            result.append({**block, "block_id": short_hash(f"{block['block_id']}:{index}", 12), "text": text.strip(),
                           "part_of": block["block_id"]})
    return result


def flag_report_pages(blocks: list[dict[str, Any]], docs: dict[str, dict[str, Any]] | None = None) -> int:
    """Audit and test reports name other companies and ratings: kept, but marked for review.

    A PDF page or a slide is marked as a whole; in Word and other unpaged files only the
    passage itself, or one mention of a report would mark a whole chapter."""
    hits = {(b["doc_id"], b["group"]) if PAGED.match(b["locator"]) else b["block_id"]
            for b in blocks if b["kind"] == "text" and not b.get("figure_description") and REPORT_PAGE.search(b["text"])}
    flagged = 0
    for block in blocks:
        if ((block["doc_id"], block["group"]) in hits or block["block_id"] in hits) and block["status"] in {"kept", "flagged"}:
            block["status"] = "flagged"
            doc = (docs or {}).get(block["doc_id"], {})
            template = bool(REPORT_TEMPLATE.search(" ".join(str(doc.get(k, "")) for k in ("title", "original_name")))
                            or REPORT_TEMPLATE.search(block["text"]))
            block["flags"].append({"type": "report_page", "terms": [], "template": template})
            flagged += 1
    return flagged


def strip_repeated_lines(blocks: list[dict[str, Any]], own_domains: set[str] | None = None,
                         own_contacts: list[str] | None = None) -> int:
    """Drop page furniture: a line on most pages of a document is not knowledge.

    A footer giving the company's own contact keeps its first copy in each document, so the
    contact stays findable without repeating on every page (ADR-0010)."""
    own_domains, own_contacts = own_domains or set(), list(own_contacts or [])
    pages: dict[str, list[dict[str, Any]]] = {}
    platform: set[str] = set()
    for block in blocks:
        if block["kind"] == "text" and not block.get("figure_description") and not block.get("dimension_drawing") \
                and block["locator"].startswith("page "):
            pages.setdefault(block["doc_id"], []).append(block)
            # Platform full-page readings retain headers and footers as returned; only an own
            # contact footer is folded there. Sensitive content is still handled by the guard below.
            if block.get("ocr") and block.get("reader") in {None, "", "mineru", "reducto"}:
                platform.add(block["block_id"])
    removed = 0
    for members in pages.values():
        # A page read in columns has several blocks; the share is of pages, not of blocks.
        lines_by_page: dict[str, set[str]] = {}
        for member in members:
            page = re.split(r" (?:col|table) ", member["locator"])[0]
            lines_by_page.setdefault(page, set()).update(normalize_space(raw) for raw in member["text"].splitlines())
        if len(lines_by_page) < MIN_REPEAT_PAGES:
            continue
        counts = Counter(line for lines in lines_by_page.values() for line in lines if line)
        repeated = {
            line for line, count in counts.items()
            if count / len(lines_by_page) >= REPEAT_SHARE and FURNITURE.search(line)
        }
        if not repeated:
            continue
        own = {line for line in repeated if own_contact_line(line, own_domains, own_contacts)}
        retained: set[str] = set()
        for member in members:
            lines = member["text"].splitlines()
            kept = []
            for line in lines:
                normalized = normalize_space(line)
                if normalized not in repeated or (member["block_id"] in platform and normalized not in own):
                    kept.append(line)
                elif normalized in own and normalized not in retained:
                    retained.add(normalized)
                    kept.append(line)
            removed += len(lines) - len(kept)
            member["text"] = "\n".join(kept).strip()
    return removed


def strip_site_furniture(blocks: list[dict[str, Any]]) -> int:
    """Deduplicate exact site-wide lines while retaining one source copy of each line."""
    pages: dict[str, list[dict[str, Any]]] = {}
    for block in blocks:
        if block["doc_id"].startswith("WEB-"):
            pages.setdefault(block["doc_id"], []).append(block)
    if len(pages) < SITE_MIN_PAGES:
        return 0
    counts = Counter(
        line for members in pages.values()
        for line in {normalize_space(raw) for b in members for raw in b["text"].splitlines()} if line
    )
    repeated = {line for line, count in counts.items() if count / len(pages) >= SITE_REPEAT_SHARE}
    removed = 0
    retained: set[str] = set()
    for members in pages.values():
        for block in members:
            lines = block["text"].splitlines()
            kept = []
            for line in lines:
                normalized = normalize_space(line)
                if normalized not in repeated:
                    kept.append(line)
                elif normalized not in retained:
                    retained.add(normalized)
                    kept.append(line)
                else:
                    removed += 1
            block["text"] = "\n".join(kept).strip()
    return removed


def garbled(text: str) -> bool:
    # Generated Markdown is presentation, not evidence that short source labels
    # ("TIP:" or "（图一）（图二）") contain unreadable characters.
    text = re.sub(r"(?m)^\s*(?:#{1,6}\s+|[-*+]\s+)", "", text)
    # A Markdown table's bars and rules are layout, not unreadable characters.
    text = "\n".join(re.sub(r"[|:\-]", "", line) if line.lstrip().startswith("|") else line for line in text.splitlines())
    compact = re.sub(r"\s", "", text)
    if len(compact) < 2:
        return True
    readable = len(re.findall(r"[0-9A-Za-z一-鿿]", compact))
    return readable / len(compact) < GARBLED_SHARE


def scan_block(
    block: dict[str, Any],
    hard_terms: re.Pattern[str] | None,
    soft_terms: re.Pattern[str] | None,
    own_domains: set[str],
    own_contacts: list[str],
    vocabulary: set[str],
    doc_vocabulary: set[str] | None = None,
    quotation: bool = True,
) -> tuple[list[str], list[str], list[str]]:
    """Return (removal reasons, likely customer names, unvetted words).

    quotation: the row comes from a price list; only then do the stricter cell rules apply."""
    # Section titles are published too, so they are scanned with the text.
    text = f"{block['group']}\n{block['text']}"
    # Cells a reviewer already judged are trusted for notes and words, never for prices.
    unjudged = block.get("unjudged_text", block["text"])
    hard = hard_hits(text, hard_terms, own_domains, own_contacts)
    if block["kind"] == "row":
        style = normalize_space(block.get("cells", {}).get("style", ""))
        if style.casefold() in {"尺寸表如下", "尺码表如下", "size chart as below", "size chart as follows"}:
            hard.append("invalid_style_label")
        if quotation:
            hard.extend(name for name, pattern in ROW_PATTERNS.items() if pattern.search(unjudged))
    customers = sorted({normalize_space(m.group(0)) for m in soft_terms.finditer(text)}) if soft_terms else []
    effective_vocab = vocabulary | doc_vocabulary if doc_vocabulary else vocabulary
    unvetted: list[str] = []
    if block["kind"] == "row" or block.get("ocr") or block.get("figure_description"):
        # Brands, celebrities, and IP turn up as words nobody has vetted yet.
        unvetted = sorted(unknown_words(unjudged, effective_vocab))
    elif block["doc_id"].startswith("WEB-"):
        # Shop copy is ordinary English; a name is capitalised or has digits (2Pac).
        unvetted = sorted(w for w in unknown_words(unjudged, effective_vocab) if w[:1].isupper() or any(c.isdigit() for c in w))
    return hard, customers, unvetted


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Scan blocks and hold back anything suspicious.")
    parser.add_argument("--out", required=True, help="Run directory")
    parser.add_argument("--text-dir", action="append", required=True, help="Extracted text units; repeat")
    parser.add_argument("--config", help="kb-config.json")
    return parser.parse_args()


def deduplicate_blocks(blocks: list[dict[str, Any]], keep: set[str], drop: set[str]) -> list[dict[str, Any]]:
    """Identical package copies share a doc_id; keep their first block identity.

    Location, text, provenance and review decisions must all agree. Repeated text
    at different locations, or copies with different approvals, is left alone.
    """
    seen = set()
    result = []
    for block in blocks:
        content = {key: value for key, value in block.items() if key != "block_id"}
        reviewed = (block["block_id"] in keep or block.get("part_of") in keep,
                    block["block_id"] in drop or block.get("part_of") in drop)
        key = (json.dumps(content, sort_keys=True, ensure_ascii=False), reviewed)
        if key not in seen:
            seen.add(key)
            result.append(block)
    return result


def apply_reviewed_removals(blocks: list[dict[str, Any]], removals: list[dict[str, Any]],
                           source_hashes: dict[str, str], skipped: list[str] | None = None) -> list[dict[str, Any]]:
    """Split exact, hash-bound review spans without losing any source characters.

    A rule that no longer fits (file changed, text not found once, spans overlap) is left out and
    reported in skipped: the block stays whole and the rest of the run goes on."""
    skipped = skipped if skipped is not None else []
    by_id: dict[str, list[dict[str, Any]]] = {}
    for removal in removals:
        by_id.setdefault(removal.get("block_id", ""), []).append(removal)
    for block_id in list(by_id):
        if sum(b["block_id"] == block_id for b in blocks) != 1:
            skipped.append(f"{block_id}：找不到唯一的原文块，这条删除没执行")
            del by_id[block_id]
    result = []
    for block in blocks:
        decisions = by_id.get(block["block_id"], [])
        spans = []
        for decision in decisions:
            text = decision.get("text", "")
            if not decision.get("source_sha256") or decision["source_sha256"] != source_hashes.get(block["doc_id"]):
                skipped.append(f"{block['block_id']}：原件已变，这条删除没执行，请重新核对")
            elif block["kind"] != "text" or not text or block["text"].count(text) != 1:
                skipped.append(f"{block['block_id']}：要删的文字在块里不是正好出现一次，这条删除没执行")
            else:
                start = block["text"].index(text)
                if any(start < e and start + len(text) > s for s, e, _ in spans):
                    skipped.append(f"{block['block_id']}：和另一条删除范围重叠，这条没执行")
                else:
                    spans.append((start, start + len(text), decision))
        if not spans:
            result.append(block)
            continue
        spans.sort(key=lambda span: span[0])
        pieces, cursor = [], 0
        for start, end, decision in spans:
            if start > cursor:
                pieces.append((block["text"][cursor:start], None))
            pieces.append((block["text"][start:end], decision))
            cursor = end
        if cursor < len(block["text"]):
            pieces.append((block["text"][cursor:], None))
        anchor = next((i for i, (text, decision) in enumerate(pieces) if decision is None and text.strip()), 0)
        for index, (text, decision) in enumerate(pieces):
            piece = {**block, "text": text}
            if index != anchor:
                piece.update(block_id=short_hash(f"{block['block_id']}|reviewed-removal|{index}", 12),
                             part_of=block["block_id"])
            if decision is not None:
                piece["reviewed_removal"] = dict(decision)
            result.append(piece)
    return result


def apply_source_review(blocks: list[dict], reviews: dict) -> None:
    """Apply reviewed restrictions to exact source blocks before the normal guard."""
    for block in blocks:
        review = reviews.get(block["block_id"])
        if not review:
            continue
        if review["doc_id"] != block["doc_id"]:
            raise ValueError(f"Source review document mismatch: {block['block_id']}")
        if "transcript" in review:
            if block["text"] != review["original"]:
                raise ValueError(f"Source review transcript changed: {block['block_id']}")
            block["text"] = review["transcript"]
            block["source_review_note"] = review["note"]
        if review.get("answer_ids"):
            block["client_hold_ids"] = review["answer_ids"]
            block["client_hold"] = review["note"]
        else:
            block.pop("client_hold", None)
            if review.get("internal_only"):
                block["internal_only"] = review["internal_only"]


def quotation_lookup(build: Path) -> dict[str, Any] | None:
    """Which sheets are price lists, from extract_blocks' sheet report (header with price, qty, MOQ...)."""
    report = build / "sheet-report.json"
    if not report.is_file():
        return None
    sheets = load_json(report).get("sheets", {})
    return {
        "by_item": {item: set(stats.get("quotation_sheets", [])) for item, stats in sheets.items()},
        "item_of": {d["doc_id"]: d.get("item_id", "") for d in load_jsonl(build / "docs.jsonl")},
    }


def is_quotation_row(block: dict[str, Any], lookup: dict[str, Any] | None) -> bool:
    """A row of a price list. Decided by the sheet's columns, never by its file name (ADR-0010).

    A run that cannot tell (no sheet report, or the file is not in it) keeps the strict rules."""
    if block["kind"] != "row":
        return False
    # A product list with style codes or fabrics is where salespeople write their notes
    # (绣花 5 元每件, 王师傅报给), price column or not. A question-and-answer sheet has neither.
    if {"style", "fabric"} & set(block.get("cells", {})):
        return True
    if "quote_table" in block:
        return bool(block["quote_table"])
    if lookup is None:
        return True
    item = lookup["item_of"].get(block["doc_id"])
    if item not in lookup["by_item"]:
        return True
    return block.get("sheet_name") in lookup["by_item"][item]


def main() -> int:
    args = parse_args()
    if not run_lock(Path(args.out).resolve(), "guard_blocks.py"):
        return 3
    build = Path(args.out).resolve() / BUILD_DIRECTORY
    config = load_config(Path(args.config) if args.config else None)
    routes = load_json(build / "routes.json")
    decisions_path = build / "review-decisions.json"
    decisions = load_json(decisions_path) if decisions_path.is_file() else {}
    keep_blocks = set(decisions.get("keep_blocks", []))
    drop_blocks = set(decisions.get("drop_blocks", []))
    # Why a person or the model dropped a block; drop_blocks itself stays a plain id list.
    drop_reasons = {str(k): str(v) for k, v in (decisions.get("drop_reasons") or {}).items() if str(v).strip()}
    quotation_rows = quotation_lookup(build)

    blocks = load_jsonl(build / "blocks-raw.jsonl")
    apply_source_review(blocks, (config.get("client_confirmation") or {}).get("source_review", {}))
    before = len(blocks)
    blocks = deduplicate_blocks(blocks, keep_blocks, drop_blocks)
    duplicates = before - len(blocks)
    removal_skipped: list[str] = []
    blocks = apply_reviewed_removals(blocks, decisions.get("remove_text", []),
                                    {d["doc_id"]: d.get("source_sha256", "")
                                     for d in load_jsonl(build / "docs.jsonl")}, removal_skipped)
    cell_decisions = {r["cell_key"]: r for r in load_jsonl(build / "cell-review" / "decisions.jsonl")}
    for block in blocks:
        if block["kind"] == "row" and cell_decisions:
            apply_cell_decisions(block, cell_decisions)
    own_domains = {domain.casefold() for domain in config["own_domains"]}
    # Own contacts it published (own website, a line with its own domain) stay, like those listed by hand.
    found_contacts = found_own_contacts(blocks, own_domains, site_contact_pages(load_jsonl(build / "docs.jsonl")))
    config["own_contacts"] = list(dict.fromkeys(list(config["own_contacts"]) + found_contacts))
    repeated = strip_repeated_lines(blocks, own_domains, config["own_contacts"]) + strip_site_furniture(blocks)
    vocabulary = load_vocabulary(config, decisions)
    doc_vocabularies = load_doc_scoped_vocabulary(decisions)
    quotation_items = None if quotation_rows is None else {
        item for item, sheets in quotation_rows["by_item"].items() if sheets}
    terms = build_terms(build, routes, [Path(raw).resolve() for raw in args.text_dir], config, decisions, vocabulary,
                        quotation_items)
    widespread = widespread_terms(terms.pop("guessed"), blocks)
    terms["soft"] = [t for t in terms["soft"] if t not in widespread]
    terms["widespread"] = sorted(widespread)
    write_json(build / "guard-terms.json", {**{k: v for k, v in terms.items() if k != "widespread"},
                                            "own_contacts": config["own_contacts"]})
    hard_terms = compile_terms(terms["hard"])
    soft_terms = compile_terms(terms["soft"])
    confirmed = {term.casefold() for term in terms.get("confirmed", [])}

    # Words in the company's own printed material count as known; website text does not,
    # because shop pages are where licensed and celebrity names appear.
    vocabulary.update(
        word.casefold() for block in blocks
        if block["kind"] == "text" and block.get("tier") == "T1" and not block.get("ocr")
        and not block.get("figure_description") and not block.get("dimension_drawing")
        and not block["doc_id"].startswith("WEB-")
        for word in WORD.findall(block["text"])
    )
    # A word on many pages of the site is the site's own vocabulary; names sit on one or two.
    site_pages: dict[str, set[str]] = {}
    for block in blocks:
        if block["doc_id"].startswith("WEB-"):
            for word in WORD.findall(block["text"]):
                site_pages.setdefault(word.casefold(), set()).add(block["doc_id"])
    site_count = len({b["doc_id"] for b in blocks if b["doc_id"].startswith("WEB-")})
    vocabulary.update(word for word, pages in site_pages.items() if len(pages) >= max(SITE_COMMON_MIN, site_count * SITE_COMMON_SHARE))
    for block in blocks:
        # A sheet name is a heading; one naming a customer (a quote tab called after the buyer) goes neutral.
        name = block.get("sheet_name") or ""
        if name and any(pattern and pattern.search(name) for pattern in (hard_terms, soft_terms)):
            block["group"] = block.get("sheet_neutral") or block["group"]
    blocks = split_on_hits(blocks, hard_terms, own_domains, config["own_contacts"])
    # A review decision bound to a block id this run no longer makes would be lost without a word.
    present = {b["block_id"] for b in blocks} | {b["part_of"] for b in blocks if b.get("part_of")}
    stale_reviews = {"keep_blocks": sorted(keep_blocks - present), "drop_blocks": sorted(drop_blocks - present)}
    results, queue = [], {}
    counts: Counter = Counter()

    def enqueue(term: str, kind: str, block: dict[str, Any]) -> None:
        entry = queue.setdefault((kind, term.casefold()), {"term": term, "kind": kind, "blocks": 0, "documents": 0,
                                                           "examples": [], "_docs": set()})
        entry["blocks"] += 1
        entry["_docs"].add(block["doc_id"])
        entry["documents"] = len(entry["_docs"])
        if len(entry["examples"]) < 2:
            entry["examples"].append(block["text"][:120])

    for block in blocks:
        hard, customers, unvetted = scan_block(
            block, hard_terms, soft_terms, own_domains, config["own_contacts"], vocabulary,
            doc_vocabularies.get(block["doc_id"]), is_quotation_row(block, quotation_rows),
        )
        sure_customers = [term for term in customers if term.casefold() in confirmed]
        block["hold_reasons"], block["flags"] = [], []
        trusted = block["block_id"] in keep_blocks or block.get("part_of") in keep_blocks
        if block["kind"] == "row" and not ({"description", "fabric", "style"} & set(block["cells"])):
            block["status"], block["hold_reasons"] = "dropped", ["reviewer_dropped_cells"]
        elif (not block["text"] or (block["kind"] == "text" and garbled(block["text"]))) and not block.get("images"):
            block["status"], block["hold_reasons"] = "dropped", ["empty_or_garbled"]
        elif block.get("reviewed_removal"):
            block["status"], block["hold_reasons"] = "removed", ["reviewer_dropped", block["reviewed_removal"]["reason"]]
        elif block["block_id"] in drop_blocks or block.get("part_of") in drop_blocks:
            block["status"], block["hold_reasons"] = "removed", ["reviewer_dropped"]
            reason = drop_reasons.get(block["block_id"]) or drop_reasons.get(block.get("part_of") or "")
            if reason:
                block["review_reason"] = reason
        elif hard:
            # Prices, contacts, orders, and competitors are cleaned out, as screening decided.
            block["status"], block["hold_reasons"] = "removed", hard
        elif sure_customers and not trusted:
            block["status"], block["hold_reasons"] = "removed", [f"customer_name:{term}" for term in sure_customers]
            for term in sure_customers:
                enqueue(term, "customer_name", block)
        elif block["kind"] == "row" and block.get("tier") == "T3" and not trusted and not hide_brand_cells(block, unvetted):
            # Only the brand was left: the row named a customer's label and nothing else.
            block["status"], block["hold_reasons"] = "removed", ["customer_brand"]
        else:
            if block.get("hidden_cells"):
                hidden = block["hidden_cells"]["terms"]
                block["flags"].append({"type": "brand_hidden", "terms": hidden})
                for term in hidden:
                    enqueue(term, "unverified_name", block)
                unvetted = [word for word in unvetted if word not in hidden]
            maybe_customers = [] if trusted else [term for term in customers if term.casefold() not in confirmed]
            if maybe_customers:
                # A name learned from a table, not from a deal email: kept, marked, and listed for a person.
                block["flags"].append({"type": "unverified_name", "terms": maybe_customers, "why": "possible_customer"})
                for term in maybe_customers:
                    enqueue(term, "customer_name", block)
                unvetted = [word for word in unvetted if word not in maybe_customers]
            if unvetted and not trusted:
                # Risky but not secret: published with a mark and listed for review.
                block["flags"].append({"type": "unverified_name", "terms": unvetted})
                for term in unvetted:
                    enqueue(term, "unverified_name", block)
            if block.get("screening_hint"):
                # Screening wanted this gone; the rules found nothing to remove, so it stays, marked.
                block["flags"].append({"type": "screening_hint", "terms": block["screening_hint"]})
            if block.get("reference"):
                # A compilation from other suppliers' listings: it can guide, not state the company's facts.
                block["flags"].append({"type": "reference_draft", "terms": []})
            if block.get("ai_read") and (not trusted or block.get("figure_description")):
                # The model (or Reducto) read it from a picture; nobody has compared it with the page yet.
                flag = {"type": "ai_added" if block.get("ai_checked") else "ai_read", "terms": []}
                if block.get("reader") == "reducto":
                    flag["reader"] = "reducto"
                block["flags"].append(flag)
            if block.get("client_hold"):
                block["status"] = "pending_client"
            else:
                block["status"] = "flagged" if block["flags"] else "kept"
        counts[block["status"]] += 1
        for reason in block["hold_reasons"]:
            counts[reason.split(":")[0]] += 1
        results.append(block)

    counts["report_page"] += flag_report_pages(results, {d["doc_id"]: d for d in load_jsonl(build / "docs.jsonl")})

    # An answer is only safe if its question was: remove them together.
    for question, answer in zip(results, results[1:]):
        removed = question["status"] == "removed" and question["kind"] == "text"
        if removed and question["doc_id"] == answer["doc_id"] and QUESTION.search(question["text"]):
            if answer["status"] in {"kept", "flagged"}:
                answer["status"] = "removed"
                answer["hold_reasons"].append("paired_answer")
                counts["paired_answer"] += 1

    write_jsonl(build / "blocks.jsonl", results)
    for term, documents in widespread.items():
        queue[("widespread", term.casefold())] = {"term": term, "kind": "widespread", "blocks": 0, "documents": documents,
                                                  "examples": [], "_docs": set()}
    for entry in queue.values():
        entry.pop("_docs", None)
    # Most removed first: one word judged here can bring back hundreds of passages.
    ordered = sorted(queue.values(), key=lambda entry: (entry["blocks"], entry["documents"]), reverse=True)
    write_jsonl(build / "review-queue.jsonl", ordered)
    lines = ["# 待判断的词", "",
             "判断一次即可处理所有相关内容。普通词放行写进词表或 allow_terms；确认是客户或竞品的写进 deny_terms。",
             "按删掉或标记的段数从多到少排，先看最上面的。", ""]
    sections = (
        ("customer_name", "## 可能是客户名（从往来邮件认出的已删除；从表格、文件名认出的已入库并标 ⚠，确认是客户的写进 deny_terms，普通词请放行）"),
        ("widespread", "## 像客户名、但出现在很多份资料里的词（多半是普通词，已放行；确认是客户的写进 deny_terms）"),
        ("unverified_name", "## 没核实过的词（相关内容已入库并标 ⚠，确认是品牌、明星、IP 时登记处理）"),
    )
    for kind, title in sections:
        members = [entry for entry in ordered if entry["kind"] == kind]
        lines.extend(["", title, ""])
        for entry in members:
            where = f"{entry['blocks']} 处，{entry['documents']} 份资料" if entry["blocks"] else f"出现在 {entry['documents']} 份资料里"
            example = f"：{entry['examples'][0]}" if entry["examples"] else ""
            lines.append(f"- {entry['term']}（{where}）{example}")
    write_text(build / "review-queue.md", "\n".join(lines) + "\n")
    print(
        json.dumps(
            {"counts": dict(counts), "duplicate_blocks_removed": duplicates,
             "reviewed_removals_skipped": removal_skipped,
             "stale_review_ids": {key: {"count": len(ids), "examples": ids[:5]}
                                  for key, ids in stale_reviews.items() if ids},
             "repeated_lines_removed": repeated, "terms_to_review": len(ordered),
             "term_dictionary": {key: len(value) for key, value in terms.items()}},
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
