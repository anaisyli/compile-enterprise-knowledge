# compile-enterprise-knowledge 更新记录

从 2026-12-25 开始记录。之前的改动只看 git 提交记录。

## 记录规则

- 每次改脚本、`SKILL.md` 或参考文档，都在本文件最上面加一条，和代码一起提交。
- 不升版本号，只按日期记。
- 每条写清楚：改了什么、为什么改、影响哪些脚本、怎么验证的、已有知识库要不要迁移。
- 只是计划、还没改的，放在“计划中”，改完再移到对应日期下。
- 每条加一行“落地层级”，三选一：
  - `硬门禁`：脚本会拦，漏做就过不了 `kb_next.py` / `verify_kb.py` / `publish_vault.py`；
  - `自动提醒`：不拦，但台账、`kb-summary.json` 或看板能看到；
  - `仅软规范`：只写在 `SKILL.md` 或参考文档里，靠执行 Agent 自觉。
  复查“改了没落地”时，先扫 `仅软规范` 的条目。
- 这个 Skill 要服务 400 多个命名、目录、官网各不相同的客户库。新规则不能只按眼前几个库的文件名写；名字只当线索，判断尽量看已提取的内容；手头的库只当考题，先只提醒、验证准确率后再升门禁。

## 计划中

方案全文：`D:\Obsidian\AI-Memory\30_Projects\compile-enterprise-knowledge_落地缺口修复方案.md`。

- 相似资料与证书提醒在 20 个左右不同的库上试准后，再决定是否升为门禁。
- `screen-rules.json` 的 `auto_ocr_image_hints` / `ocr_image_hints` 与 `routing.FACT_IMAGE` 三份词表不一致；暂不合并（合并会让更多库被强制看图），等“看图片本身”的拼图跑过几个库再定。

## 2026-12-31

### 按 antigravity 审核补 ADR-0010 的三处小漏洞

- 改了什么：
  - `scripts/guard_blocks.py`：`found_own_contacts()` 不再把官网任意页面上的联系方式都算作自家的，只采纳三种：联系我们或关于我们页面上的（看网址或标题）；出现在 2 个以上官网页面上的（页眉、页脚）；和自家域名写在同一行的。新闻、案例页面上只提过一次的检测机构或代理商联系方式，不再算作自家的。
  - `scripts/guard_blocks.py`：`own_phone()` 改为按两边较短的位数比对末尾（至少 7 位）。`own_contacts` 里写了不带区号的 7 位座机，正文里带区号的写法也能对上。
  - `scripts/guard_blocks.py`：输出新增 `stale_review_ids`，列出 `keep_blocks`、`drop_blocks` 里这次运行已经找不到的块编号，避免重跑旧库时审核结论悄悄失效。
  - `scripts/governance_state.py`：内部决策页的“删掉可疑段”同时写进 `drop_reasons`（用决策备注；没写备注时，写“内部决策页 <事项号> 删段”）。
- 落地层级：`自动提醒`（`stale_review_ids` 只列出不拦）。
- 影响文件：`scripts/guard_blocks.py`、`scripts/governance_state.py`、`tests/test_adr0010_removal_rules.py`。
- 怎么验证的：`tests/test_adr0010_removal_rules.py` 补了只出现一次的第三方联系方式、两页重复的联系方式、不带区号的座机三个用例，共 19 项通过；回归 `test_governance_state` 和两项流程测试，共 54 项通过。
- 迁移：无，重跑库时生效。

### 内容删除规则按 ADR-0010 修订：少误删，自家联系方式保留

起因：核查 22 个已建库的 blocks.jsonl，一共删了 5,889 段，其中大量是误删。例如 “2026 European”、公式里的 `$`、“2 元器件”、4CIF 分辨率被当成价格或贸易条款；FAQ 表头和普通词被学成客户名；FAQ 表被套用了报价单的规则；客户自家的页脚邮箱、电话也被一律删掉。方案全文：`D:\Obsidian\AI-Memory\20_Decisions\ADR-0010_知识库内容删除规则修订.md`。

- 改了什么（`scripts/guard_blocks.py`，除特别注明外）：
  - 价格：币种后面要求是整词，`(?![a-z])`；成对、带公式符号的 `$…$`（`MATH_SPAN`）不算钱。
  - `bare_cost` 从全局规则移到表格规则里，只在报价类表格中检查。`order_number` 要后面跟着编号才算。
  - 付款条款只删具体约定（比例、金额、定金、账期、`balance before shipment`、`N% against B/L`）；只列出接受哪些付款方式的话保留。
  - 贸易条款只删和地点绑在一起的写法（`FOB Ningbo`、`Price term: EXW SHENZHEN`、`FOB 宁波`、`| FOB | Ningbo |`）；列出可选条款的话保留。缩写要是整词：4CIF、DCIF、16 CFR、`CIF分辨率` 不再命中。CIP、CPT、FCA 和常见技术缩写撞车，不再检查。
  - 客户名：只有两种来源直接删：一是排除掉的往来邮件里学到的，二是报价单“客户”列里的。其余从表格、文件名学到的词改为保留并标 ⚠（`unverified_name`，`why: possible_customer`），列进待判断清单。问句、带顿号的词、单个小写英文词不再学进来（`table_label()`）。`guard-terms.json` 新增 `confirmed`。
  - 表格规则（`ROW_PATTERNS`）只用在报价类表格：报价单（表头有价格、数量、MOQ 等列）或有款号、面料列的产品表。只有问答两列的 FAQ 表不再套用。`scripts/extract_blocks.py` 给表格行加上 `quote_table`；旧的构建结果没有这个字段，就改看 `sheet-report.json` 的 `quotation_sheets`；两样都没有时，仍按严格规则处理。
  - 联系方式：`contact_hits()` 邮箱也比对 `own_contacts`，并认子域名；电话先归一成数字（去掉 +86、空格、短横线和区号前的 0），再比对后 8 位。一行里有多个号码时，每个都要是自家的才放行。新增 `found_own_contacts()`：自家官网页面上的电话和邮箱，以及和自家域名写在同一行的电话和邮箱，自动算作自家联系方式，结果写进 `guard-terms.json` 的 `own_contacts`。
  - 页脚：`strip_repeated_lines()` 遇到自家联系方式的重复页脚行，每份文件留第一处；扫描件（mineru、reducto）的页脚也照此折叠。其他重复页脚仍全部删掉。
  - 人工删除记原因：`review-decisions.json` 新增 `drop_reasons`（块编号 → 原因），`drop_blocks` 仍是编号列表，旧格式不受影响。删掉的块带上 `review_reason`。`scripts/d_review.py` 写 `approve_after_drop` 时必须写 `reason`，会记进 `drop_reasons`。
  - `scripts/governance.py`：《内容清理记录》新增“按谁删”表（按规则自动删 / 人工或模型判断删 / 其中写了原因的）。人工删除那一行写出原因，没写原因的注“没写原因”。
  - `scripts/verify_kb.py`：和守卫用同一套规则（`MATH_SPAN`、`contact_hits`、`own_contacts` 合并、只查 `confirmed` 客户名、表格规则只查报价类表格）。
