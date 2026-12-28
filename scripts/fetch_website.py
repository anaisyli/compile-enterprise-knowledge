#!/usr/bin/env python3
"""Read the client's own website into page-level units, as an official (T1) source.

Only hosts listed in kb-config.json are visited, robots.txt is respected, links to other
sites are never followed, and the crawl stops at a page limit. When the registered home page
itself redirects (brand-usa.example -> brand.example/us/en), the redirect target joins the scope,
limited to that path. Pages built by JavaScript come back nearly empty or full of block
settings ("false", "style dark"); those settings are dropped, and such pages are read again
with the machine's own browser (Playwright, optional) or, failing that, the public Jina
Reader. Without either, the pages are listed for the knowledge-base specialist to re-run.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import ipaddress
import json
import os
import re
import sys
import time
import zipfile
import zlib
from datetime import datetime
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urldefrag, urljoin, urlparse, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from urllib.robotparser import RobotFileParser
from xml.etree import ElementTree as ET

from kb_common import BUILD_DIRECTORY, MODULES, SKILL_VERSION, load_config, load_json, normalize_space, run_lock, short_hash, write_json, write_text
from kb_state import restore


USER_AGENT = f"compile-enterprise-knowledge/{SKILL_VERSION} (+client website reader)"
SKIP_EXTENSIONS = re.compile(r"(?i)\.(?:jpe?g|png|gif|webp|svg|ico|pdf|zip|rar|mp4|mov|mp3|css|js|xml|json|docx?|xlsx?|pptx?)$")
SKIP_TAGS = {"script", "style", "noscript", "nav", "footer", "header", "form", "svg", "iframe", "select", "button"}
BLOCK_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "td", "th", "figcaption", "dt", "dd", "blockquote", "summary", "pre"}
TABLE_TAGS = {"table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption"}
# Standalone <strong>/<b> outside a paragraph or heading (common for FAQ questions in accordion divs).
INLINE_BLOCK_TAGS = {"strong", "b"}
VALUE_DIV_CLASS = re.compile(r"(?i)(?:^|[\s_-])(?:counter|count|number|stat|metric|tit|title)(?:$|[\s_-])|(?:^|\s)p(?:$|\s)")
COUNTER_ATTRS = ("data-count", "data-to-value", "data-purecounter-end", "data-target", "data-stop", "data-number", "data-end")
COUNTER_VALUE = re.compile(r"\d+(?:[.,]\d+)*")
COUNTER_PLACEHOLDER = re.compile(r"0+(?:[.,]0+)?")
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
HEADINGS = {"h1", "h2", "h3", "h4"}
# Customer stories need the client's consent, like cases in documents.
# Whole words only: "pillowcase" is a product, not a case study.
CASE_PATH = re.compile(r"(?i)(?:^|[/_\-])(?:cases?|case-stud(?:y|ies)|clients?|customers?|partners?|testimonials?|reviews?|案例|客户)(?:$|[/_\-])")
MODULE_PATHS = [
    ("company", re.compile(r"(?i)about|company|profile|factory|history|team|certif|关于|公司|工厂")),
    ("product", re.compile(r"(?i)product|collection|catalog|shop|item|category|产品")),
    ("solution", re.compile(r"(?i)service|solution|oem|odm|custom|process|服务|定制")),
    ("faq", re.compile(r"(?i)faq|question|问答")),
    ("industry", re.compile(r"(?i)^(?:news|blog|articles?|20\d{2})$")),
]
EMPTY_SHELL_CHARS = 80
# Page-builder fragments, feeds, archive listings, and boilerplate legal/privacy/search pages.
NOISE_PATH = re.compile(
    r"(?i)elementskit|wp-json|/feed|/tag/|/author/|/page/\d|/wp-content/|\?|xmlrpc"
    r"|(?:^|[/_\-])(?:privacy(?:[-_]?policy)?|statement|legal|disclaimer|terms(?:[-_]?of[-_]?(?:use|service))?|cookies?(?:[-_]?policy)?|sitemap|search)(?:$|[/_\-.])"
    r"|隐私|法律声明|免责声明|隐私声明|服务条款|全局搜索"
)
# Common language/locale first-segment path prefixes on multilingual sites (WPML, Polylang, Weglot, Shopify, AEM).
LANG_CODES = {
    "en", "zh", "cn", "tw", "hk", "fr", "es", "de", "ru", "ar", "pt", "it", "ja", "jp",
    "ko", "kr", "vi", "vn", "th", "tr", "pl", "nl", "id", "ms", "hi", "bn", "ta", "te",
    "ur", "sv", "da", "fi", "no", "nb", "cs", "hu", "ro", "uk", "el", "he", "fa", "bg",
    "sk", "sr", "hr", "sl", "et", "lv", "lt", "ca", "eu", "gl", "ka", "kk", "uz", "az",
    "hy", "mn", "my", "km", "lo", "ne", "si", "sw", "tl", "af", "sq", "be", "bs", "mk",
}
LANG_ALIASES = {"cn": "zh", "tw": "zh", "hk": "zh", "jp": "ja", "kr": "ko", "vn": "vi", "nb": "no"}
LANG_LOCALE_RE = re.compile(r"^([a-z]{2})(?:[-_]([a-z]{2,4}))?$", re.I)
# "it" and "id" can collide with numeric item IDs like /id/12345; only treat as language when not purely numeric next.
AMBIGUOUS_LANG_CODES = {"it", "id", "no"}


def url_lang_prefix(url: str) -> tuple[str, str] | None:
    """Return (raw_prefix_lower, base_lang) when the URL's first path segment is a language/locale prefix."""
    segs = [s for s in urlparse(url).path.split("/") if s]
    if not segs:
        return None
    head = segs[0].casefold()
    m = LANG_LOCALE_RE.fullmatch(head)
    if not m:
        return None
    code = m.group(1).casefold()
    if code not in LANG_CODES:
        return None
    if head in AMBIGUOUS_LANG_CODES and len(segs) >= 2 and segs[1].isdigit():
        return None
    return head, LANG_ALIASES.get(code, code)


def base_lang_from_html(html_lang: str, blocks: list[tuple[str, str]]) -> str | None:
    """Infer the site's primary language code (e.g. 'en', 'zh') from <html lang> or homepage text."""
    tag = (html_lang or "").strip().casefold()
    if tag:
        m = LANG_LOCALE_RE.match(tag.split(",")[0].strip())
        if m and m.group(1).casefold() in LANG_CODES:
            return LANG_ALIASES.get(m.group(1).casefold(), m.group(1).casefold())
    sample = " ".join(text for _, text in blocks)[:4000]
    if not sample:
        return None
    cjk = sum(1 for ch in sample if "\u4e00" <= ch <= "\u9fff")
    return "zh" if cjk / max(len(sample), 1) > 0.12 else "en"


def is_other_language(url: str, primary_lang: str | None) -> bool:
    """True when URL is under a different language prefix than the site's primary language."""
    if not primary_lang:
        return False
    found = url_lang_prefix(url)
    if not found:
        return False
    _, lang = found
    return lang != primary_lang


