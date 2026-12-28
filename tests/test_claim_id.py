import json
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import claim_id  # noqa: E402
import progress_card  # noqa: E402


class ClaimIdTests(unittest.TestCase):
    def test_parallel_claims_never_repeat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "发号机"
            with ThreadPoolExecutor(16) as pool:
                got = list(pool.map(lambda _: claim_id.claim(root)[0], range(80)))
            self.assertEqual(len(set(got)), 80)
            self.assertEqual(len(list(root.glob("P-*.claim"))), 80)

    def test_card_is_reused_and_wanted_number_kept_when_free(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, record = Path(tmp) / "发号机", Path(tmp) / "SEO-Runs" / "示例科技" / "02_初筛记录"
            self.assertEqual(claim_id.seed(root, "P-011"), [f"P-{n:03d}" for n in range(1, 12)])
            first = claim_id.claim_for_project(root, record, company="示例科技", group="测试组", owner="优化师A", raw_dirs=["r"])
            self.assertEqual(first["project_id"], "P-012")
            self.assertFalse(first["reused"])
            again = claim_id.claim_for_project(root, record, company="示例科技")
            self.assertEqual((again["project_id"], again["reused"]), ("P-012", True))
            self.assertEqual(json.loads((record / "项目卡.json").read_text(encoding="utf-8"))["owner"], "优化师A")
            self.assertEqual(claim_id.claim(root, "P-050"), ("P-050", ""))
            pid, note = claim_id.claim(root, "P-003")
            self.assertEqual(pid, "P-051")
            self.assertIn("P-003", note)

    def test_wrong_archive_rejects_company_raw_and_id_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "claims"
            record = Path(tmp) / "project" / "02_初筛记录"
            claim_id.claim_for_project(root, record, company="甲", raw_dirs=["raw-a"])
            before = (record / claim_id.CARD_NAME).read_bytes()
            for company, raw, required in [("乙", "raw-a", ""), ("甲", "raw-b", ""), ("甲", "raw-a", "P-007")]:
                with self.subTest(company=company, raw=raw, required=required), self.assertRaises(claim_id.ClaimError):
                    claim_id.claim_for_project(root, record, company=company, raw_dirs=[raw], required_id=required)
            self.assertEqual((record / claim_id.CARD_NAME).read_bytes(), before)
            self.assertEqual(claim_id.taken_numbers(root), {1})

    def test_registration_from_existing_card_and_vault_checks_legacy_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record, claims, vaults = root / "record", root / "claims", root / "vaults"
            claim_id.write_card(record, "P-007", company="甲")
            got = claim_id.claim_for_project(claims, record, company="甲", required_id="P-007")
            self.assertTrue(got["reused"])
            self.assertEqual(claim_id.taken_numbers(claims), {7})
            (vaults / "P-009_乙知识库").mkdir(parents=True)
            with self.assertRaisesRegex(claim_id.ClaimError, "P-009"):
                claim_id.claim_for_project(claims, root / "other", company="丙", required_id="P-009", vault_root=vaults)
            self.assertEqual(claim_id.taken_numbers(claims), {7})
            claim_id.ensure_taken(claims, "P-009")
            got = claim_id.claim_for_project(claims, root / "other", company="乙", required_id="P-009", vault_root=vaults)
            self.assertTrue(got["adopted"])
            self.assertEqual(got["project_id"], "P-009")

    def test_concurrent_first_imports_share_one_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "claims"
            project = Path(tmp) / "project"
            gate = Path(tmp) / "start"
            # Delay card creation to force contenders into the old read-then-write gap.
            worker = """import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import claim_id
original = claim_id.write_card
def delayed(*args, **kwargs):
    time.sleep(0.35)
    return original(*args, **kwargs)
claim_id.write_card = delayed
while not Path(sys.argv[4]).exists(): time.sleep(0.01)
print(claim_id.claim_for_project(Path(sys.argv[2]), Path(sys.argv[3]), company="test")["project_id"])
"""
            processes = [subprocess.Popen([sys.executable, "-B", "-c", worker, str(SCRIPTS), str(root),
                                           str(project / name), str(gate)], stdout=subprocess.PIPE)
                         for name in ("02_初筛记录", "02_初筛包", "02_初筛记录")]
            gate.touch()
            ids = [proc.communicate(timeout=30)[0].strip() for proc in processes]
            self.assertEqual(ids, [b"P-001"] * 3)
            self.assertEqual(claim_id.taken_numbers(root), {1})
            self.assertEqual(len(list(project.rglob(claim_id.CARD_NAME))), 1)

    def test_kb_project_auto_claims_on_confirm_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, record, vaults = Path(tmp) / "发号机", Path(tmp) / "rec", Path(tmp) / "知识库"
            record.mkdir()
            base = [sys.executable, str(SCRIPTS / "kb_project.py"), "--vault-root", str(vaults), "--project-id", "auto",
                    "--claim-root", str(root), "--name", "甲公司", "--owner", "优化师A", "--source-root", str(record)]
            preview = subprocess.run(base, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(preview.returncode, 3, preview.stderr)
            self.assertFalse(root.exists())
            done = subprocess.run(base + ["--confirm"], capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertTrue((vaults / "P-001_甲公司知识库").is_dir())
            again = subprocess.run(base[:5] + ["P-009"] + base[6:] + ["--confirm"], capture_output=True, text=True, encoding="utf-8")
            self.assertNotEqual(again.returncode, 0)
            self.assertIn("P-001", again.stderr)

    def test_old_package_card_goes_beside_it_and_old_vault_keeps_its_number(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, claims = Path(tmp), Path(tmp) / "发号机"
            pkg = root / "SEO-Runs" / "丙公司" / "02_初筛包"
            (pkg / "审计记录").mkdir(parents=True)
            (pkg / "审计记录" / "package-manifest.json").write_text("{}", encoding="utf-8")
            vaults = root / "知识库" / "测试组"
            state = vaults / "P-003_丙公司知识库" / "05_数据与审核" / "70_构建状态"
            state.mkdir(parents=True)
            (state / "kb-config.json").write_text(json.dumps({"project_id": "P-003", "company": "丙公司"}), encoding="utf-8")
            (state / "run-info.json").write_text(json.dumps({"packages": [str(pkg)]}), encoding="utf-8")
            self.assertEqual(claim_id.card_home(pkg), pkg.parent)
            preview = claim_id.adopt_vaults(claims, vaults)
            self.assertEqual(preview[0]["action"], "将写项目卡")
            self.assertFalse((pkg.parent / "项目卡.json").exists())
            done = claim_id.adopt_vaults(claims, vaults, group="测试组", apply=True)
            self.assertEqual(done[0]["action"], "写项目卡")
            self.assertFalse((pkg / "项目卡.json").exists())  # the read-only package is untouched
            self.assertEqual(claim_id.read_card(pkg)["project_id"], "P-003")
            self.assertTrue((claims / "P-003.claim").is_file())
            # The new in-place record of the same project sees the card in its project folder
            record = pkg.parent / "02_初筛记录"
            record.mkdir()
            self.assertEqual(claim_id.claim_for_project(claims, record, company="丙公司")["project_id"], "P-003")
            # A record without any card, for a client whose vault exists, adopts that vault's number
            other = root / "SEO-Runs" / "丙公司二号" / "02_初筛记录"
            got = claim_id.claim_for_project(claims, other, company="丙公司", vault_root=vaults)
            self.assertEqual((got["project_id"], got["adopted"]), ("P-003", True))

    def test_single_build_progress_card_and_summary(self) -> None:
        import kb_summary
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            progress = root / "测试组" / "_进度"
            record = root / "SEO-Runs" / "甲" / "02_初筛记录"
            claim_id.claim_for_project(root / "发号机", record, company="甲公司", group="测试组", owner="优化师A",
                                       progress_root=str(progress))
            card = claim_id.read_card(record)
            path = progress_card.single_build_card(card, {"company": "甲公司"}, {"status": "建库中", "stage": "阶段2"})
            self.assertTrue(path and path.name.startswith("P-001__"))
            saved = progress_card.load_cards(progress)[0]
            self.assertEqual((saved["owner"], saved["group"], saved["source"]), ("优化师A", "测试组", "compile"))
            import os
            os.environ["KB_PROGRESS_BY"] = "batch-kb"
            try:
                self.assertIsNone(progress_card.single_build_card(card, {}, {"status": "x"}))
            finally:
                del os.environ["KB_PROGRESS_BY"]
            vault = root / "知识库" / "P-001_甲公司知识库"
            state = vault / "05_数据与审核" / "70_构建状态"
            state.mkdir(parents=True)
            (state / "kb-config.json").write_text(json.dumps({"project_id": "P-001", "company": "甲公司", "express_mode": True}), encoding="utf-8")
            (state / "run-info.json").write_text(json.dumps({"packages": [str(record)]}), encoding="utf-8")
            (state / "page-check").mkdir()
            (state / "page-check" / "todo.jsonl").write_text("{}\n{}\n", encoding="utf-8")
            data = kb_summary.write_summary(vault, {"links": {"broken": 2, "wiki_broken": 0}, "info": {}}, "🔴 需处理", ["断链"])
            self.assertEqual((data["mode"], data["unread_pages"], data["broken_links"], data["group"]), ("极速版", 2, 2, "测试组"))
            self.assertTrue((state / "kb-summary.json").is_file())

    def test_post_publish_status_without_token_probe(self) -> None:
        """publish_vault -> kb_status passes {"ok": False, "message": "未检查"} (no expiry); that used to
        raise KeyError, so kb-summary.json and the 已发布 progress card were never written."""
        import kb_status
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "P-001_甲公司知识库"
            (vault / "05_数据与审核" / "70_构建状态").mkdir(parents=True)
            vstate = kb_status.gather_vault(vault, "2026-12", token_info={"ok": False, "message": "未检查"})
            self.assertEqual((vstate["token"], vstate["token_days"]), ("未检查", None))
            self.assertEqual(kb_status.token_fields({"ok": True, "expiry": {"message": "剩 30 天", "days_remaining": 30}}),
                             ("剩 30 天", 30))

    def test_card_gets_default_progress_root_next_to_claim_machine(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            share = Path(tmp)
            record = share / "SEO-Runs" / "甲" / "02_初筛记录"
            claim_id.claim_for_project(share / "_发号机", record, company="甲", group="三组")
            self.assertEqual(claim_id.read_card(record)["progress_root"], str(share / "_进度" / "三组"))
            self.assertEqual(claim_id.default_progress_root("", "三组"), "")

    def test_ledger_stages_with_batch_suffix_count_as_closed(self) -> None:
        import kb_status
        header = ["CUS ID", "要问客户什么", "涉及", "当前阶段"]
        rows = {"1": ["1", "", "", "已关闭（批次 B-20261201-4）"], "2": ["2", "", "", "已发待答（批次 B-20261201-1）"],
                "3": ["3", "", "", "risk_retained"], "4": ["4", "", "", "风险保留"], "5": ["5", "", "", "系统已解决，待确认"],
                "6": ["6", "", "", "已答待核验（批次 B-20261201-1）"], "7": ["7", "", "", "已完成"],
                "8": ["8", "", "", "待汇总"]}
        self.assertEqual(
            kb_status.count_stages(header, rows),
            {"pending": 3, "resolved": 4, "system_solved": 1, "awaiting_reply": 1, "to_verify": 1, "unsent": 1, "draft": 1},
        )

    def test_screen_scan_auto_claims_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw, record = root / "原始资料" / "甲", root / "SEO-Runs" / "甲" / "02_初筛记录"
            raw.mkdir(parents=True)
            (raw / "公司介绍.txt").write_text("甲公司介绍 " * 20, encoding="utf-8")
            cmd = [sys.executable, str(SCRIPTS / "screen_sources.py"), "scan", "--source", str(raw), "--record", str(record),
                   "--project-id", "auto", "--company", "甲公司", "--claim-root", str(root / "发号机"),
                   "--progress-root", str(root / "_进度"), "--owner", "优化师A"]
            for _ in range(2):
                res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(json.loads((record / "初筛设置.json").read_text(encoding="utf-8"))["project_id"], "P-001")
            self.assertEqual(len(list((root / "发号机").glob("*.claim"))), 1)
            self.assertEqual(claim_id.read_card(record)["progress_root"], str(root / "_进度"))

    def test_progress_card_failure_only_warns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = progress_card.write_card(Path(tmp) / "_进度", "P-012", {"status": "建库中"})
            self.assertTrue(path and path.is_file())
            self.assertEqual(progress_card.load_cards(Path(tmp) / "_进度")[0]["status"], "建库中")
            blocker = Path(tmp) / "file"
            blocker.write_text("x", encoding="utf-8")
            self.assertIsNone(progress_card.write_card(blocker / "_进度", "P-012", {}))


if __name__ == "__main__":
    unittest.main()