- 落地层级：`硬门禁`（`verify_kb.py` 按新规则拦截），客户名改为 `自动提醒`（⚠ 和待判断清单）。
- 影响文件：`scripts/guard_blocks.py`、`scripts/extract_blocks.py`、`scripts/verify_kb.py`、`scripts/d_review.py`、`scripts/governance.py`、`SKILL.md`、`tests/test_adr0010_removal_rules.py`。
- 怎么验证的：
  - 新增 `tests/test_adr0010_removal_rules.py`，共 18 项，用 22 个库里找到的误删原句当考题。
  - 相关的 20 个测试文件共 349 项，全部通过。
  - 22 个库只读对比：把每个库 70_构建状态里的输入复制出来，旧规则、新规则各跑一遍，不改动任何库。删除从 5,850 段降到 2,809 段。抽查放回来的内容，没看到单客报价、具体付款比例；新规则多删的只有 1 处“50% 定金 + 发货前付清”，属于该删。对比时没有往来邮件的文字，所以从邮件学到的客户名没算进去，实际删除会略多一点。
- 迁移：已有的库要重跑 `guard_blocks.py` 之后的步骤才会生效。先重跑受影响最大的 5 个库：P-017 聊城山联、P-016 威斯特、P-021 百灵电子、P-018 思禄克、P-013 赛孚电子。重跑后，在待判断清单里确认被标 ⚠ 的客户名。

### 补齐 `test_run_lock.py` 只读脚本白名单（`doc_similarity.py`）

- 改了什么：将纯只读预览脚本 `doc_similarity.py` 加入 `tests/test_run_lock.py` 的 `excluded` 白名单，修复 `test_every_run_folder_script_takes_the_lock` 误报。
- 落地层级：`硬门禁`（测试基线修复）。
- 影响文件：`tests/test_run_lock.py`。
- 怎么验证的：运行 `python -m unittest tests.test_run_lock -v`，9/9 通过。
- 迁移：无。

## 2026-12-30

### 按 antigravity 审核补 MinerU 读单张图片的三处漏洞

- 改了什么：
  - `scripts/kb_next.py`：极速版（`express_mode` 或 `page_check.skip`）不做看图核对，单张图片在极速版里不交给 MinerU，仍由 AI 看图读（带 ⚠）。
  - `scripts/mineru_ocr.py` / `scripts/extract_blocks.py`：MinerU 读的单张图片单元带 `single_picture`，发布时和 AI 读图一样标 ⚠（没有文字层可对照）。
  - `scripts/mineru_ocr.py`：透明底的 webp / png 转 PNG 时铺白底，不再变黑底；计划里读文件大小走长路径。
  - `scripts/page_check.py`：MinerU 读的单张图片放到样例门槛之前进看图核对（单张图片就是它自己的样例），不会因为“该类型还没确认”被跳过。
- 落地层级：`硬门禁`（看图核对没做完仍由 `verify_kb.py` 拦），极速版为 `自动提醒`（⚠ 标记）。
- 影响文件：`scripts/kb_next.py`、`scripts/mineru_ocr.py`、`scripts/extract_blocks.py`、`scripts/page_check.py`、`tests/test_mineru_pictures.py`。
- 怎么验证的：`tests/test_mineru_pictures.py` 新增 2 项（MinerU 读的证书图进 `todo.jsonl`、AI 读的图不重复进；透明底转白底），共 5 项通过；回归 `test_page_check`、`test_kb_next`、`test_extraction_quality`、`test_image_versions`。极速版分支只读了代码，没有单独的测试。
- 迁移：无。
### 单张图片（证书、报告、参数截图）改为 MinerU 先读、AI 再复核

起因：单张图片原来只能由 AI 看图转写（或付费 Reducto），`mineru_ocr.py` 只接 PDF / PPT / Word。AI 单独转写看不清的小字时可能写出猜测值（P-014），也没有第二份读法可对照。MinerU 接口本身支持 jpg / png。

