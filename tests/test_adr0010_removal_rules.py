"""ADR-0010: what the guard removes. The mistaken removals found in 22 built libraries are the test cases."""
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import guard_blocks  # noqa: E402
from guard_blocks import (  # noqa: E402
    ROW_PATTERNS, contact_hits, hard_hits, is_quotation_row, scan_block, strip_repeated_lines, table_label,
)


def hits(text: str, own_domains=frozenset(), own_contacts=()) -> list[str]:
    return hard_hits(text, None, set(own_domains), list(own_contacts))


class PriceTests(unittest.TestCase):
    def test_words_that_are_not_money(self) -> None:
        for text in ("Updated September 2026 European buyers", "DC09/DC13 Euro 6系列",
                     "背板带宽 8.8Gbps", "with $\\geq$ 3x device weight capacity",
                     "最大启闭力矩宜为 $240 \\, m-m$", "检测量程： $100\\%$ LEL",
                     "接触电阻应不大于 $50m\\Omega$ 。"):
            self.assertNotIn("price", hits(text), text)

    def test_real_amounts_still_removed(self) -> None:
        for text in ("Unit price USD 6.8", "单价 6.8", "Cloud starts at $5 for a week", "12 EUR per piece",
                     "Purchase Price USD 70,000–80,000", "US$ 15.40–1,365", "100RMB per set"):
            self.assertIn("price", hits(text), text)


class CostAndOrderTests(unittest.TestCase):
    def test_bare_cost_only_in_quotations(self) -> None:
        self.assertNotIn("bare_cost", hits("2 元器件参数测试仪"))
        self.assertNotIn("bare_cost", hits("可以装8块硬盘"))
        self.assertTrue(ROW_PATTERNS["bare_cost"].search("面料 12元/米"))

    def test_order_number_needs_a_number(self) -> None:
        for text in ("售后请提供订单号", "订单号: N/A"):
            self.assertNotIn("order_number", hits(text), text)
        for text in ("订单号：SO20231208", "PO# 45021", "订单编号 A-1234"):
            self.assertIn("order_number", hits(text), text)


class TradeAndPaymentTests(unittest.TestCase):
    def test_public_lists_and_technical_abbreviations_stay(self) -> None:
        for text in ("Price Terms : FOB/CFR/CIF/DDP/DAP", "Flexible Trade Terms: FOB, CIF, and EXW",
                     "You can make payment by T/T, Western Union, Paypal,etc.", "We accept T/T, L/C",
                     "2CIF：两倍CIF分辨率，即704×288像素", "4CIF（通常所说的D1）", "D/A 转换器",
                     "under 16 CFR Part 1242", "round shape, and balance before use",
                     "cut put-in costs by up to 30% against old wired cameras", "FOB price is the price at port",
                     "CIP System Upgrade: the old CIP system is simple"):
            found = hits(text)
            self.assertNotIn("trade_term", found, text)
            self.assertNotIn("payment_term", found, text)

    def test_deal_terms_removed(self) -> None:
        self.assertIn("trade_term", hits("FOB Ningbo, delivery in 30 days"))
        self.assertIn("trade_term", hits("Price term: EXW SHENZHEN"))
        self.assertIn("trade_term", hits("报价条件 FOB 宁波"))
        for text in ("30% deposit, 70% balance before shipment", "A3:100% T/T in advance before shipping",
                     "balance against copy of B/L", "低于1500平方需缴纳1万定金", "账期 60 天", "Payment: net 30 days"):
            self.assertIn("payment_term", hits(text), text)


class ContactTests(unittest.TestCase):
    def test_own_free_mail_listed_in_contacts_stays(self) -> None:
        text = "Https://www.bl28.com E-mail:dgbailin@126.com"
        self.assertIn("email", contact_hits(text, set(), []))
        self.assertEqual(contact_hits(text, set(), ["dgbailin@126.com"]), [])

    def test_own_domain_subdomain_stays(self) -> None:
        self.assertEqual(contact_hits("mail us: sales@mail.shmjjx.com", {"shmjjx.com"}, []), [])

    def test_own_phone_in_any_format_stays(self) -> None:
        own = ["021-68170260", "+86 183 0190 2739"]
        self.assertEqual(contact_hits("Tel: +86-021-68170260", set(), own), [])
        self.assertEqual(contact_hits("WhatsApp: 18301902739", set(), own), [])
        # A second number on the same line is not listed, so the line still counts.
        self.assertIn("phone", contact_hits("Tel: +86-021-68170260/58172498", set(), own))
        self.assertIn("phone", contact_hits("Tel: 0374-8323888", set(), own))