# Product and company photos for the material folder; icons and sprites are too small to matter.
PICTURE_EXTENSIONS = re.compile(r"(?i)\.(?:jpe?g|png|webp)$")
PICTURE_MIN_BYTES = 15_000
MAX_PICTURES_PER_PAGE = 12
MAX_PICTURES = 800
DEFAULT_MAX_PAGES = 150
# Without an explicit limit, a sitemap listing more pages raises the limit to fit, up to this.
AUTO_MAX_PAGES = 1000
# Block-based builders (Adobe AEM, many headless CMSs) ship each block's settings as plain
# cells that their script reads and hides: "false", "style dark, pt-s", "id test2",
# "title,series,awards", "/product/us/en/laser-cinema.json". People never see them.
BOOLEAN_CELL = re.compile(r"(?i)true|false|null|undefined|none")
SETTING_KEYS = {"style", "id", "class", "theme", "layout", "variant", "align"}
SETTING_CELL = re.compile(
    r"(?:style|id|class|theme|layout|variant|align)\s*[:=]?\s+[\w#.,\- ]{1,60}"
    r"|[a-z][\w-]*(?:,[a-z][\w-]*)+"
    r"|[a-z]+(?:-[A-Za-z0-9]+)+"
    r"|image|video|icon|media|left|right|center|top|bottom"
    r"|/[\w\-./]+"
    r"|https?://\S+\.(?:json|js|css|svg|png|jpe?g|webp|gif)(?:\?\S*)?"
)
# Signs that the server sends a shell for a script to fill in.
SCRIPT_BUILT = re.compile(
    r"(?i)/scripts/aem\.js|__NEXT_DATA__|__NUXT__|data-reactroot|ng-version=|window\.__INITIAL_STATE__"
    r"|<div id=[\"'](?:root|app|__next|__nuxt)[\"']>\s*</div>"
)
# A script-built page with less readable text than this is read again with a browser.
SCRIPT_THIN_CHARS = 400
FEW_PAGES = 10
JINA_READER = "https://r.jina.ai/"
# Final address of each fetch, so a redirect can widen the scope (set by fetch()).
_FINAL_URLS: dict[str, str] = {}


class PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.current: list[str] | None = None
        self.tag = ""
        self.blocks: list[tuple[str, str]] = []
        self.links: list[str] = []
        self.title = ""
        self.html_lang = ""
        self.in_title = False
        self.stack: list[tuple[str, bool]] = []
        self.table_depth = 0
        self.table_parts: list[str] = []
        self.counter_stack: list[tuple[int, str, list[str]]] = []
        # (index of the text block it belongs to, address, alt text) for each picture in the content.
        self.images: list[tuple[int, str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "html" and not self.html_lang:
            self.html_lang = (values.get("lang") or values.get("xml:lang") or "").strip()
        # Navigation is often a div rather than a semantic <nav>. Do not interpret its labels
        # as product/company prose. Track the opening element, so a nested div cannot end a skip.
        semantic_skip = (
            tag in SKIP_TAGS
            or values.get("role") in {"navigation", "search"}
            or (
                tag not in {"html", "body", "main", "article"}
                and bool(re.search(r"(?i)(?:^|[\s_-])(?:breadcrumb|pagination|pagenav)(?:$|[\s_-])",
                                   values.get("class") or ""))
            )
        )
        if tag not in VOID_TAGS:
            self.stack.append((tag, semantic_skip))
        if semantic_skip:
            self.skip += 1
        if tag == "img" and not self.skip:
            # Lazy-loading themes keep the real address in data-src / data-lazy-src / data-original.
            src = values.get("data-src") or values.get("data-lazy-src") or values.get("data-original") or values.get("src") or ""
            if src and not src.startswith("data:"):
                # Inside an open paragraph or table the picture belongs to it; otherwise to the text before it.
                position = len(self.blocks) if (self.current is not None or self.table_depth) else len(self.blocks) - 1
                self.images.append((position, src, normalize_space(values.get("alt") or values.get("title") or "")))
        if tag == "a":
            href = values.get("href")
            if href:
                self.links.append(href)
        if tag == "table" and not self.skip:
            if not self.table_depth:
                self.flush()
                self.table_parts = []
            self.table_depth += 1
        if self.table_depth and not self.skip:
            # Keep the source grid, including repeated values and merged headers. Only
            # inert table markup survives; website scripts, styles and attributes do not.
            if tag in TABLE_TAGS:
                spans = "".join(f' {key}="{values[key]}"' for key in ("rowspan", "colspan")
                                if tag in {"td", "th"} and re.fullmatch(r"[1-9]\d*", values.get(key) or ""))
                self.table_parts.append(f"<{tag}{spans}>")
            elif tag == "br":
                self.table_parts.append("<br>")
            if tag not in VOID_TAGS:
                for attr in COUNTER_ATTRS:
                    raw_val = (values.get(attr) or "").strip()
                    if COUNTER_VALUE.fullmatch(raw_val):
                        self.counter_stack.append((len(self.stack), raw_val, []))
                        break
            return
        if tag == "title":
            self.in_title = True
        if tag == "br" and self.current is not None and not self.skip:
            self.current.append("\n" if self.tag == "pre" else " ")
        if tag in BLOCK_TAGS and not self.skip:
            self.flush()
            self.current, self.tag = [], tag
        elif tag in INLINE_BLOCK_TAGS and self.current is None and not self.skip:
            self.current, self.tag = [], tag
        elif tag == "div" and not self.skip:
            if self.current is not None and self.tag == "div":
                self.flush()
            if self.current is None and VALUE_DIV_CLASS.search(values.get("class") or ""):
                # Number cards and standalone div titles were previously dropped because only
                # paragraph/heading tags opened a text block. Preserve their real text in place.
                self.current, self.tag = [], "div"
        if tag not in VOID_TAGS and not self.skip:
            for attr in COUNTER_ATTRS:
                raw_val = (values.get(attr) or "").strip()
                if COUNTER_VALUE.fullmatch(raw_val):
                    self.counter_stack.append((len(self.stack), raw_val, []))
                    break

    def handle_endtag(self, tag: str) -> None:
        if tag not in VOID_TAGS:
            for index in range(len(self.stack) - 1, -1, -1):
                if self.stack[index][0] == tag:
                    while self.counter_stack and self.counter_stack[-1][0] > index:
                        _, target, parts = self.counter_stack.pop()
                        inner = "".join(parts)
                        text = target if (not inner.strip() or COUNTER_PLACEHOLDER.fullmatch(inner.strip())) else inner
                        if self.counter_stack:
                            self.counter_stack[-1][2].append(text)
                        elif self.table_depth and not self.skip:
                            self.table_parts.append(escape(re.sub(r"\s+", " ", text)))
                        elif self.current is not None and not self.skip:
                            self.current.append(text)
                    self.skip -= sum(int(skipped) for _, skipped in self.stack[index:])
                    del self.stack[index:]
                    break
        if tag == "title":
            self.in_title = False
        if self.table_depth:
            if tag in TABLE_TAGS:
                self.table_parts.append(f"</{tag}>")
            if tag == "table":
                self.table_depth -= 1
                if not self.table_depth:
                    # Keep each grid together. Repeated page-furniture cleanup must not
                    # mistake a standalone </tr> or common cell value for navigation.
                    table = re.sub(r">\s+<", "><", "".join(self.table_parts))
                    self.blocks.append(("table", table))
                    self.table_parts = []
            return
        if tag in BLOCK_TAGS or (tag in INLINE_BLOCK_TAGS and self.tag == tag) or (tag == "div" and self.tag == "div"):
            self.flush()

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title += data
        elif self.counter_stack and not self.skip:
            self.counter_stack[-1][2].append(data)
        elif self.table_depth and not self.skip:
            self.table_parts.append(escape(re.sub(r"\s+", " ", data)))
        elif self.current is not None and not self.skip:
            self.current.append(data)
        elif not self.skip and data.strip():
            # Prose written directly inside a <div> (e.g. <div class="e_txt_1">...</div>) without <p>.
            self.current, self.tag = [data], "div"

    def flush(self) -> None:
        if self.current is not None:
            raw = "".join(self.current)
            text = "\n".join(normalize_space(line) for line in raw.splitlines()).strip() if self.tag == "pre" else normalize_space(raw)
            if text:
                self.blocks.append((self.tag, text))
        self.current = None


def is_script_built(raw: bytes) -> bool:
    return bool(SCRIPT_BUILT.search(raw[:400_000].decode("utf-8", errors="replace")))


def drop_settings(parser: PageParser, script_built: bool) -> int:
    """Drop block settings a builder hides from people. A lone true/false is never prose, so it
    goes everywhere; the other setting shapes only on script-built pages, where a template site's
    own short cells (a path, a list) are not put at risk. Pictures keep pointing at their text."""
    kept: list[tuple[str, str]] = []
    moved: dict[int, int] = {}
    dropped = 0
    value_next = False
    for index, (tag, text) in enumerate(parser.blocks):
        moved[index] = len(kept)
        loose = script_built and tag in {"div", "p"}
        # A settings row split in two cells: "style" | "grey".
        is_value = value_next and loose and len(text) <= 60 and not re.search(r"[.!?。！？]", text)
        value_next = loose and text.casefold() in SETTING_KEYS
        setting = tag != "table" and (BOOLEAN_CELL.fullmatch(text) or value_next or is_value
                                      or (loose and SETTING_CELL.fullmatch(text)))
        if setting:
            dropped += 1
            continue
        kept.append((tag, text))
    if dropped:
        moved[len(parser.blocks)] = len(kept)
        parser.images = [(moved.get(position, max(len(kept) - 1, 0)) if position >= 0 else position, src, alt)
                         for position, src, alt in parser.images]
        parser.blocks = kept
    return dropped


def parse_html(raw: bytes) -> tuple[PageParser, bool, int]:
    parser = PageParser()
    parser.feed(raw.decode("utf-8", errors="replace"))
    parser.flush()
    script_built = is_script_built(raw)
    return parser, script_built, drop_settings(parser, script_built)


def sections(blocks: list[tuple[str, str]], owners: list[int] | None = None) -> list[dict[str, str]]:
    """One unit per heading section, so a page reads in the order it was written. owners, when
    given, receives the section number of every block."""
    units: list[dict[str, str]] = []
    current: list[str] = []
    for tag, text in blocks:
        if tag in HEADINGS and current:
            units.append({"locator": f"section {len(units) + 1}", "text": "\n".join(current)})
            current = []
        if not current or current[-1] != text:
            current.append(text)
        if owners is not None:
            owners.append(len(units) + 1)
    if current:
        units.append({"locator": f"section {len(units) + 1}", "text": "\n".join(current)})
    return units


def picture_host(host: str, hosts: set[str]) -> bool:
    """The site's own host or one of its subdomains, such as img.example.com."""
    return host in hosts or any(host.endswith("." + h.removeprefix("www.")) for h in hosts)


def save_pictures(url: str, images: list[tuple[int, str, str]], owners: list[int], hosts: set[str], assets: Path,
                  budget: dict[str, int], delay: float) -> list[dict[str, Any]]:
    """Download the page's own pictures once each, named by content, so the vault keeps one copy."""
    saved: list[dict[str, Any]] = []
    for position, src, alt in images:
        if budget["left"] <= 0 or len(saved) >= MAX_PICTURES_PER_PAGE:
            break
        address = urljoin(url, src)
        parsed = urlparse(address)
        if parsed.scheme not in {"http", "https"} or not picture_host((parsed.hostname or "").casefold(), hosts) \
                or not PICTURE_EXTENSIONS.search(parsed.path):
            continue
        try:
            data, kind = fetch(address)
        except (HTTPError, URLError, OSError, TimeoutError, UnicodeError, ValueError):
            continue
        if not kind.casefold().startswith("image/") or len(data) < PICTURE_MIN_BYTES:
            continue
        suffix = PICTURE_EXTENSIONS.search(parsed.path).group(0).casefold().replace(".jpeg", ".jpg")
        name = f"img-{hashlib.sha256(data).hexdigest()[:16]}{suffix}"
        if not (assets / name).is_file():
            assets.mkdir(parents=True, exist_ok=True)
            (assets / name).write_bytes(data)
        section = owners[min(max(position, 0), len(owners) - 1)] if owners else 1
        if all(p["id"] != name for p in saved):
            saved.append({"id": name, "alt": alt, "section": section, "src": address})
        budget["left"] -= 1
        time.sleep(delay / 2)
    return saved


def module_for(url: str) -> str:
    """Judge by the first path segment: product slugs often contain words like "factory"."""
    segments = [part for part in urlparse(url).path.split("/") if part]
    if not segments:
        return MODULES["company"]
    for module, pattern in MODULE_PATHS:
        if pattern.search(segments[0]):
            return MODULES[module]
    # /category/item is how shops lay out products.
    return MODULES["product"] if len(segments) >= 2 else MODULES["other"]


def allowed_hosts(config: dict[str, Any]) -> set[str]:
    hosts = set()
    for site in config.get("websites", []):
        host = (urlparse(site["url"]).hostname or "").casefold()
        hosts.update({host, host.removeprefix("www."), f"www.{host.removeprefix('www.')}"})
    return {host for host in hosts if host}


def _decompress_response(raw: bytes, encoding: str) -> bytes:
    """Decompress gzip/deflate HTTP bodies that urllib.request returns raw."""
    enc = (encoding or "").strip().casefold()
    if enc == "gzip" or raw[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(raw)
        except OSError:
            return raw
    if enc == "deflate":
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                return zlib.decompress(raw, wbits)
            except zlib.error:
                continue
    return raw


def _ascii_url(url: str) -> str:
    """Percent-encode non-ASCII characters (e.g. Chinese image filenames) and spaces for urllib/http.client."""
    parts = urlsplit(url.strip())
    netloc = parts.netloc
    if netloc and not netloc.isascii():
        host = parts.hostname or ""
        try:
            ascii_host = host.encode("idna").decode("ascii")
        except UnicodeError:
            ascii_host = host
        port = f":{parts.port}" if parts.port else ""
        netloc = f"{ascii_host}{port}"
    path = quote(parts.path, safe="/:@!$&'()*+,;=-._~%")
    query = quote(parts.query, safe="=&/:@!$'()*+,;?-._~%")
    fragment = quote(parts.fragment, safe="/:@!$&'()*+,;=?-._~%")
    return urlunsplit((parts.scheme, netloc, path, query, fragment))


def fetch(url: str, timeout: int = 30) -> tuple[bytes, str]:
    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"}
    with urlopen(Request(_ascii_url(url), headers=headers), timeout=timeout) as response:
        kind = response.headers.get("Content-Type", "")
        encoding = response.headers.get("Content-Encoding", "")
        _FINAL_URLS[url] = response.geturl() or url
        raw = response.read(5 * 1024 * 1024)
        try:
            return _decompress_response(raw, encoding), kind
        except EOFError:
            # Some proxies truncate gzip payloads while keeping the encoding header.
            # Retry this page without compression so the crawl can continue.
            retry_headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
            with urlopen(Request(_ascii_url(url), headers=retry_headers), timeout=timeout) as retry:
                _FINAL_URLS[url] = retry.geturl() or url
                return retry.read(5 * 1024 * 1024), retry.headers.get("Content-Type", kind)


def public_host(host: str) -> bool:
    """Only public addresses may go to an outside reader; local and private ones never leave."""
    host = host.strip("[]").casefold()
    if not host or host == "localhost" or host.endswith((".local", ".localhost", ".internal", ".lan")):
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "." in host
    return address.is_global


class PageRenderer:
    """Read a page the way a person's browser shows it. Tries this machine's Playwright with
    the browser already installed (Edge, Chrome, then Playwright's own Chromium), then the
    public Jina Reader for public addresses. Starts nothing until a page needs it."""

    def __init__(self, allow_jina: bool = True, delay: float = 1.0) -> None:
        self.allow_jina = allow_jina
        self.delay = delay
        self.kind: str | None = None
        self.problem = ""
        self.started = False
        self._playwright: Any = None
        self._browser: Any = None
        self._jina_failures = 0
        self._last_jina = 0.0

    def start(self) -> str | None:
        if self.started:
            return self.kind
        self.started = True
        try:
            from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
        except ImportError:
            self.problem = "这台电脑没装网页补读工具（Playwright）"
        else:
            try:
                self._playwright = sync_playwright().start()
                for channel in ("msedge", "chrome", None):
                    try:
                        self._browser = self._playwright.chromium.launch(headless=True, **({"channel": channel} if channel else {}))
                        break
                    except Exception:  # Try the next installed browser.
                        continue
            except Exception as exc:  # Report what went wrong, whatever it was.
                self.problem = f"网页补读工具启动失败：{type(exc).__name__}"
            if self._browser is not None:
                self.kind = "browser"
                return self.kind
            self.problem = self.problem or "网页补读工具找不到可用的浏览器（Edge / Chrome）"
        if self.allow_jina:
            self.kind = "jina"
        return self.kind

    def render(self, url: str) -> tuple[bytes, str] | None:
        """(rendered HTML, final address), or None when it could not be read."""
        if self.start() == "browser":
            page = None
            try:
                page = self._browser.new_page()
                try:
                    page.goto(url, wait_until="networkidle", timeout=45_000)
                except Exception:  # Busy pages never go quiet; what has loaded is still the page.
                    page.wait_for_timeout(3_000)
                return page.content().encode("utf-8"), page.url or url
            except Exception:
                return None
            finally:
                if page is not None:
                    try:
                        page.close()
                    except Exception:
                        pass
        if self.kind == "jina" and public_host(urlparse(url).hostname or "") and self._jina_failures < 3:
            key = os.environ.get("JINA_API_KEY", "").strip()
            # Without a key Jina allows 20 pages a minute per address.
            wait = (0.2 if key else 3.2) - (time.time() - self._last_jina)
            if wait > 0:
                time.sleep(wait)
            headers = {"User-Agent": USER_AGENT, "X-Return-Format": "html"}
            if key:
                headers["Authorization"] = f"Bearer {key}"
            try:
                with urlopen(Request(JINA_READER + _ascii_url(url), headers=headers), timeout=90) as response:
                    data = response.read(5 * 1024 * 1024)
                self._last_jina = time.time()
                return data, url
            except (HTTPError, URLError, OSError, TimeoutError, UnicodeError, ValueError) as exc:
                self._last_jina = time.time()
                self._jina_failures += 1
                if self._jina_failures >= 3:
                    self.problem = (self.problem + "；" if self.problem else "") + f"Jina Reader 连续读取失败（{str(exc)[:60]}）"
        return None

    def close(self) -> None:
        for closer in (getattr(self._browser, "close", None), getattr(self._playwright, "stop", None)):
            if closer:
                try:
                    closer()
                except Exception:
                    pass


def load_aliases(store: Path) -> list[dict[str, str]]:
    path = store / "site-aliases.json"
    return load_json(path) if path.is_file() else []


def in_scope(url: str, hosts: set[str], aliases: list[dict[str, str]]) -> bool:
    """A registered host, or the path a registered home page redirected to."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").casefold()
    if host in hosts:
        return True
    path = parsed.path or "/"
    return any(host == a["host"] and (not a["prefix"] or path == a["prefix"] or path.startswith(a["prefix"] + "/"))
               for a in aliases)


def sitemap_urls(base: str, robots: RobotFileParser) -> list[str]:
    found, queue = [], list(robots.site_maps() or []) or [urljoin(base, "/sitemap.xml")]
    for _ in range(20):
        if not queue:
            break
        try:
            data, _ = fetch(queue.pop(0))
            root = ET.fromstring(data)
        except (HTTPError, URLError, OSError, ET.ParseError, TimeoutError):
            continue
        for loc in root.iter():
            if loc.tag.endswith("loc") and loc.text:
                (queue if loc.text.strip().endswith(".xml") else found).append(loc.text.strip())
    return found


def page_kind(url: str, text_length: int, script_built: bool = False) -> str:
    if NOISE_PATH.search(url):
        return "noise"
    if text_length < (SCRIPT_THIN_CHARS if script_built else EMPTY_SHELL_CHARS):
        return "needs_browser"
    return "case" if CASE_PATH.search(urlparse(url).path) else "page"


def record_page(store: Path, pages: dict[str, dict[str, Any]], url: str, title: str, units: list[dict[str, str]], raw: bytes,
                script_built: bool = False, read_by: str = "") -> dict[str, Any]:
    key = canonical_snapshot_url(url)
    previous = next((p for p in pages.values() if canonical_snapshot_url(p["url"]) == key), {})
    page_id = previous.get("page_id") or f"web-{short_hash(url, 16)}"
    url = previous.get("url", url)
    html_sha = hashlib.sha256(raw).hexdigest()
    length = sum(len(unit["text"]) for unit in units)
    page = {
        "page_id": page_id, "url": url, "title": normalize_space(title) or urlparse(url).path or url,
        "module": module_for(url), "kind": page_kind(url, length, script_built and not read_by), "html_sha256": html_sha,
        # Unchanged pages keep their date, so a refresh shows what really changed.
        "fetched_at": previous.get("fetched_at") if previous.get("html_sha256") == html_sha else datetime.now().astimezone().isoformat(timespec="seconds"),
        "characters": length,
        **({"read_by": read_by} if read_by else {}),
    }
    (store / "raw").mkdir(parents=True, exist_ok=True)
    (store / "raw" / f"{html_sha[:16]}.html").write_bytes(raw)
    write_json(store / "units" / f"{page_id}.json", {"item_id": page_id, "url": url, "units": units})
    pages[page_id] = page
    return page


def read_robots(base: str) -> RobotFileParser | None:
    """Read robots.txt with the same User-Agent as the crawl.

    RobotFileParser.read() sends Python-urllib's default header and turns any 401/403 from a WAF
    into disallow_all = True, falsely blocking the whole site.
    """
    url = urljoin(base, "/robots.txt")
    try:
        raw, kind = fetch(url)
    except (HTTPError, URLError, OSError, TimeoutError):
        return None
    if "html" in kind.casefold():
        return None
    robots = RobotFileParser(url)
    robots.parse(raw.decode("utf-8", errors="replace").splitlines())
    return robots


def normalize_crawl_url(raw: str, base: str) -> str:
    """Strip fragments while keeping a path's trailing slash (stripping it breaks some servers/TLS redirects)."""
    url = urldefrag(raw)[0] or base
    parsed = urlparse(url)
    return url if parsed.path else url + "/"


def _resolve_max_pages(cli_value: int | None, config: dict[str, Any]) -> int:
    if cli_value is not None and cli_value > 0:
        return cli_value
    cfg_val = config.get("website_max_pages")
    if isinstance(cfg_val, int) and cfg_val > 0:
        return cfg_val
    try:
        parsed = int(str(cfg_val or "").strip())
        if parsed > 0:
            return parsed
    except (ValueError, TypeError):
        pass
    return DEFAULT_MAX_PAGES


def _suggested_next_limit(current: int) -> int:
    if current < 300:
        return 300
    if current < 500:
        return 500
    return current + 200


RERUN_HINT = ("不用现在装：把这条提醒转给知识库专员，让他在装好「网页补读」的电脑上重跑官网读取"
              "（安装向导里的「网页补读」一项，或 pip install playwright）。")


def website_alerts(report: dict[str, Any], usable: int, needs_browser: int) -> list[str]:
    """Plain-language problems with this website read, for people and for the AI's report."""
    crawl_report = report.get("last_crawl", report)
    alerts: list[str] = []
    for moved in crawl_report.get("redirected_sites", []):
        alerts.append(f"**登记的官网会跳到别的网址**：{moved['from']} → {moved['to']}。这次已跟着读新网址下的页面；"
                      f"建议把 kb-config.json 的官网网址改成 {moved['to']}。")
    if crawl_report.get("hit_page_limit"):
        cur_max = int(crawl_report.get("max_pages") or DEFAULT_MAX_PAGES)
        rem_cnt = int(crawl_report.get("remaining_urls") or 0)
        by_pref = crawl_report.get("unfetched_by_prefix") or {}
        pref_note = ""
        if isinstance(by_pref, dict) and by_pref:
            top5 = "、".join(f"`{k}` {v}" for k, v in list(by_pref.items())[:5])
            pref_note = f"（主要路径分布：{top5}）"
        alerts.append(f"**官网已抓满上限（{cur_max} 页），站内仍有约 {rem_cnt} 个未抓取链接**{pref_note}："
                      f"如果产品页或核心栏目没有抓全，请直接告诉 AI“把官网抓取上限调到 {_suggested_next_limit(cur_max)} 页"
                      "重抓官网并更新知识库”（无需操作命令行）。")
    reader = crawl_report.get("reader", "")
    problem = crawl_report.get("reader_problem", "")
    if needs_browser:
        if reader in {"browser", "jina"} and not problem:
            alerts.append(f"**{needs_browser} 页补读后正文还是很少**：多半是纯图片页、要登录或被网站拦截。"
                          "请知识库专员打开这几页看一眼，需要的话用浏览器保存后 --browser-capture 导入。")
        else:
            why = "这次关掉了网页补读" if reader == "off" else (problem or "这台电脑没装网页补读工具")
            alerts.append(f"**{needs_browser} 页是浏览器现拼的，正文没读全**（{why}）。{RERUN_HINT}")
    elif crawl_report.get("script_built_site") and reader != "browser":
        how = {"jina": "只用 Jina Reader 补读了正文太少的页", "off": "这次关掉了网页补读"}.get(reader, problem or "没有补读")
        alerts.append(f"**这是浏览器现拼的官网**（{how}）：已去掉 {crawl_report.get('settings_dropped', 0)} 个页面设置项，"
                      f"正文能用，但参数表、菜单链接可能不全。{RERUN_HINT}")
    if crawl_report.get("fetched") and usable < FEW_PAGES and not crawl_report.get("hit_page_limit"):
        alerts.append(f"**只读到 {usable} 页正文**：小官网可能就这么多；如果官网明显不止这些，多半是链接靠浏览器现拼，"
                      "或登记的网址不对。请知识库专员对照官网菜单核对。")
    return alerts


def crawl(config: dict[str, Any], store: Path, pages: dict[str, dict[str, Any]], max_pages: int, delay: float,
          pictures: dict[str, list[dict[str, Any]]] | None = None, renderer: PageRenderer | None = None,
          auto_limit: bool = False, primary_lang_only: bool = True) -> dict[str, Any]:
    hosts = allowed_hosts(config)
    aliases = load_aliases(store)
    picture_hosts = hosts | {a["host"] for a in aliases}
    report: dict[str, Any] = {
        "fetched": 0,
        "max_pages": max_pages,
        "hit_page_limit": False,
        "remaining_urls": 0,
        "unfetched_by_prefix": {},
        "blocked_by_robots": 0,
        "skipped_other_lang": 0,
        "failed": [],
        "needs_browser": [],
        "thin_after_browser": [],
        "pictures": 0,
        "settings_dropped": 0,
        "script_built_pages": 0,
        "rendered": {},
        "redirected_sites": [],
        "redirected_away": 0,
    }
    budget = {"left": MAX_PICTURES}
    remaining_keys: set[str] = set()
    sites = list(config.get("websites", []))
    script_site = False

    for idx, site in enumerate(sites):
        base = site["url"]
        if report["fetched"] >= max_pages:
            remaining_keys.add(normalize_crawl_url(base, base).rstrip("/"))
            continue
        robots = read_robots(base)
        listed = sitemap_urls(base, robots) if robots else []
        primary_lang = (url_lang_prefix(base) or (None, None))[1] if primary_lang_only else None
        skipped_lang_keys: set[str] = set()

        def wanted(candidate: str, count_skip: bool = False) -> bool:
            if not (in_scope(candidate, hosts, aliases) and not SKIP_EXTENSIONS.search(urlparse(candidate).path)
                    and not NOISE_PATH.search(candidate)):
                return False
            if primary_lang_only and is_other_language(candidate, primary_lang):
                if count_skip:
                    ckey = normalize_crawl_url(candidate, base).rstrip("/")
                    if ckey not in skipped_lang_keys:
                        skipped_lang_keys.add(ckey)
                        report["skipped_other_lang"] += 1
                return False
            return True

        def apply_auto_limit() -> None:
            nonlocal max_pages
            if auto_limit and listed:
                # Size the limit to primary-language, non-noise sitemap pages so large catalogues are not cut at 150.
                wanted_listed = len({normalize_crawl_url(u, base).rstrip("/") for u in listed if wanted(u, count_skip=True)})
                report["sitemap_pages"] = report.get("sitemap_pages", 0) + wanted_listed
                max_pages = min(AUTO_MAX_PAGES, max(max_pages, report["sitemap_pages"] + 30))
                report["max_pages"] = max_pages

        auto_limit_applied = False
        queue = [base] + listed
        seen: set[str] = set()
        first = True
        while queue and report["fetched"] < max_pages:
            url = normalize_crawl_url(queue.pop(0), base)
            key = url.rstrip("/")
            if key in seen or not wanted(url, count_skip=not first):
                continue
            seen.add(key)
            if robots and not robots.can_fetch(USER_AGENT, url):
                report["blocked_by_robots"] += 1
                continue
            try:
                raw, kind = fetch(url)
            except (HTTPError, URLError, OSError, TimeoutError) as exc:
                report["failed"].append({"url": url, "error": str(exc)[:120]})
                if first and not auto_limit_applied:
                    apply_auto_limit()
                    auto_limit_applied = True
                first = False
                continue
            final = normalize_crawl_url(_FINAL_URLS.pop(url, url), base)
            if final.rstrip("/") != key:
                if first and not in_scope(final, hosts, aliases):
                    # The registered home page itself moved: follow it, but only under its new path.
                    target = urlparse(final)
                    alias = {"host": (target.hostname or "").casefold(), "prefix": target.path.rstrip("/")}
                    aliases.append(alias)
                    picture_hosts.add(alias["host"])  # Its pictures are the client's own too.
                    write_json(store / "site-aliases.json", aliases)
                    report["redirected_sites"].append({"from": url, "to": final})
                elif not in_scope(final, hosts, aliases):
                    report["redirected_away"] += 1
                    first = False
                    continue
                if final.rstrip("/") in seen:
                    first = False
                    continue
                seen.add(final.rstrip("/"))
                url = final
            was_first = first
            first = False
            if "html" not in kind.casefold():
                if was_first and not auto_limit_applied:
                    apply_auto_limit()
                    auto_limit_applied = True
                continue
            parser, script_built, dropped = parse_html(raw)
            if was_first and primary_lang_only and not primary_lang:
                primary_lang = (url_lang_prefix(url) or (None, None))[1] or base_lang_from_html(parser.html_lang, parser.blocks)
            if was_first and not auto_limit_applied:
                apply_auto_limit()
                auto_limit_applied = True
            report["settings_dropped"] += dropped
            if script_built:
                report["script_built_pages"] += 1
                script_site = True
            read_by = ""
            plain_length = sum(len(text) for _, text in parser.blocks)
            thin = plain_length < (SCRIPT_THIN_CHARS if script_built else EMPTY_SHELL_CHARS)
            # A script-built site is read with the local browser throughout (menus, spec tables);
            # the outside reader is only asked for pages that came back thin.
            browser_checked = False
            if renderer is not None and not NOISE_PATH.search(url) and (thin or (script_site and renderer.start() == "browser")):
                rendered = renderer.render(url)
                if rendered:
                    browser_checked = (renderer.kind == "browser")
                    shown, shown_built, shown_dropped = parse_html(rendered[0])
                    if sum(len(text) for _, text in shown.blocks) > plain_length:
                        parser, raw, read_by = shown, rendered[0], renderer.kind or ""
                        report["settings_dropped"] += shown_dropped
                        report["rendered"][read_by] = report["rendered"].get(read_by, 0) + 1
            owners: list[int] = []
            page = record_page(store, pages, url, parser.title, sections(parser.blocks, owners), raw, script_built, read_by)
            report["fetched"] += 1
            # Customer stories wait for consent, so their pictures are not taken either.
            if pictures is not None and page["kind"] == "page":
                pictures[page["page_id"]] = save_pictures(url, parser.images, owners, picture_hosts, store.parent / "assets", budget, delay)
                report["pictures"] += len(pictures[page["page_id"]])
            if page["kind"] == "needs_browser":
                if browser_checked:
                    report["thin_after_browser"].append(url)
                else:
                    report["needs_browser"].append(url)
            queue.extend(urljoin(url, link) for link in parser.links)
            time.sleep(delay)
        if report["fetched"] >= max_pages and queue:
            for raw_next in queue:
                cand = normalize_crawl_url(raw_next, base)
                ckey = cand.rstrip("/")
                if ckey in seen or not wanted(cand):
                    continue
                remaining_keys.add(ckey)
    if report["fetched"] >= max_pages and remaining_keys:
        report["hit_page_limit"] = True
        report["remaining_urls"] = len(remaining_keys)
        prefix_counts: dict[str, int] = {}
        for rem_url in remaining_keys:
            segs = [s for s in urlparse(rem_url).path.split("/") if s]
            pref = f"/{segs[0]}" if segs else "/"
            prefix_counts[pref] = prefix_counts.get(pref, 0) + 1
        report["unfetched_by_prefix"] = dict(sorted(prefix_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:12])
    report["script_built_site"] = script_site
    if renderer is not None and renderer.started:
        report["reader"] = renderer.kind or ""
        if renderer.problem:
            report["reader_problem"] = renderer.problem
    return report


def import_capture(path: Path, config: dict[str, Any], store: Path, pages: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """A browser capture: {"url": ..., "title": ..., "blocks": [{"tag": "h1", "text": ...}]}."""
    capture = load_json(path)
    if not in_scope(capture["url"], allowed_hosts(config), load_aliases(store)):
        raise SystemExit(f"{capture['url']} 不在 kb-config.json 登记的官网域名里，不导入。")
    blocks = [(entry.get("tag", "p"), normalize_space(entry.get("text", ""))) for entry in capture.get("blocks", [])]
    raw = json.dumps(capture, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return record_page(store, pages, capture["url"], capture.get("title", ""), sections([b for b in blocks if b[1]]), raw)


def canonical_snapshot_url(url: str) -> str:
    """An identity key only: changing slash spelling must not change an existing source id."""
    parsed = urlsplit(url)
    if parsed.scheme.casefold() not in {"http", "https"} or parsed.username or parsed.password:
        raise ValueError(f"快照里不是可接受的官网网址：{url}")
    return urlunsplit((parsed.scheme.casefold(), parsed.netloc.casefold(), parsed.path.rstrip("/") or "/",
                       parsed.query, ""))


def merge_duplicate_page_urls(store: Path, pages: dict[str, dict[str, Any]]) -> int:
    """Repair slash aliases from old crawls, keeping the first identity and latest evidence.

    Original HTML and alias unit files remain available. Validate every replacement before
    writing, so an incomplete alias cannot replace a working published source.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for page in pages.values():
        groups.setdefault(canonical_snapshot_url(page["url"]), []).append(page)
    changes = []
    for group in groups.values():
        if len(group) < 2:
            continue
        first = min(group, key=lambda p: (p.get("fetched_at", ""), p["url"].endswith("/"), p["page_id"]))
        latest = max(group, key=lambda p: p.get("fetched_at", ""))
        record = load_json(store / "units" / f"{latest['page_id']}.json")
        if record.get("item_id") != latest["page_id"] or canonical_snapshot_url(record.get("url", "")) != canonical_snapshot_url(latest["url"]):
            raise ValueError(f"正文与快照页面身份不对应：{latest['page_id']}")
        raw = store / "raw" / f"{latest['html_sha256'][:16]}.html"
        if not raw.is_file() or hashlib.sha256(raw.read_bytes()).hexdigest() != latest["html_sha256"]:
            raise ValueError(f"原始 HTML 哈希不一致，不合并：{latest['page_id']}")
        page = {**latest, "page_id": first["page_id"], "url": first["url"]}
        changes.append((group, page, {**record, "item_id": first["page_id"], "url": first["url"]}))
    for group, page, record in changes:
        write_json(store / "units" / f"{page['page_id']}.json", record)
        for alias in group:
            pages.pop(alias["page_id"], None)
        pages[page["page_id"]] = page
    return sum(len(group) - 1 for group, _, _ in changes)


def is_listing_page(title: str, raw: bytes | None = None) -> bool:
    """Explicit archive titles/body classes identify listings even below the site's first level."""
    if re.search(r"(?i)\barchives?\s*(?:[-|—]|$)", title):
        return True
    if raw:
        match = re.search(r"(?is)<body\b[^>]*\bclass\s*=\s*['\"]([^'\"]*)", raw.decode("utf-8", errors="replace"))
        if match and re.search(r"(?i)(?:^|\s)(?:archive|category|tag|post-type-archive)(?:\s|$|-)", match[1]):
            return True
    return False


class SnapshotReader:
    """Read a saved website folder or run-record ZIP without extracting arbitrary archive paths."""
    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self.archive: zipfile.ZipFile | None = None
        self.prefix = ""
        if self.path.is_file() and zipfile.is_zipfile(self.path):
            self.archive = zipfile.ZipFile(self.path)
            choices = [entry.filename for entry in self.archive.infolist()
                       if entry.filename == "pages.json" or entry.filename.endswith("/website/pages.json")]
            if len(choices) != 1:
                self.archive.close()
                raise ValueError("ZIP 中必须恰好有一份 website/pages.json，不能猜选快照。")
            self.prefix = choices[0][:-len("pages.json")]
        elif not self.path.is_dir() or not (self.path / "pages.json").is_file():
            raise ValueError("--import-snapshot 要给含 pages.json 的官网目录，或包含它的运行记录 ZIP。")

    def close(self) -> None:
        if self.archive is not None:
            self.archive.close()

    def read(self, relative: str, required: bool = True) -> bytes | None:
        # Names below are constructed from checked ids/hashes, never from archive member paths.
        if any(part in {"..", ""} for part in relative.split("/")) or "\\" in relative or relative.startswith("/"):
            raise ValueError("不接受快照路径穿越。")
        if self.archive is not None:
            name = self.prefix + relative
            matches = [entry for entry in self.archive.infolist() if entry.filename == name]
            if len(matches) > 1:
                raise ValueError(f"ZIP 里有重名成员：{relative}")
            if not matches:
                if required:
                    raise ValueError(f"快照缺少 {relative}")
                return None
            if matches[0].file_size > 20 * 1024 * 1024:
                raise ValueError(f"单个官网快照成员超过 20MB：{relative}")
            return self.archive.read(matches[0])
        item = (self.path / relative).resolve()
        if not item.is_relative_to(self.path):
            raise ValueError("快照成员指向目录外部。")
        if not item.is_file():
            if required:
                raise ValueError(f"快照缺少 {relative}")
            return None
        return item.read_bytes()


def deduplicate_shared_sections(store: Path, pages: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep an exact shared section once, favouring company/home pages over product detail pages.

    This removes repeated template sections without deleting every copy of legitimate company
    claims. No text is rewritten, and single-page content is never dropped by this rule.
    """
    records: dict[str, dict[str, Any]] = {}
    occurrences: dict[str, set[str]] = {}
    for page_id, page in pages.items():
        target = store / "units" / f"{page_id}.json"
        if not target.is_file() or page.get("is_listing"):
            continue
        record = load_json(target)
        records[page_id] = record
        for unit in record.get("units", []):
            text = unit.get("text", "")
            if text:
                occurrences.setdefault(text, set()).add(page_id)

    def rank(page_id: str) -> tuple[int, int, str]:
        page = pages[page_id]
        parts = [p for p in urlparse(page["url"]).path.split("/") if p]
        return (0 if not parts else 1 if page.get("module") == MODULES["company"] else 2,
                len(parts), page["url"])

    # Identical descriptions/specifications shared by a few related products remain
    # evidence on each page. Only sections common to most of the site are furniture.
    threshold = max(3, (len(records) + 1) // 2)
    owners = {text: min(ids, key=rank) for text, ids in occurrences.items() if len(ids) >= threshold}
    removed = []
    for page_id, record in records.items():
        kept = []
        for unit in record.get("units", []):
            text = unit.get("text", "")
            owner = owners.get(text)
            if owner and owner != page_id:
                removed.append({"page_id": page_id, "locator": unit.get("locator"),
                                "retained_on": owner, "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                                "characters": len(text)})
            else:
                kept.append(unit)
        if kept != record.get("units", []):
            write_json(store / "units" / f"{page_id}.json", {**record, "units": kept})
            pages[page_id]["characters"] = sum(len(u.get("text", "")) for u in kept)
    return removed


def import_snapshot(path: Path, config: dict[str, Any], store: Path,
                    pages: dict[str, dict[str, Any]], reparse: bool = False) -> dict[str, Any]:
    """Validate and merge already supplied local snapshots. This function never calls fetch()."""
    reader = SnapshotReader(path)
    try:
        source_pages = json.loads(reader.read("pages.json").decode("utf-8-sig"))
        if not isinstance(source_pages, list):
            raise ValueError("快照 pages.json 必须是页面数组。")
        previous_report = reader.read("fetch-report.json", required=False)
        previous_report = json.loads(previous_report.decode("utf-8-sig")) if previous_report else None
        # Repeated offline imports keep the actual last online crawl, rather than
        # nesting offline reports until its failed URLs disappear from governance.
        while previous_report and isinstance(previous_report.get("last_crawl"), dict):
            previous_report = previous_report["last_crawl"]
        known_urls = {canonical_snapshot_url(page["url"]): page for page in pages.values()}
        hosts = allowed_hosts(config)
        # A snapshot taken after a home-page redirect carries the redirect it followed.
        supplied_aliases = reader.read("site-aliases.json", required=False)
        aliases = load_aliases(store)
        for alias in (json.loads(supplied_aliases.decode("utf-8-sig")) if supplied_aliases else []):
            if (isinstance(alias, dict) and isinstance(alias.get("host"), str) and isinstance(alias.get("prefix"), str)
                    and alias not in aliases):
                aliases.append({"host": alias["host"].casefold(), "prefix": alias["prefix"]})
        pending = []
        seen: set[str] = set()
        seen_ids: set[str] = set()
        # Validate the complete supplied snapshot before writing any imported page.
        for source in source_pages:
            page_id, digest, url = source.get("page_id", ""), source.get("html_sha256", ""), source.get("url", "")
            if not re.fullmatch(r"web-[a-f0-9]{16}", page_id) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                raise ValueError("快照的页面编号或 HTML SHA-256 格式无效。")
            if page_id in seen_ids:
                raise ValueError(f"快照里页面编号重复：{page_id}")
            seen_ids.add(page_id)
            key = canonical_snapshot_url(url)
            if not in_scope(url, hosts, aliases):
                raise ValueError(f"快照网址不在登记的官网域名内：{url}")
            if key in seen:
                raise ValueError(f"快照里同一规范化网址出现两次：{url}")
            seen.add(key)
            if not source.get("fetched_at"):
                raise ValueError(f"快照缺少原始读取时间：{page_id}")
            record = json.loads(reader.read(f"units/{page_id}.json").decode("utf-8-sig"))
            if record.get("item_id") != page_id or canonical_snapshot_url(record.get("url", "")) != key:
                raise ValueError(f"正文与快照页面身份不对应：{page_id}")
            raw = reader.read(f"raw/{digest[:16]}.html", required=reparse)
            if raw is not None and hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError(f"原始 HTML 哈希不一致，不导入：{page_id}")
            units = record.get("units", [])
            title = source.get("title", "")
            if reparse:
                parser, _, _ = parse_html(raw)
                units = sections(parser.blocks)
                title = parser.title or title
            if not isinstance(units, list) or any(not isinstance(u, dict) or not isinstance(u.get("text"), str) for u in units):
                raise ValueError(f"快照正文格式无效：{page_id}")
            known = known_urls.get(key)
            if not known and page_id in pages and canonical_snapshot_url(pages[page_id]["url"]) != key:
                raise ValueError(f"快照页面编号与现有其他网址冲突：{page_id}")
            if known and source["fetched_at"] < known.get("fetched_at", ""):
                continue
            target_id = known["page_id"] if known else page_id
            target_url = known["url"] if known else url
            page = {**source, "page_id": target_id, "url": target_url, "title": normalize_space(title),
                    "characters": sum(len(u["text"]) for u in units), "module": module_for(target_url),
                    "is_listing": is_listing_page(title, raw)}
            page["kind"] = "listing" if page["is_listing"] else page_kind(target_url, page["characters"])
            pending.append((page, units, raw))
        for page, units, raw in pending:
            write_json(store / "units" / f"{page['page_id']}.json",
                       {"item_id": page["page_id"], "url": page["url"], "units": units})
            if raw is not None:
                target = store / "raw" / f"{page['html_sha256'][:16]}.html"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw)
            pages[page["page_id"]] = page
        if aliases:
            write_json(store / "site-aliases.json", aliases)
        removed = deduplicate_shared_sections(store, pages) if reparse else []
        write_json(store / "parse-report.json", {"offline": True, "reparsed": reparse,
                   "imported_pages": len(pending), "shared_sections_removed": removed})
        return {"offline": True, "imported": len(pending), "reparsed": len(pending) if reparse else 0,
                "failed": [], "needs_browser": [], "pictures": 0,
                "shared_sections_removed": len(removed),
                **({"using_snapshot": previous_report["using_snapshot"]} if previous_report and previous_report.get("using_snapshot") else {}),
                **({"last_crawl": previous_report} if previous_report else {})}
    finally:
        reader.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Read the client's own website into the build.")
    parser.add_argument("--out", required=True, help="Run directory")
    parser.add_argument("--config", required=True, help="kb-config.json with a websites list")
    parser.add_argument("--max-pages", type=int, default=None, help=f"Max HTML pages to crawl (default: kb-config website_max_pages or {DEFAULT_MAX_PAGES})")
    parser.add_argument("--delay", type=float, default=1.0, help="Seconds between requests")
    parser.add_argument("--browser-capture", action="append", default=[], help="Saved browser capture JSON; repeat")
    parser.add_argument("--import-snapshot", help="Offline: website folder or run-record ZIP; never crawl or download")
    parser.add_argument("--reparse", action="store_true", help="With --import-snapshot: reparse its hash-checked original HTML")
    parser.add_argument("--vault", help="Published project: start from the website snapshot kept there")
    parser.add_argument("--no-pictures", action="store_true", help="Read the text only, without the site's photos")
    parser.add_argument("--no-render", action="store_true",
                        help="Never re-read script-built pages with a browser or Jina Reader (kb-config: website_render: never)")
    parser.add_argument("--all-languages", action="store_true",
                        help="Crawl all language copies instead of only the website's primary language (kb-config: website_all_languages: true)")
    args = parser.parse_args()
    if args.import_snapshot and args.browser_capture:
        parser.error("--import-snapshot 和 --browser-capture 不能同时使用")
    if args.reparse and not args.import_snapshot:
        parser.error("--reparse 必须搭配 --import-snapshot")
    return args


def main() -> int:
    args = parse_args()
    if not run_lock(Path(args.out).resolve(), "fetch_website.py"):
        return 3
    config = load_config(Path(args.config))
    if not config.get("websites"):
        raise SystemExit('kb-config.json 里没有 "websites"，例如 [{"url": "https://www.example.com", "role": "primary"}]')
    if args.vault:
        restore(Path(args.out).resolve(), Path(args.vault).resolve())
    store = Path(args.out).resolve() / BUILD_DIRECTORY / "website"
    index = store / "pages.json"
    pages = {page["page_id"]: page for page in load_json(index)} if index.is_file() else {}
    merged_aliases = merge_duplicate_page_urls(store, pages)
    if merged_aliases:
        write_json(index, sorted(pages.values(), key=lambda page: page["url"]))
    if args.import_snapshot:
        try:
            report = import_snapshot(Path(args.import_snapshot), config, store, pages, args.reparse)
        except (ValueError, OSError, zipfile.BadZipFile) as exc:
            print(f"官网离线快照未导入：{exc}")
            return 2
    elif args.browser_capture:
        imported = [import_capture(Path(p), config, store, pages) for p in args.browser_capture]
        report = {"imported": len(imported)}
        previous_report = store / "fetch-report.json"
        if previous_report.is_file():
            previous = load_json(previous_report)
            crawl_report = previous.get("last_crawl", previous)
            if "fetched" in crawl_report:
                report["last_crawl"] = crawl_report
    else:
        picture_index = store / "pictures.json"
        pictures = load_json(picture_index) if picture_index.is_file() else {}
        effective_max_pages = _resolve_max_pages(args.max_pages, config)
        explicit_limit = effective_max_pages != DEFAULT_MAX_PAGES or args.max_pages is not None \
            or config.get("website_max_pages") not in (None, "", 0)
        all_languages = bool(args.all_languages or config.get("website_all_languages"))
        render_off = args.no_render or str(config.get("website_render", "auto")).casefold() == "never"
        renderer = None if render_off else PageRenderer(allow_jina=config.get("website_jina", True) is not False,
                                                        delay=args.delay)
        try:
            report = crawl(config, store, pages, effective_max_pages, args.delay, None if args.no_pictures else pictures,
                           renderer, auto_limit=not explicit_limit, primary_lang_only=not all_languages)
        finally:
            if renderer is not None:
                renderer.close()
        if render_off:
            report["reader"] = "off"
        if not args.no_pictures:
            write_json(picture_index, pictures)
    usable = [p for p in pages.values() if p["kind"] in {"page", "case"}]
    snapshot = min((p["fetched_at"][:10] for p in usable), default=None)
    report.update(checked_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                  sites=[site["url"] for site in config["websites"]], usable_pages=len(usable))
    if not args.browser_capture and not args.import_snapshot and not report["fetched"] and usable:
        report["using_snapshot"] = snapshot  # Pages read earlier stay; a failed refresh removes nothing.
    write_json(store / "fetch-report.json", report)
    write_json(index, sorted(pages.values(), key=lambda page: page["url"]))
    counts: dict[str, int] = {}
    for page in pages.values():
        counts[page["kind"]] = counts.get(page["kind"], 0) + 1
    lines = ["# 官网页面", "", f"共 {len(pages)} 页：" + "，".join(f"{k} {v}" for k, v in counts.items()), ""]
    alerts = website_alerts(report, len(usable), counts.get("needs_browser", 0))
    lines.extend(f"> ⚠️ {alert}\n" for alert in alerts)
    lines.extend(["| 页面 | 模块 | 类型 | 字数 |", "| --- | --- | --- | --- |"])
    lines.extend(f"| [{p['title']}]({p['url']}) | {p['module']} | {p['kind']} | {p['characters']} |"
                 for p in sorted(pages.values(), key=lambda page: page["url"]))
    write_text(store / "官网页面.md", "\n".join(lines) + "\n")
    print(json.dumps({**{k: v for k, v in report.items() if k != "failed"}, "failed": len(report.get("failed", [])),
                      "pages": counts}, ensure_ascii=False))
    for alert in alerts:
        print("⚠️ " + alert.replace("**", ""))
    for failure in report.get("failed", [])[:5]:
        print(f"读取失败：{failure['url']}：{failure['error']}")
    if report.get("using_snapshot"):
        print(f"这次一页也没读到，沿用已保存的官网快照（最早 {report['using_snapshot']}）。")
    elif not usable:
        print("官网一页可用正文也没读到，详情见 04_知识库构建/website/fetch-report.json。"
              "检查网址和网络；网站拦截时用浏览器保存页面，再 --browser-capture 导入。")
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