- 改了什么：
  - `scripts/samples.py`：单张图片可选的读法加上 `mineru`。
  - `scripts/kb_next.py`：阶段 1 计划页写明单张图片“MinerU 先读，AI 再对照原图复核”（Token 不可用时写 AI 看图）；`apply-plan` 在 Token 可用时把待识别单张图片写成 `文件:<id> = mineru` 并列入 MinerU 批准范围（计划里已对 `ai`/`reducto` 单独指定的保留原选择）；`missing_ocr()` 把批准给 MinerU 的单张图片算作待 MinerU，`missing_ai_read()` 不再同时要求它们走 `ai_read.py`。
  - `scripts/mineru_ocr.py`：候选里加入批准给 MinerU 的单张图片；png / jpg / jpeg 原样上传，webp 等先转 PNG 副本（原图不动）；结果按 `page 1 ocr` 写进 `mineru-units/<id>.json`，带原图哈希。
  - `scripts/page_check.py`：MinerU 读过的单张图片每张都进看图核对（不抽样），证书/报告类提示证号、主体、范围、日期、有效期逐字核对。
  - `scripts/ai_read.py`：按 MinerU 读的图片不再导出给 AI 转写，提示先跑 `mineru_ocr.py run`。
  - `SKILL.md`、`references/pipeline-contract.md`：写明新默认。
- 落地层级：`硬门禁`（证书图未读完仍由 `verify_kb.py` 拦；看图核对没做完仍由 `verify_kb.py` 拦）。
- 影响文件：`scripts/samples.py`、`scripts/kb_next.py`、`scripts/mineru_ocr.py`、`scripts/page_check.py`、`scripts/ai_read.py`、`SKILL.md`、`references/pipeline-contract.md`、`tests/test_mineru_pictures.py`。
- 怎么验证的：新增 `tests/test_mineru_pictures.py` 3 项（只送选了 MinerU 的图片；webp 转 PNG 副本、原图不动；批准给 MinerU 的证书图等 MinerU 而不是 `ai_read.py`，读完后不再待办）。实测上传 1 张 P-009 证书图（`2-能量管理体系认证证书…png`）到 MinerU，读出的注册号、信用代码、标准号、发证日期、有效期、签发人、批准号与库里已有的 AI 转写逐项一致（结果只放在临时目录，没写进库）。回归 `test_image_versions`、`test_page_check`、`test_samples_tables`、`test_kb_next`。`page_check.py` 新增的单张图片复核分支没有单独的测试，只回归了原有 27 项。
- 迁移：已建好的库不变；只有之后重新走阶段 1 确认的批次才会默认交给 MinerU。已有库要让 MinerU 补读某张图，在 `sample-decisions.json` 写 `文件:<id>` 为 `mineru`，并把它加进 `kb-config.json` 的 `mineru.approved_item_ids` / `approved_source_hashes`。
### 按 antigravity 审核意见修补相似资料、来源层检查和拼图

- 改了什么：
  - `scripts/doc_similarity.py`：数字改按连续数字段比（PDF 和 Excel 对 `0.76`、`1.14` 的拆法不同），P-007 `K1配置单` 的 PDF / XLSX 重新配上；Word / Excel 没有页数时，跨语言配对改用“数字个数接近”代替“页数接近”；缺 `docs.jsonl` / `blocks.jsonl` 时给出提示，不再裸报错。
  - `scripts/kb_status.py`：`sources_without_doc_id()` 用 Windows 长路径遍历，按 `utf-8-sig` 读（带 BOM 的合法来源页不再误报），读不了的文件按缺 `doc_id` 报出而不是静默跳过；`gather_guarded_values_on_pages()` 用长路径读，跨模块同名页都查。
  - `scripts/screen_sources.py`：拼图每库最多看 600 张、跳过 30 MB 以上的大图，`file_of()` 移进 `try`，删掉没用到的 `THUMB_SHADE_MAX`；简表和 `SKILL.md` 里“比例像一张纸”改为“底色偏浅、满是细小字迹”，和实际算法一致。
  - `CHANGELOG.md`：`test_doc_similarity.py` 是 9 项，不是 8 项。
- 没采纳的：
  - `similar_docs_reviewed` 加进 `build_progress.ROUTING_KEYS`：这组键只决定 `routes.json`，加进去会让每次标记相似组都触发阶段 2 重排；`similar_docs_reviewed` 不改去向，只影响 MAT，改 `kb-config.json` 后发布前的配置哈希检查本来就要求重跑。
  - 把新旧版的数字门槛从 0.90 降到 0.70：P-021、P-001 实测同系列不同款的数字重合在 0.44–0.83，降到 0.70 会把它们大量放回来。漏掉“改了一成以上数字的新版”是已知限制。
- 落地层级：不变（来源层缺 `doc_id` 仍是 `硬门禁`，其余 `自动提醒`）。
- 影响文件：`scripts/doc_similarity.py`、`scripts/kb_status.py`、`scripts/screen_sources.py`、`SKILL.md`、`CHANGELOG.md`、`tests/test_doc_similarity.py`、`tests/test_image_versions.py`。
- 怎么验证的：新增 BOM 来源页和同名页两项测试；回归 `test_doc_similarity`、`test_image_versions`、`test_monthly_audit`、`test_screen_sources`；只读重跑 P-007（3 组，含 K1 配置单）、P-021（25 组）、P-001（3 组）、P-016（1 组）。
- 迁移：无。
### 证书识别排除手册/FAQ；20 个库试跑后决定三项继续只提醒

起因：在 `D:\KB-Workspace` 下 20 个库（P-001、P-003、P-004、P-006–P-022 的最新运行目录）只读试跑 `doc_similarity.py`，证书识别误报 9 份，全是 Word/Markdown 知识手册或 FAQ（如 P-013 行业知识库 58 万字、P-022 `05_FAQ常见问题.docx`）：它们没有页数，原来的“≤6 页”挡不住。

- 改了什么：`scripts/doc_similarity.py` 证书识别只看 PDF 和图片，且正文不超过 8,000 字（实测最长的真证书约 7,000 字）。`tests/test_doc_similarity.py` 加 FAQ 和长手册两个反例。
- 试跑结果（20 个库）：
  - 证书：找到 17 份放在 `20_产品介绍` 的证书/专利（P-003 6、P-014 10、P-008 2），误报 0；对照 antigravity 人工清单约找回六成（P-003 8 份中 6、P-008 4 张中 2），剩下的多是读不出字或字太少的图。
  - 相似资料：13 个库 0 组；P-001 3、P-007 2、P-015 2、P-016 1、P-017 1、P-018 2、P-021 24 组。除 P-021 约 5 组同系列不同款外，其余都是真的副本、新旧版、中英文版或“合集包含单篇”。
