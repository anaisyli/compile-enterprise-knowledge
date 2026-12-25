# compile-enterprise-knowledge 更新记录

从 2026-12-25 开始记录。之前的改动只看 git 提交记录。

## 记录规则

- 每次改脚本、`SKILL.md` 或参考文档，都在本文件最上面加一条，和代码一起提交。
- 不升版本号，只按日期记。
- 每条写清楚：改了什么、为什么改、影响哪些脚本、怎么验证的、已有知识库要不要迁移。
- 只是计划、还没改的，放在“计划中”，改完再移到对应日期下。

## 计划中

### 建库校验与 dry-run 提速（2026-12-25 定）

| 顺序 | 位置 | 现在 | 改成 | 风险 |
|---|---|---|---|---|
| 1 | `scripts/build_progress.py` `package_input_digests` | 每次整份重读初筛包里约 1.5 万个原件算 SHA-256（`run_pipeline`、`verify_kb`、`publish_vault --dry-run` 各读一遍） | 按“大小 + 修改时间”缓存指纹，没变就复用，变了才重读；缓存放本机运行目录 | 内容改了但大小和时间都没变时会漏掉，极少见 |
| 2 | `scripts/verify_kb.py` 约 410–411 行 | 每份文档都全扫 2.2 万个块 | 先按 `doc_id` 分组 | 几乎没有 |
| 3 | `scripts/verify_kb.py` 约 365 / 413 行 | 同一份原文读两次 | 逐份读一次、用完即丢 | 几乎没有 |
| 4 | `scripts/verify_kb.py` `page_picture_errors` | 每次打开已发布 PDF/PPT 数页数 | 按原件 SHA-256 缓存页数，缓存由 verify 自己维护 | 很小 |

不做：不改读 `extract-status.json` 里的页数（会让“漏图也能过”的问题回来）；不放松任何检查。

验证：改前改后各跑一次计时；错误清单和 dry-run 预览（新增数、撤下数）必须一模一样；再用一个小库回归。

迁移：已有知识库不用迁移，第一次运行会建好缓存。

## 2026-12-24

只补记当天提交，详情见 git。

| 提交 | 内容 |
|---|---|
| `5817e16` | `verify_kb.py`：`build_stage=sources_only` 时跳过旧整理页检查，避免把 99 篇旧《原文摘录》页报成错误 |
| `10c738d` | research：`plan.md` 保留之前的轮次，`context.json` 只写一次 |
| `d549b75` | research：页面和发布回执不一致时，也只刷新自己那一行和那一块 |
| `7b2430c` | research：按来源出状态、复查旧页、概览行与覆盖块、给 kb-governance 的看板摘要 |
| `8d60baa` | 文档：外部调研补充指南和运营规划流程 |
| `54e5c1c` | 官网：报告没抓到的 URL 前缀数和 `thin_after_browser` |
| `d0b8819` | research / 初筛：支持 import-plan、排除项、摘录提醒、自动建运营文件夹 |
| `dbcd91e` | 初筛：`scan_tree` 遍历时统一用 Windows 长路径前缀 |
| `8c7ed19` | 官网：非英文 URL 转码，图片下载出错不再中断 |
| `96a825e` | 状态：在体检和摘要里显示官网抓取失败、需要浏览器、页数上限截断 |
| `3c4c9ef` | 词典：`kb_dictionary apply` 和 `light_mode finalize` 拦住大批噪声词一键通过 |