class FoundOwnContactTests(unittest.TestCase):
    def test_contacts_beside_own_domain_or_on_own_site(self) -> None:
        blocks = [
            {"doc_id": "DOC-1", "text": "Https://www.bl28.com E-mail:dgbailin@126.com\n其他客户 buyer@other.com"},
            {"doc_id": "WEB-1", "text": "Tel: +86 135 3288 4528 Email: amanda@bl28.com"},
            {"doc_id": "WEB-2", "text": "WhatsApp: +86 135 9999 0000"},
            {"doc_id": "WEB-3", "text": "WhatsApp: +86 135 9999 0000\nTested by the lab, contact lab@sgs.com"},
            {"doc_id": "DOC-2", "text": "代理商电话：0755-12345678"},
        ]
        found = guard_blocks.found_own_contacts(blocks, {"bl28.com"}, {"WEB-1"})
        self.assertIn("dgbailin@126.com", found)
        self.assertTrue(any(guard_blocks.phone_digits(c).endswith("32884528") for c in found))  # contact page
        self.assertTrue(any(guard_blocks.phone_digits(c).endswith("99990000") for c in found))  # on two pages
        self.assertNotIn("lab@sgs.com", found)  # once, on a news page
        self.assertNotIn("buyer@other.com", found)
        self.assertFalse(any(guard_blocks.phone_digits(c).endswith("12345678") for c in found))
        self.assertEqual(guard_blocks.found_own_contacts(blocks, set()), [])

    def test_local_number_without_area_code(self) -> None:
        self.assertEqual(contact_hits("Tel: 0374-8323888", set(), ["8323888"]), [])


class FooterTests(unittest.TestCase):
    def page(self, n: int, text: str, **extra) -> dict:
        return {"block_id": f"b{n}", "doc_id": "DOC-1", "kind": "text", "locator": f"page {n}", "text": text, **extra}

    def test_own_contact_footer_keeps_one_copy(self) -> None:
        footer = "E-mail:dgbailin@126.com"
        blocks = [self.page(n, f"正文 {n}\n{footer}\nPage {n}") for n in range(1, 6)]
        strip_repeated_lines(blocks, set(), ["dgbailin@126.com"])
        self.assertEqual(sum(footer in b["text"] for b in blocks), 1)

    def test_other_footer_still_removed_everywhere(self) -> None:
        footer = "www.example.com"
        blocks = [self.page(n, f"正文 {n}\n{footer}") for n in range(1, 6)]
        strip_repeated_lines(blocks, set(), ["dgbailin@126.com"])
        self.assertEqual(sum(footer in b["text"] for b in blocks), 0)

    def test_scanned_pages_fold_only_own_contact(self) -> None:
        footer, site = "E-mail:dgbailin@126.com", "www.example.com"
        blocks = [self.page(n, f"正文 {n}\n{footer}\n{site}", ocr=True, reader="mineru") for n in range(1, 6)]
        strip_repeated_lines(blocks, set(), ["dgbailin@126.com"])
        self.assertEqual(sum(footer in b["text"] for b in blocks), 1)
        self.assertEqual(sum(site in b["text"] for b in blocks), 5)


class TableRowTests(unittest.TestCase):
    def row(self, text: str, **extra) -> dict:
        return {"block_id": "r1", "doc_id": "DOC-1", "kind": "row", "group": "表 2", "text": text,
                "cells": {"description": text}, **extra}

    def test_faq_row_is_not_a_quotation(self) -> None:
        block = self.row("透明管和绿管有什么区别？ / 绿色玻璃属于电子玻璃，当然产品成本也高。", quote_table=False)
        hard, _, _ = scan_block(block, None, None, set(), [], set(), None,
                                is_quotation_row(block, None))
        self.assertEqual(hard, [])

    def test_quotation_row_keeps_strict_rules(self) -> None:
        block = self.row("Fleece jacket / 成本 12元", quote_table=True)
        hard, _, _ = scan_block(block, None, None, set(), [], set(), None, is_quotation_row(block, None))
        self.assertIn("cost_word", hard)

    def test_old_runs_use_the_sheet_report(self) -> None:
        lookup = {"by_item": {"src-1": {"报价"}}, "item_of": {"DOC-1": "src-1"}}
        self.assertTrue(is_quotation_row(self.row("x", sheet_name="报价"), lookup))
        self.assertFalse(is_quotation_row(self.row("x", sheet_name="干簧管"), lookup))
        self.assertTrue(is_quotation_row(self.row("x", sheet_name="干簧管"), None))


class CustomerNameTests(unittest.TestCase):
    def test_table_labels_are_not_names(self) -> None:
        for term in ("工作原理是什么？", "有哪些分类？", "尺寸、负载", "tooling", "labels"):
            self.assertTrue(table_label(term), term)
        for term in ("Hioki", "ERAVANT", "Kir Guo", "谷威贸易"):
            self.assertFalse(table_label(term), term)


if __name__ == "__main__":
    unittest.main()