- 决定：三项都继续 `自动提醒`，不升门禁。理由：
  1. 这几类问题不会让错的内容上线（证书放在产品页、两版画册都在），拦发布的代价比问题本身大；会让错内容上线的（证书图没转写、来源页缺 doc_id）已是门禁。
  2. 相似组里很多的正确结论是“都保留”（中英文版、总册与分册），升门禁等于让每个库都要逐组手工标记才能发布。
  3. 证书识别准但只找回约六成，升门禁也挡不住漏掉的那四成。
- 落地层级：`自动提醒`（不变）。
- 影响文件：`scripts/doc_similarity.py`、`tests/test_doc_similarity.py`。
- 迁移：无。
### 按内容找副本/新旧版和放错模块的证书；初筛给“像扫描页的图片”出拼图

起因：副本只在旧初筛包里按文件名认（`screen_sources.audit_embedded_packages`），主扫描只认 SHA-256 完全相同，P-021 `SW-2012…（1）.pdf`、P-007 四版画册、P-002 培训资料都同时入库；而文件名本身不可靠（P-021 `SW-1002水银开关 (2).pdf` 和 `SW-1002水银开关.pdf` 内容完全不同）。证书只按文件名/目录找，P-014 `微信图片_*.jpg`、P-008 hash 名证书图这类会漏，证书 PDF 也按目录落在 `20_产品介绍`。这个 Skill 要适配 400 多个命名各异的库，所以改成看内容。

- 改了什么：
  - 新增 `scripts/doc_similarity.py`：用已提取的 `docs.jsonl` / `blocks.jsonl`，给每份资料算正文片段指纹、型号集合、数字集合、页数。正文和数字都几乎相同 → 副本或同内容不同格式；正文过半相同且数字 ≥90% 相同 → 疑似新旧版（也可能是同系列不同款）；正文对不上但型号 ≥80%、数字 ≥70%、页数接近 → 疑似另一语言版；一份几乎全在另一份里 → 总册与分册。每边各有一个同模式不同的型号（SW-1001 / SW-2001、G3H / G3F）的不进组；同一公司的几张证书只在真副本时进组；官网页、未发布的资料不比；出现在 3% 以上资料里的片段当页眉页脚忽略。证书按内容认：≤6 页、至少 3 类信号（证书编号、有效期、发证、认证机构、标准号、专利号）且含证书编号/有效期/专利号之一。文件名只用于展示。可单独运行 `python scripts/doc_similarity.py --out <运行目录>` 只读预览。
  - `scripts/governance.py`：MAT 新增「内容相似、可能是副本或新旧版的资料」「读出来像证书、报告或专利，但不在公司概述的资料」两项；看过的相似组写进 `kb-config.json` 的 `similar_docs_reviewed` 后不再提醒。`scripts/render_kb.py` 传入该配置。
  - `scripts/screen_sources.py brief`：没被词表挑中的 A 类图片里（按目录轮流抽，最多 600 张，跳过 30 MB 以上的大图），缩到 512 px 灰度看“像不像一页印刷字”：底色大多浅、深色少、深色笔画几乎都很短（字母，而不是产品轮廓）。挑中的每个目录先取 4 张，拼成最多 5 张 4×4 拼图到 `02_初筛记录/初筛缩略图/`，简表列出序号与编号，要求 Agent 逐张看；`--no-thumbs` 可关。不看文件名，也不看长宽比（P-014 的证书是 1118×421 的长条拼图）。
  - `SKILL.md`、`references/pipeline-contract.md`：写明上面三项和 `similar_docs_reviewed`。
- 落地层级：三项都是 `自动提醒`（MAT 待处理计数会进看板“待关注”）；不拦发布。
- 影响文件：`scripts/doc_similarity.py`、`scripts/governance.py`、`scripts/render_kb.py`、`scripts/screen_sources.py`、`SKILL.md`、`references/pipeline-contract.md`、`tests/test_doc_similarity.py`。
- 怎么验证的：新增 `tests/test_doc_similarity.py` 9 项（名字无关的副本能找到；同名不同内容不进组；同模板不同型号不进组；同数字新措辞算新旧版；中英文版靠型号、数字、页数配对；官网页和未发布资料跳过；证书按内容识别且不把提到 ISO/SGS 的说明书当证书；同公司几张证书不算新旧版；印刷页、白底产品图、暗照片三种图各判一次）。只读试跑已有运行目录：
  - P-007：四版画册分两组找到（catalogue≈2026 手册、英文版画册(1)≈catalog），`K1参数表` 不进组。
  - P-016：2025 总册与不锈钢分册找到。
  - P-021（1,380 份）：24 组，含 `SW-2012…（1）`、`BL-QT-S-MT…-LZ` 两组副本和十几组中英文版；已知误报约 5 组（同系列不同款，如 AFM07 三款、KPPI/KSPI 一组）；`SW-1002 (2)` 正确地没有和 `SW-1002` 配对。
  - P-001：3 组（两组中英文说明书正确）；同模板不同尺寸的规格书不进组。
  - 证书：P-014 / P-003 / P-008 分别找到 9 / 6 / 2 份不在公司概述的证书或专利（P-008 两份是 hash 文件名的图片）；P-021 误报 0。
  - 图片：只读试跑初筛记录，证书/报告图认出 56 / 59（P-021 39/42、P-014 12/12、P-009 5/5）；非证书、非 CAD 图误挑 P-021 1/150、P-014 14/150、P-003 0/150。带尺寸文字的 CAD 图会被挑中，靠每目录 4 张的上限不让它占满拼图。第一版按长宽比和白底挑，挑出的几乎全是白底产品图，已弃用。
  - 回归 `test_governance_state`、`test_image_versions`、`test_layers`、`test_ledger_names`、`test_navigation`、`test_screen_sources`。
