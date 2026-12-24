#!/usr/bin/env python3
"""External research works on the vault alone, keeps to public knowledge, and survives publishing."""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import kb_lookup  # noqa: E402
import research  # noqa: E402
from kb_common import VAULT_LOCK, vault_lock  # noqa: E402
from test_extensions import Base, run  # noqa: E402

COVERAGE = """# 知识库覆盖与缺口

## 10_公司概述

| 小板块 | 原文 | 来源 | 状态 | 怎么补 |
| --- | ---: | ---: | --- | --- |
| 公司能力 | 5 段 | 1 份 | 薄弱 | 向客户要产能、员工、厂房面积 |

## 50_行业知识与洞察

| 小板块 | 原文 | 来源 | 状态 | 怎么补 |
| --- | ---: | ---: | --- | --- |
| 技术知识 | 0 段 | 0 份 | 缺 | 补技术资料 |
| 市场趋势 | 40 段 | 5 份 | 有 |  |

## 整理覆盖账本

| 主题 | 写进 | 未处理 |
| --- | ---: | ---: |
| 公司概况（`company`） | 3 | 1 |
"""


def source(sid: str, publisher_type: str = "standard", **extra) -> dict:
    return {"id": sid, "url": f"https://{sid.lower()}.example.org/seat", "title": f"Seat guide {sid}", "publisher": f"Body {sid}",
            "publisher_type": publisher_type, "fetched_at": "2026-11-20",
            "excerpts": ["PTFE seats resist most acids and alkalis.", "PTFE seats work from -20 °C to 180 °C."], **extra}


def answer(**page) -> dict:
    markdown = ("## 一句话说明\n\n- PTFE 阀座耐受大多数酸碱。{{ext:S1-1}}\n\n## 技术知识\n\n"
                "- PTFE 阀座的工作温度可到 180 °C。{{ext:S1-2}}{{ext:S2-2}}\n")
    return {"gap_key": "GAP-industry-技术知识", "status": "done", "searches": ["ptfe seat chemical resistance"],
            "sources": [source("S1"), source("S2", "association")],
            "page": {"title": "阀座材料的耐化学性", "module": "industry", "aliases": ["阀座材料耐化学性", "seat material chemical resistance"],
                     "markdown": markdown, **page}}


class ResearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.vault = Path(self.temp.name) / "P-002_测试"
        (self.vault / "01_工作台").mkdir(parents=True)
        coverage = self.vault / research.COVERAGE
        coverage.parent.mkdir(parents=True)
        coverage.write_text(COVERAGE, encoding="utf-8")
        config = self.vault / "05_数据与审核/70_构建状态/kb-config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"own_terms": ["YIFA", "一阀"], "own_domains": ["yifavalve.com"], "deny_terms": ["RivalCo"]}),
                          encoding="utf-8")
        self.rules = kb_lookup.load_rules(self.vault)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def answer_file(self, *answers: dict) -> None:
        path = self.vault / research.STATE / "answer-1.jsonl"
        path.write_text("".join(json.dumps(a, ensure_ascii=False) + "\n" for a in answers), encoding="utf-8")

    def planned(self) -> None:
        research.plan_from_gaps(self.vault, self.rules)
        research.approve(self.vault, self.rules, [], everything=True)

    def test_gaps_plan_keeps_public_knowledge_and_waits_for_a_tick(self) -> None:
        result = research.plan_from_gaps(self.vault, self.rules)
        self.assertEqual((result["public"], result["client_only"]), (1, 1))
        page = (self.vault / research.STATE / "plan.md").read_text(encoding="utf-8")
        self.assertIn("| GAP-industry-技术知识 | 缺口 | 50_行业知识与洞察 | 技术知识 | 缺 |", page)
        self.assertIn("| 10_公司概述 |  | 公司能力 | 薄弱 | 向客户要产能", page)
        self.assertNotIn("市场趋势", page)
        self.assertEqual(research.approve(self.vault, self.rules, [], False)["approved"], [])
        (self.vault / research.STATE / "plan.md").write_text(
            page.replace("| 技术知识（50_行业知识与洞察） |  |", "| 蝶阀阀座材料的耐化学性 | 是 |"), encoding="utf-8")
        self.assertEqual(research.approve(self.vault, self.rules, [], False)["approved"], ["GAP-industry-技术知识"])
        todo = research.todo_of(self.vault)
        self.assertEqual(todo[0]["question"], "蝶阀阀座材料的耐化学性")
        self.assertEqual(todo[0]["budget"], {"searches": 3, "pages": 5})
        self.assertIn("不查客户自己的事", (self.vault / research.STATE / "README.md").read_text(encoding="utf-8"))

    def test_light_mode_hints_are_read_and_ask_the_client_hints_skip_research(self) -> None:
        coverage = self.vault / research.COVERAGE
        coverage.write_text("""# 知识库覆盖与缺口

## 50_行业知识与洞察

| 小板块 | 正式页 | 原文索引 | 状态 | 说明 / 怎么补 |
| --- | --- | --- | --- | --- |
| 行业介绍 | 未写 | 0 段 | 缺 | 向客户要行业介绍资料，或另行调研后补 |
| 产业链 | 未写 | 0 段 | 缺 | 向客户确认上下游供应链中哪些环节自己做、哪些外协 |
| 专业术语 | 未写 | 0 段 | 缺 | 从产品、工艺与行业资料里整理常用术语 |
| 市场趋势 | 未写 | 0 段 | 缺 | 看新品画册，或向客户确认今年主推 |
""", encoding="utf-8")
        result = research.plan_from_gaps(self.vault, self.rules)
        plan = json.loads((self.vault / research.STATE / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual([i["section"] for i in plan["items"]], ["行业介绍", "专业术语"])
        self.assertEqual([c["section"] for c in plan["client_only"]], ["产业链", "市场趋势"])
        self.assertEqual(result["client_only"], 2)
        page = (self.vault / research.STATE / "plan.md").read_text(encoding="utf-8")
        self.assertIn("| 产业链 | 缺 | 向客户确认上下游", page)

    def imported(self, **extra) -> dict:
        data = {"schema": "research-import.v1", "origin": "topics", "batch": "2026-05-13", "summary": ["话题库 120 个标题合成 2 题"],
                "items": [{"key": "TOP-abc", "question": "PTFE 阀座的耐化学性", "section": "阀座", "aliases": ["ptfe seat"],
                           "covered_topics": ["Why PTFE seats"]},
                          {"key": "TOP-def", "question": "工厂有哪些证书 certifications", "section": "证书"}],
                "out_of_scope": [{"text": "真空镀膜", "source": "总表第 10 行"}],
                "exclusions": {"domains": ["www.rival-blog.com", "yifavalve.com"], "names": ["RivalTwo"]}, **extra}
        return research.import_plan(self.vault, self.rules, data)

    def test_import_plan_merges_with_gaps_and_keeps_competitors_out_of_kb_config(self) -> None:
        research.plan_from_gaps(self.vault, self.rules)
        result = self.imported()
        self.assertEqual((result["imported"], result["client_only"]), (1, 1))
        page = (self.vault / research.STATE / "plan.md").read_text(encoding="utf-8")
        self.assertIn("| GAP-industry-技术知识 | 缺口 |", page)
        self.assertIn("| TOP-abc | 话题库 | 50_行业知识与洞察 | 阀座 | 新题 | PTFE 阀座的耐化学性 |  |", page)
        self.assertIn("话题库 120 个标题合成 2 题", page)
        self.assertIn("| 真空镀膜 | 总表第 10 行 |", page)
        # Re-planning gaps keeps the imported items; re-importing keeps the gap items.
        research.plan_from_gaps(self.vault, self.rules)
        self.assertIn("TOP-abc", (self.vault / research.STATE / "plan.md").read_text(encoding="utf-8"))
        exclusions = json.loads((self.vault / research.EXCLUSIONS).read_text(encoding="utf-8"))
        self.assertEqual(exclusions["domains"], ["rival-blog.com"])  # the client's own site is never a competitor
        config = json.loads((self.vault / "05_数据与审核/70_构建状态/kb-config.json").read_text(encoding="utf-8"))
        self.assertEqual(config["deny_terms"], ["RivalCo"])
        # The tick, the origin and the aliases travel to the to-do list; a competitor site is refused as a source.
        page = (self.vault / research.STATE / "plan.md").read_text(encoding="utf-8")
        (self.vault / research.STATE / "plan.md").write_text(page.replace("| PTFE 阀座的耐化学性 |  |", "| PTFE 阀座的耐化学性 | 是 |"),
                                                             encoding="utf-8")
        self.assertEqual(research.approve(self.vault, self.rules, [], False)["approved"], ["TOP-abc"])
        todo = research.todo_of(self.vault)[0]
        self.assertEqual((todo["origin"], todo["aliases"], todo["batch"]), ("topics", ["ptfe seat"], "2026-05-13"))
        rules = research.with_exclusions(self.vault, kb_lookup.load_rules(self.vault))
        bad = answer(); bad["gap_key"] = "TOP-abc"; bad["sources"][0]["url"] = "https://blog.rival-blog.com/seat"
        errors = research.check_answer(bad, todo, rules)
        self.assertTrue(any("research-exclusions" in e for e in errors))
        self.assertIn("RivalTwo", rules["_deny"])
        self.assertEqual(self.imported()["already"], 1)

    def test_short_excerpts_and_a_single_source_are_flagged_not_refused(self) -> None:
        good = answer()
        self.assertTrue(any("摘录太短" in n for n in research.soft_warnings(good, self.rules)))
        long = "PTFE seats resist most acids and alkalis across the usual process range, and the seat material is chosen " \
               "by the medium, the temperature and the cycle count, as the guide explains in its selection section."
        for s in good["sources"]:
            s["excerpts"] = [long, long + " 180 °C"]
        self.assertEqual(research.soft_warnings(good, self.rules), [])
        good["sources"] = good["sources"][:1]
        self.assertTrue(any("非百科来源" in n for n in research.soft_warnings(good, self.rules)))
        self.planned()
        self.answer_file(answer())
        result = research.collect(self.vault, self.rules)
        self.assertEqual(len(result["done"]), 1)
        self.assertIn("GAP-industry-技术知识", result["warnings"])
        page = (self.vault / result["done"][0]["page"]).read_text(encoding="utf-8")
        self.assertIn("check_notes", page)
        self.assertIn("每段抄完整的一段话", (self.vault / research.STATE / "README.md").read_text(encoding="utf-8"))

    def test_status_pages_board_and_coverage_block_after_collect(self) -> None:
        overview = self.vault / "01_工作台/00_知识库总览.md"
        overview.parent.mkdir(parents=True, exist_ok=True)
        overview.write_text("# 知识库总览\n\n## 写文章用\n\n- 写作目录：[[写作目录]]\n", encoding="utf-8")
        self.planned()
        self.answer_file(answer())
        result = research.collect(self.vault, self.rules)
        self.assertEqual(result["status_pages"].get("01_工作台/00_知识库总览.md"), "已更新")
        self.assertIn("- 外部公共知识：1 页（按缺口 1）", overview.read_text(encoding="utf-8"))
        coverage = (self.vault / research.COVERAGE).read_text(encoding="utf-8")
        self.assertIn(research.BLOCK_START, coverage)
        self.assertIn("| 50_行业知识与洞察 | 技术知识 | [[外部-阀座材料的耐化学性]] | 按缺口 | 待抽检 |", coverage)
        self.assertIn("| 技术知识 | 0 段 | 0 份 | 缺 |", coverage)  # the client's own state is not changed
        research.refresh_status_pages(self.vault)  # idempotent: one block, not two
        self.assertEqual((self.vault / research.COVERAGE).read_text(encoding="utf-8").count(research.BLOCK_START), 1)
        # Re-planning from gaps still reads the coverage table, block or not.
        self.assertEqual(research.plan_from_gaps(self.vault, self.rules)["public"], 0)
        ext = research.status(self.vault, self.rules)
        self.assertEqual((ext["by_origin"], ext["concentrated"]), ({"gaps": 1}, 0))
        self.assertEqual(len(ext["recheck"]), 1)  # the fixture's excerpts are one-liners
        board = research.board(self.vault, [])
        self.assertEqual(board["stage"], "待抽检")
        ops = Path(self.temp.name) / "SEO-Runs/测试/03_运营策划/原件/2026-05-13"
        ops.mkdir(parents=True)
        (ops / "话题库.xlsx").write_bytes(b"x")
        research.mark(self.vault, "外部-阀座材料的耐化学性", "有效")
        board = research.board(self.vault, [ops.parents[1]])
        self.assertEqual((board["stage"], board["ops_latest"], board["ops_files"]), ("可以做·话题库", "2026-05-13", 1))

    def test_a_hand_edited_overview_keeps_its_edits_and_its_receipt_hash(self) -> None:
        overview = self.vault / "01_工作台/00_知识库总览.md"
        overview.parent.mkdir(parents=True, exist_ok=True)
        overview.write_text("# 总览\n\n人写的一段\n\n- 写作目录\n- 外部公共知识：旧\n", encoding="utf-8")
        receipt = self.vault / "05_数据与审核/50_运行记录/compile-enterprise-knowledge-receipt.json"
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text(json.dumps({"files": {"01_工作台/00_知识库总览.md": "0" * 64}}), encoding="utf-8")
        result = research.refresh_status_pages(self.vault)
        self.assertIn("收据没改", result["01_工作台/00_知识库总览.md"])
        text = overview.read_text(encoding="utf-8")
        self.assertIn("人写的一段", text)
        self.assertNotIn("外部公共知识：旧", text)
        self.assertEqual(json.loads(receipt.read_text(encoding="utf-8"))["files"]["01_工作台/00_知识库总览.md"], "0" * 64)

    def test_a_second_round_keeps_the_first_round_listed_and_todo_is_slim(self) -> None:
        self.imported()
        self.imported(round=2, rounds=2, items=[{"key": "TOP-r2", "question": "阀门扭矩的计算方法", "section": "扭矩"}])
        keys = [i["gap_key"] for i in json.loads((self.vault / research.STATE / "plan.json").read_text(encoding="utf-8"))["items"]]
        self.assertIn("TOP-abc", keys)
        self.assertIn("TOP-r2", keys)
        self.imported(round=2, rounds=2, items=[{"key": "TOP-r2b", "question": "阀门扭矩的选型余量", "section": "扭矩"}])
        keys = [i["gap_key"] for i in json.loads((self.vault / research.STATE / "plan.json").read_text(encoding="utf-8"))["items"]]
        self.assertEqual(sorted(k for k in keys if k.startswith("TOP-")), ["TOP-abc", "TOP-r2b"])  # round 2 replaced, round 1 kept
        research.approve(self.vault, self.rules, [], everything=True)
        self.assertNotIn("context", research.todo_of(self.vault)[0])
        self.assertTrue((self.vault / research.STATE / "context.json").is_file())

    def test_import_plan_refuses_bad_keys(self) -> None:
        result = self.imported(items=[{"key": "GAP-x", "question": "q"}])
        self.assertIn("failed", result)
        self.assertFalse((self.vault / research.STATE / "plan.json").exists())

    def test_outline_gaps_are_sorted_capped_and_reused(self) -> None:
        result = research.plan_from_outline(self.vault, self.rules, [
            "What certifications does the factory hold", "PTFE seat chemical resistance", "Valve torque basics",
            "Flange standards explained"], "How to choose")
        self.assertEqual(result["client_only"], ["What certifications does the factory hold"])
        self.assertEqual([t["section"] for t in result["todo"]], ["PTFE seat chemical resistance", "Valve torque basics"])
        self.assertEqual(result["over_budget"], ["Flange standards explained"])
        again = research.plan_from_outline(self.vault, self.rules, ["PTFE seat chemical resistance"], None)
        self.assertEqual(again["already"][0]["status"], "todo")

    def test_a_good_answer_becomes_evidence_and_a_page_writers_can_take(self) -> None:
        self.planned()
        self.answer_file(answer())
        result = research.collect(self.vault, self.rules)
        self.assertEqual(result["failed"], {})
        page = self.vault / result["done"][0]["page"]
        self.assertEqual(page.parent.name, "50_行业知识与洞察")
        text = page.read_text(encoding="utf-8")
        self.assertIn('status: "待抽检"', text)
        self.assertIn("#摘录 2|〔2〕]]", text)
        self.assertIn("https://s1.example.org/seat", text)
        evidence = list((self.vault / research.EVIDENCE).rglob("*.md"))
        self.assertEqual(len(evidence), 2)
        self.assertIn("## 摘录 2", evidence[0].read_text(encoding="utf-8"))
        self.assertEqual(research.state_of(self.vault)["gaps"]["GAP-industry-技术知识"]["status"], "done")
        self.assertEqual(research.todo_of(self.vault), [])
        self.assertIn("外部-阀座材料的耐化学性", (self.vault / kb_lookup.CATALOG).read_text(encoding="utf-8"))
        pack = kb_lookup.pack(self.vault, [], ["PTFE seat chemical resistance"], None, False, False)
        self.assertTrue(pack["gaps"][0]["reused"])
        self.assertIn("## 二、行业公共知识", pack["text"])
        self.assertEqual(research.status(self.vault)["to_spot_check"][0]["status"], "待抽检")
        research.mark(self.vault, page.stem, "有效")
        self.assertIn('status: "有效"', page.read_text(encoding="utf-8"))
        # The same outline section later is reused, not researched again.
        self.assertTrue(research.plan_from_outline(self.vault, self.rules, ["PTFE seat chemical resistance"], None)["reused"])
        # Invalidating the page updates state.json (so the gap can be researched again) and drops it from the index.
        research.mark(self.vault, page.stem, "已失效")
        self.assertEqual(research.state_of(self.vault)["gaps"]["GAP-industry-技术知识"]["status"], "invalidated")
        self.assertEqual(research.plan_from_gaps(self.vault, self.rules)["public"], 1)
        import kb_index
        self.assertEqual(kb_index.search(self.vault, "PTFE", 5, None, None, ["外部公共知识"]), [])

    def test_multi_number_lines_check_each_number_across_excerpts(self) -> None:
        self.planned()
        multi = answer(markdown="## 一句话说明\n\n- API 609 蝶阀 PTFE 阀座可到 180 °C。{{ext:S1-1}}{{ext:S1-2}}{{ext:S2-1}}{{ext:S2-2}}\n")
        multi["sources"] = [
            source("S1", excerpts=["API 609 covers butterfly valves.", "PTFE seats work up to 180 °C."]),
            source("S2", "association", excerpts=["Standard API 609 applies to industrial butterfly valves.", "Max PTFE temperature is 180 °C."]),
        ]
        self.answer_file(multi)
        self.assertEqual(research.collect(self.vault, self.rules)["failed"], {})

    def test_bad_answers_are_refused_with_reasons_and_kept_for_fixing(self) -> None:
        self.planned()
        one_source = answer(markdown="## 一句话说明\n\n- PTFE 阀座可到 180 °C。{{ext:S1-2}}\n")
        self.answer_file(one_source)
        errors = " ".join(research.collect(self.vault, self.rules)["failed"]["GAP-industry-技术知识"])
        self.assertIn("数字只有 1 个来源支撑", errors)
        self.assertTrue((self.vault / research.STATE / "answer-1.jsonl").is_file())
        bad = answer(markdown="## 一句话说明\n\n- YIFA 的阀座耐酸碱。{{ext:S1-1}}\n- 没有出处的一句。\n", aliases=["seat chemistry"])
        bad["sources"] = [source("S1", "manufacturer"), source("S2", excerpts=["RivalCo seats are best."]),
                          source("S3", url="https://www.yifavalve.com/x")]
        bad["searches"] = ["a", "b", "c", "d"]
        self.answer_file(bad)
        errors = " ".join(research.collect(self.vault, self.rules)["failed"]["GAP-industry-技术知识"])
        for reason in ("aliases 要同时有中文和英文", "超过上限 3 次", "manufacturer 类来源不能用", "竞品或第三方名称 rivalco", "客户自己的网站", "写到了客户自己", "没有标出处"):
            self.assertIn(reason, errors)
        self.assertFalse((self.vault / research.PAGES).exists())

    def test_a_lock_from_another_computer_is_honoured_until_it_is_stale(self) -> None:
        lock = self.vault / VAULT_LOCK
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(f"1\tother-host\t{datetime.now().isoformat(timespec='seconds')}\tpublish_vault.py\n", encoding="utf-8")
        self.assertFalse(vault_lock(self.vault, "research.py collect"))
        lock.write_text("1\tother-host\t2020-01-01T00:00:00\tpublish_vault.py\n", encoding="utf-8")
        self.assertTrue(vault_lock(self.vault, "research.py collect"))
        self.assertEqual(lock.read_text(encoding="utf-8").split("\t")[:2], [str(os.getpid()), socket.gethostname()])
        lock.unlink()


class PublishKeepsResearchTests(Base):
    def test_publishing_again_leaves_research_alone(self) -> None:
        self.clear_catalog_pending()
        self.edit_config(project_id="P-999")
        (self.text / "a1.json").write_text(json.dumps({"item_id": "a1", "units": [
            {"locator": "page 1", "text": "SHERPA SERIES\nNTX S-001 SHERPA JACKET"}]}), encoding="utf-8")
        self.assertEqual(self.pipeline().returncode, 0)
        args = ["--vault-root", str(self.root / "vaults"), "--project-id", "P-999", "--name", "测试", "--website",
                "https://example.com", "--owner", "运营", "--source-root", str(self.package), "--confirm"]
        self.assertEqual(run("kb_project.py", *args).returncode, 0)
        vault = self.root / "vaults" / "P-999_测试知识库"
        self.assertEqual(run("publish_vault.py", "--out", str(self.out), "--vault", str(vault)).returncode, 0)
        rules = kb_lookup.load_rules(vault)
        research.plan_from_outline(vault, rules, ["Fleece fabric care"], None)
        key = research.todo_of(vault)[0]["gap_key"]
        good = answer()
        good["gap_key"] = key
        (vault / research.STATE / "answer-1.jsonl").write_text(json.dumps(good, ensure_ascii=False) + "\n", encoding="utf-8")
        page = vault / research.collect(vault, rules)["done"][0]["page"]
        result = run("publish_vault.py", "--out", str(self.out), "--vault", str(vault))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(page.is_file())
        self.assertEqual(len(list((vault / research.EVIDENCE).rglob("*.md"))), 2)
        self.assertIn(page.stem, (vault / kb_lookup.CATALOG).read_text(encoding="utf-8"))
        self.assertIn("外部公共知识：1 页", (vault / "01_工作台/00_知识库总览.md").read_text(encoding="utf-8"))
        self.assertFalse((vault / VAULT_LOCK).exists())


if __name__ == "__main__":
    unittest.main()