- 迁移：无需迁移；下次重跑时 MAT 里会多出这两项提醒，下次 `brief` 会多出拼图一节。
### `publish_vault.py` 支持 Windows 长路径与中断续跑

起因：P-018 发布到共享盘时，一张尺寸图目标路径达 269 字符超过 Windows 260 字符限制，导致 `shutil.copyfile` 报 `FileNotFoundError`。

- 改了什么：`scripts/publish_vault.py` 的 `normalized_hash`、`archive` 及文件复制路径统一使用 `kb_common.long_path()`；同时当目标位置已有文件但内容哈希与本次待写产物完全一致时（上次发布中途中断遗留）允许无缝续跑，内容不同仍严格拦截不覆盖。
- 落地层级：`硬门禁`（修复崩溃）。
- 影响文件：`scripts/publish_vault.py`。
- 怎么验证的：回归 `tests/test_layers.py`、`tests/test_rerun_safety.py` 全部通过，并直接在 P-018 共享盘长路径尺寸图上实测发布。
- 迁移：已有知识库无需迁移。

### 正式页仍含待确认数值上看板；来源层缺 `doc_id` 的手写稿拦在 `verify_kb.py`

起因：`flag-value` 登记的待确认数值（`writing-guards.json`）只有写文章链路会读，知识库自己的体检看不到。手写进 `02_源资料/10_净化原文` 的摘录没有 `doc_id`，`kb_index.py` 会静默跳过（P-009、P-001 各有一份，12-30 已归档）。

- 改了什么：
  - `scripts/kb_status.py`：新增 `gather_guarded_values_on_pages()`，按守卫的 `page` 找正式页、用 `guard_token` / `row_matches`（与 `check_article.py` 同一判断）数还显示在页上的待确认值，写进体检的“待关注”；找不到对应页的守卫跳过，不全库搜。新增 `sources_without_doc_id()`，来源层 `.md` 没有 frontmatter `doc_id` 的列为“需处理”。
  - `scripts/kb_summary.py`：`kb-summary.json` 新增 `guarded_values_on_pages`。
  - `scripts/verify_kb.py`：带 `--vault` 时，用同一函数检查知识库来源层，缺 `doc_id` 的记错误。
- 落地层级：待确认数值 `自动提醒`；缺 `doc_id` 手写稿 `硬门禁`（带 `--vault` 校验时）+ `自动提醒`（体检）。
- 影响文件：`scripts/kb_status.py`、`scripts/kb_summary.py`、`scripts/verify_kb.py`、`tests/test_image_versions.py`、`tests/test_monthly_audit.py`（夹具来源页补 `doc_id`，与真实库一致）。
- 怎么验证的：新增 2 项测试；12-30 只读扫描 `K:\知识库` 全部 22 个库的来源层（共 7,988 份），缺 `doc_id` 为 0，上线不会误拦。回归 `test_image_versions`、`test_monthly_audit`、`test_maintenance`、`test_navigation`、`test_kb_next`、`test_task5_guardrails`、`test_light_mode_stage_guard`。
- 迁移：无。

### 修复 `EMAIL` 正则误把射频频率参数（如 `50@DC-2.6GHz`）判成邮箱

起因：P-018 射频产品画册中的阻带衰减参数（`>40@2G-2.2GHz`、`≥50@DC-2.6GHz`、`≥55@690.5-715.5MHz`）被 `guard_blocks.EMAIL` 误判成外部电子邮箱，导致 `verify_kb.py` 报 `forbidden content (email)`。

- 改了什么：收紧 `scripts/guard_blocks.py` 的 `EMAIL` 正则，要求邮箱顶级域名必须为纯字母（`\.[A-Za-z]{2,}(?![A-Za-z0-9])`），不再把 `@数字.数字GHz/MHz` 误匹配为邮箱。
- 落地层级：`硬门禁`（减少误拦）。
- 影响文件：`scripts/guard_blocks.py`、`tests/test_light_mode_stage_guard.py`。
- 怎么验证的：新增 `test_email_regex_ignores_rf_frequency_specs` 单测并通过。
- 迁移：已有知识库无需迁移。

### 证书类图片未转写也拦在 `verify_kb.py`；官网“浏览器补读后仍很薄”上看板

起因：12-29 的阶段 2 门禁只在 `kb_next.py` 里。P-021（42 张）、P-014（3 张）在门禁之前已经发布，证书图一张没转写；`publish_vault.py` 只有配了 `stage_authorization.batch_id` 才查阶段，单靠 `kb_next` 拦不住所有路径。另外 `fetch_website.py` 记录的 `thin_after_browser`（浏览器补读后仍很薄的页）只在抓取报告里，看板看不到。

- 改了什么：
  - `scripts/routing.py`：新增 `unread_fact_images(routes, config, ocr_dir)`，判断 `fact_image` 挂起图是否还没有与原图哈希一致的转写；`no_ocr_items` / `excluded_items` / `drawing_items` 豁免；记录文件损坏按未读算。
  - `scripts/kb_next.py`：`missing_ai_read()` 改为调用上面的函数，逻辑不变。
  - `scripts/verify_kb.py`：同一函数，有未读证书图就记错误。`publish_vault.py` 无条件要求校验通过，所以没批次号的旧库也会被拦，不改 `publish_vault.py` 的阶段条件，避免误拦旧库增量发布。
  - `scripts/kb_status.py` / `scripts/kb_summary.py`：官网体检新增 `thin_after_browser` 计数，`kb-summary.json` 新增 `website_thin_after_browser`；满 3 页写进“官网抓取不全”提醒。
- 落地层级：证书图 `硬门禁`；官网薄页 `自动提醒`。
- 影响文件：`scripts/routing.py`、`scripts/kb_next.py`、`scripts/verify_kb.py`、`scripts/kb_status.py`、`scripts/kb_summary.py`、`tests/test_image_versions.py`。
- 怎么验证的：`tests/test_image_versions.py` 新增 2 项（`verify_kb` 与 `kb_next` 共用同一判断、哈希过期/损坏/豁免；薄页计数与提醒文字）；回归 `test_image_versions`、`test_kb_next`、`test_light_mode_stage_guard`、`test_monthly_audit`、`test_task5_guardrails`、`test_pipeline`。
- 迁移：已发布且有未转写证书图的库（P-021、P-014 等）下次 `verify_kb.py` 会报错，需 `ai_read.py export → 看图转写 → ai_read.py collect` 后重跑；确实不是证书的（如 P-018 `企业实景与证书/` 下 9 张厂房实景图）写进 `kb-config.json` 的 `no_ocr_items`。

### 轻量模式 `build_stage` 兼容与旧整理账本 `KeyError` 防护

起因：将轻量模式库（`curation.mode: light`）的 `build_stage` 误设为 `full` 时，`publish_vault.py` 此前对 `sources_only` 仍提示“正式上线前需设为 full”造成误导，`verify_kb.py` 在读取旧整理账本 `curation-used.json`/`curation-report.json` 时以裸下标访问易触发 `KeyError`，且 `build_progress.planned_outputs` 未把 `build_stage: light` 与 `sources_only` 同等排除旧整理层。

- 改了什么：
  - `scripts/kb_common.py`：`is_light_mode()` 同步识别 `build_stage == "light"`。
  - `scripts/build_progress.py`：`planned_outputs()` 在 `build_stage` 为 `sources_only` 或 `light` 时均排除旧整理层 `03_正式知识/10_客户知识/`。
  - `scripts/verify_kb.py`：当轻量库误设 `build_stage == "full"` 时输出明确提醒而非走老整理校验；所有旧 `curation-report.json` 与 `curation-used.json` 字段改为 `.get()` 安全读取，杜绝 `KeyError`。
  - `scripts/publish_vault.py`：轻量库不再在 `sources_only` 发布后误导提示“正式上线前需设为 full 并补写整理页”。
- 影响文件：`scripts/kb_common.py`、`scripts/build_progress.py`、`scripts/verify_kb.py`、`scripts/publish_vault.py`、`tests/test_light_mode_stage_guard.py`。
- 怎么验证的：新增 `tests/test_light_mode_stage_guard.py` 并回归 `tests/test_layers.py`、`tests/test_task5_guardrails.py` 全部通过。
- 迁移：已有知识库无需迁移。

## 2026-12-29

### 补齐证书/专利/检测报告独立图片阶段 2 门禁、可读台账与 `ce` 正则边界

起因：全库排查发现 `P-021 百灵电子` 的 42 张 `专利认证图片版/*.png` 虽已被正确标为 `fact_image: true` + `image_needs_review`，但阶段 2 `missing_ai_read` 未检查 `fact_image`，且 `MAT-001` 因 `show()` 回退成匿名编号 `资料编号 src-xxxx`，导致建库时被直接标成“风险保留”跳过发布；同时 `FACT_IMAGE` 正则未排除数字边界，导致 `P-001`/`P-018` 中含 `数字+ce+数字` 的随机哈希文件名误报为 CE 证书。

- 改了什么：
  - `scripts/routing.py`：`FACT_IMAGE` 正则边界从 `(?<![a-z])...(?![a-z])` 收紧为 `(?<![a-z0-9])...(?![a-z0-9])`，杜绝 MD5/UUID 随机哈希文件名误触发 `ce`。
  - `scripts/kb_next.py`：`missing_ai_read()` 纳入 `routes.json` 中尚未转写且未豁免（`no_ocr_items`/`excluded_items`）的 `fact_image` 证书/专利/检测报告图片，在阶段 2 显式拦截并引导跑 `ai_read.py export -> 看图转写 -> ai_read.py collect`（非文字展示图写 `no_ocr_items` 豁免）。
  - `scripts/governance.py`：`MAT` 的 `image_needs_review` 条目在 `show()` 匿名回退时改为展示可读目录与文件名，并对含 `fact_image` 的条目在标题与行首标出 `[证据图]` 及“须走 `ai_read.py` 双轨入库，勿直接标为风险保留”提示。
- 影响文件：`scripts/routing.py`、`scripts/kb_next.py`、`scripts/governance.py`、`tests/test_image_versions.py`。
- 怎么验证的：在 `tests/test_image_versions.py` 新增 3 项测试（哈希名 `ce` 不误报、阶段 2 拦未转写 `fact_image` 及豁免/转写后放行、`MAT` 可读文件名与 `[证据图]` 提示），并回归 `test_image_versions`、`test_kb_next`、`test_governance_state`。
- 迁移：已有老库不强制重跑；新库及已含 `fact_image: true` 挂起图的项目（如 `P-021`）重跑 `kb_next.py status` 时会自动在阶段 2 提示补齐 `ai_read.py` 转写。

### 修复内嵌旧初筛包复核把 `E-排除` 邮箱文件错误翻盘成 `A` 的 Bug

起因：P-018 抽查发现 499 份在旧邮箱初筛包 `02_初筛包` 中已判 `E-排除` 的垃圾邮件正文（密码过期提醒、LinkedIn 邀请、客户询价/PO）和交易附件（如 DHL 手册），在 `screen_sources.py` 复核内嵌旧包时被“客户主动目录”的 `default` 兜底规则翻盘改成了 `A` 并入库。

- 改了什么：修改 `scripts/screen_sources.py` 的 `audit_embedded_packages`——对旧初筛包已判 `E` 的条目，凡位于 `E-排除/无知识价值/`、`E-排除/交易往来/` 或邮件 `正文/` 下的一律保持 `E`（`legacy_excluded`）；其他旧 `E` 条目严禁通过 `default` 兜底规则自动翻盘成 `A`（仅非邮箱目录且明确命中 `deterministic_keep` 时转 `D` 交人工复核）。
- 影响文件：`scripts/screen_sources.py`、`tests/test_screen_sources.py`。
- 怎么验证的：新增 `test_audit_embedded_packages_never_promotes_legacy_e_emails_to_a` 并跑通 `tests/test_screen_sources.py` 全量测试。
- 迁移：含内嵌邮箱初筛包的老项目需重跑 `screen_sources.py` 复核（更新 `审计记录/embedded_overrides.json`）后增量发布。

## 2026-12-28

### 客户确认页补漏：替换匿名哈希标题、拦截内部审核备注、清洗空表格竖线

起因：P-018 导出客户确认页时，原有 `_clean_customer_facing_text` 只剥离了部分目录前缀，未处理系统脱敏哈希名（导致客户看到 `《报价单-9f25d8fe》`、`《b25832》`），且未拦截内部审核口吻（“禁止直接当成自有规格”）与 Markdown 连续空表格竖线 `| | | |`。

- 改了什么：
  - `scripts/governance_state.py`：扩展 `_INTERNAL_TITLE_PREFIX_RE`（补齐 `报价单`/`产品表`/`内部资料` 等），新增 `_ANON_HASH_BOOK_RE` 将脱敏哈希标题替换为真实原文件名 `sourceName`；新增 `_INTERNAL_AUDIT_NOTE_RE`，对命中内部审核指令的纯资料授权题自动改写为标准礼貌问法；`_clean_excerpt_text` 压平连续空单元格竖线并清理首尾孤立 `|`；新增 `_is_email_attachment_cus`，在 `review` 清单 B 与 `cus-export` 返回中对来自邮箱 `附件/` 的条目显式告警提醒内部排除。
  - `SKILL.md`：在阶段 4 提问收敛原则中明确邮箱抓取的零碎交易附件（单台测试报告、校准模板、买家招标表）默认内部排除、严禁批量进客户确认页。
  - 联动 `customer-confirmation-webpage/scripts/build_review_page.py`：在 `customer_checks` 严格门禁中新增对系统哈希编号、内部审核指令词及连续空表格竖线的报错拦截。
- 影响文件：`scripts/governance_state.py`、`tests/test_governance_state.py`（联动 `customer-confirmation-webpage` 的 `scripts/build_review_page.py`、`tests/test_review_gate.py`）。
- 怎么验证的：在两个仓库补充单元测试并跑通 `tests/test_governance_state.py` 及 `customer-confirmation-webpage` 全量测试。
- 迁移：已有知识库无需迁移，重新导出客户确认页即自动生效。

## 2026-12-25

### 初筛变更早拦、OCR 前轻量刷新分流、短页规格书走 MinerU

起因：P-018 初筛记录在 12-24 增量扫描后变了，但阶段 1 批准还是旧的。流水线和 dry-run 各跑了几十分钟才被门禁拦下。另外跑 OCR 前要先完整跑一遍流水线才能刷新 `routes.json`，很多 1–3 页规格书因封面大图被默认送进收费的 Reducto。

- 改了什么：
  - `scripts/build_progress.py`：新增 `unapproved_packages(config, packages)`，按 `drive_mappings` 把路径换成同一种写法后比对阶段 1 批准的 `stage_authorization.packages`；没有批准记录时不拦。新增 `stale_routes(build, scope, config)` 与 `STALE_ROUTES_HINT`。
  - `scripts/run_pipeline.py`：算完 `package_digests` 后立刻比对批准记录，对不上就报错退出（退出码 2），提示先跑 `kb_next.py plan` / `apply-plan`。新增 `--prepare-ocr`：只跑 `sample_gate`、`extract_package_text`、`extract_blocks`、`page_check.py plan`，刷新 `routes.json` 与 `page-triage.json` 后结束；不筛查、不渲染、不校验，校验报告照旧在开头删除，检查点不写 `build_id` / `validated_files`，所以不能据此发布。
  - `scripts/mineru_ocr.py`、`scripts/reducto_ocr.py`：`run` 开头检查 `routes.json`。文件不存在，或本批已批准（扣除 `excluded_items`）的文件缺失、`source_hash` 对不上，就停下并提示先跑 `run_pipeline.py --prepare-ocr`。
  - `scripts/kb_next.py`：阶段 2 提示改为推荐 `run_pipeline.py --prepare-ocr --images all`。`inspect_pdf_layout` 新增 `text_chars`、`native_text`（每个抽样页都有字、平均每页不少于 250 字）。`recommend_method`：非画册、不超过 3 页、非横版、有原生文字层的 PDF 默认走 MinerU，理由“短页规格书且有原生文字层，优先走 MinerU 免费额度”；画册、PPT、横版、扫描件仍走 Reducto，阶段 1 仍可手动改。
- 影响文件：上述 5 个脚本、`tests/test_batch_gates.py`。
- 风险：以后新项目里短页规格书的默认 OCR 去向会变；MinerU 读曲线图和复杂表格可能不如 Reducto。
- 怎么验证的：新增 `tests/test_batch_gates.py`（9 项：无批准记录不拦、指纹变化拦、盘符与 UNC 视为同一路径、`routes.json` 缺失或过期拦截、扣除排除项、短页规格书走 MinerU、画册/扫描件/长文档/横版仍走 Reducto、流水线开头 1 秒拦住未重批的初筛、`--prepare-ocr` 只跑到分级且不留校验通过态）。回归 `test_kb_next`、`test_pipeline`、`test_incremental_rebuild`、`test_input_digest_cache` 及引用 OCR 脚本的测试。
- 迁移：已有知识库不用迁移。已经在跑的 P-018 用的是运行目录副本，不受影响。

### 表名敏感词过滤、Unicode 路径回退与阶段 4 提醒

起因：P-018 暴露出两类可复发于其他客户的边界问题——Excel 工作表名含“价格依据”等敏感词会被拼进产品汇总表链接触发校验失败；部分含拉丁重音字母（如 `António`、`Geschäftsführer`、`İbrahim`）的文件在磁盘和清单间存在 NFC/NFD 编码差异导致找不到文件。同时补充阶段 4 集中改完再跑一次 `--from guard` 的操作提醒。

- 改了什么：
  - `scripts/render_kb.py`：`write_table_summary` 拼接汇总表维基链接时，若 `block['group']` 命中 `HARD_PATTERNS` 或 `ROW_PATTERNS` 则省略 `#分组` 锚点，避免把敏感表名带入汇总表。
  - `scripts/kb_common.py`：`asset_file` 与 `route_file` 新增 `_resolve_unicode_variant` 通用回退——纯 ASCII 与常规中文路径 NFC==NFD 直接零开销返回；仅在原路径不存在且存在 NFC/NFD 变体时尝试查找，有 `source_hash` 时必须 SHA-256 一致才采纳。
  - `SKILL.md`：在阶段 4 消化待办末尾补充“把本阶段要改的审核决定集中改完再统一跑一次，避免改一点跑一轮”。
- 影响文件：`scripts/render_kb.py`、`scripts/kb_common.py`、`SKILL.md`、`tests/test_render_and_unicode_paths.py`。
- 怎么验证的：新增 `tests/test_render_and_unicode_paths.py`（3 项：敏感表名过滤、NFC↔NFD 双向回退与错误哈希拦截），并回归 `tests/test_input_digest_cache.py` 与 `tests/test_samples_tables.py` 全部通过。
- 迁移：已有知识库无需迁移。

### 初筛排除规则补充（质检/供应商模板与包材检测报告）

起因：实测客户资料中存在 `mill cert`、供应商调查/模板请求表，以及缠绕膜/胶带/油墨/木托盘的 RoHS/REACH/SGS/重金属检测报告等非产品知识文件，需在确定性规则层直接排除。

- 改了什么：更新 `assets/screen-rules.json` 的 `batch_qc_or_ops`（新增 `mill cert`、`template for suppliers`、`supplier request`）与 `packaging_supplier_report`（补充缠绕膜、各类胶带、打包扣、木托盘、铜版纸/油墨及 `rohs`/`sgs`/重金属等关键词）。
- 影响文件：`assets/screen-rules.json`、`tests/test_screen_sources.py`（未改核心流程脚本）。
- 怎么验证的：运行 `tests/test_screen_sources.py`（16 项全部通过），确认上述样本按预期判 `E`，产品目录和 ISO 证书仍保留。
- 迁移：已有知识库无需迁移，仅对新初筛生效。

### 建库校验与 dry-run 提速

起因：P-018 思禄克（初筛 2.7 万条、发布 1441 份、2.2 万个块）每次 `verify_kb.py` 要 25–30 分钟，`publish_vault --dry-run` 跑 30 分钟后才被阶段门禁拦下。

| 项 | 脚本 | 改了什么 |
|---|---|---|
| 1 | `build_progress.py` | `package_input_digests(packages, cache_path=None, update_cache=False)`：按“大小 + 修改时间（纳秒）”缓存原件 SHA-256，没变就复用，变了才重读。缓存是运行目录下的 `04_知识库构建/input-digest-cache.json`，先写临时文件再改名；坏了或读不出来就当没有。不传 `cache_path` 时行为不变 |
| 1 | `run_pipeline.py`、`verify_kb.py` | 读写缓存（`update_cache=True`） |
| 1 | `publish_vault.py`、`kb_next.py`、`refresh_navigation.py` | 只读缓存，不回写；dry-run 仍是只读预览 |
| 2+3 | `verify_kb.py` | “正文一字不差”和“原文没漏”合并成一趟按文档的循环：块先按 `doc_id` 分组，每份原文只读一次，两项检查共用 |
| 4 | `verify_kb.py` `page_picture_errors` | 页数仍从原件数，按原件 `source_sha256` 缓存到 `04_知识库构建/page-count-cache.json`，没变就不再打开原件 |
| 5 | `publish_vault.py` | 阶段门禁（`kb_next detect_status`）挪到核对输入之前，没走完阶段就立刻报错，不再先重读原件 |

明确保留：所有检查的规则和报错文字不变；页数不读 `extract-status.json`；缓存不同步到知识库（`kb_state.py` 按白名单同步，不含这两个缓存文件）。

风险：原件内容改了、但大小和修改时间都没变时，第 1 项会漏掉，极少见。第 2+3 项合并后，报错的先后顺序可能和以前不同，内容不变。

验证：
- 新增 `tests/test_input_digest_cache.py`（5 项：结果和不用缓存一致、没变不重读、改了会重读、只读调用不写缓存、坏缓存被忽略）。
- 回归通过：`test_incremental_rebuild`、`test_kb_next`、`test_page_pictures`、`test_source_fidelity`、`test_run_lock`、`test_pipeline`、`test_rerun_safety`、`test_layers`、`test_navigation`、`test_maintenance`、`test_drawing_reviews`、`test_review_fixes`、`test_site_switch`、`test_samples_tables`、`test_task5_guardrails`，共 254 项。
- 还没做：在 P-018 上对比改前改后的计时和错误清单。

迁移：已有知识库不用迁移。改完后第一次跑 `run_pipeline.py` 或 `verify_kb.py` 会建缓存，这一次还是慢；之后的校验和 dry-run 才变快。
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

