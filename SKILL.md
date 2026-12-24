---
name: 古籍电子化流水线
description: 把「古籍全文抓取整理 → 古籍 OCR 讹字后校 → 中文出版级校对 → token 可逆压缩」四个技能串成一条可复现的古籍电子化流水线（classics-pipeline）。当用户要求「把一部古籍从原始文本/维基文库做成可交付电子文本」「跑一遍完整古籍整理流程」「串起四个技能」时使用；产出逐阶段留档文件、pipeline_report.json 与可视化 report.html。
agent_created: true
---

# 古籍电子化流水线（classics-pipeline）

**只做编排，不重复造轮子**：按固定顺序调用四个独立技能的脚本，每一步产物落盘留档，最后汇总成一份机器可读报告 + 一份可视化 HTML 报告。

```
取源(fetch) → 清理(clean) → 归正(normalize,可选) → OCR 讹字后校(ocr) → 出版级校对(proofread) → 质量体检(audit) → token 压缩(compress)
```

## 何时用

- 手里有一部古籍的原始 txt（维基文库/殆知阁/OCR 结果），想一次跑完清理、改字、校对、体检、压缩
- 想用一条命令从维基文库抓取并整理全书：`--wikisource-prefix`
- 要一份可复核的「每个阶段改了什么、留下什么」的流水线报告
- 不要用于：只需要单个环节（那就直接用对应技能）；需要人工断句/标点推断（本流水线不做）

## 依赖的四个技能（需在同一技能目录下）

| 阶段 | 技能目录 | 调用脚本 | 作用 |
|---|---|---|---|
| 取源 | `classics-fulltext-fetch` | `scripts/fetch_wikisource.py` | 维基文库按前缀抓取（可选，本地输入则跳过） |
| 清理 | `classics-fulltext-fetch` | `scripts/clean_text.py` | 剥 frontmatter、去标签、还原转义、折叠空行 |
| 归正 | `classics-fulltext-fetch` | `scripts/normalize_text.py` | 繁简 + 异体归正（保护「乾」）；需 opencc + zhconv |
| OCR 后校 | `classics-ocr-proofread` | `scripts/rule_engine.py` | 20 条规则扫描；fix 自动改，review/flag 只标 |
| 出版校对 | `cjk-proofread` | `scripts/proofread.py` | 220 条现代出版规范规则；可选出修订稿 |
| 体检 | `classics-fulltext-fetch` | `scripts/audit_text.py` | 异常字符统计与 PASS/WARN/FAIL 判定 |
| 压缩 | `cjk-token-saver` | `scripts/saver.py` | 高频短语可逆替换 + 逐字节还原校验 |

目录定位顺序：`--skills-dir` > 环境变量 `CLASSICS_SKILLS_DIR` > `~/.workbuddy/skills`。

## 核心工作流

```bash
# 1) 本地文本，跑默认链路（OCR fix 开、校对只报告不改、不归正）
python scripts/pipeline.py run --input 原始文本.txt --out out/书名/

# 2) 四库本：开 siku profile + 归正
python scripts/pipeline.py run --input 四库本.txt --out out/ --profile siku --normalize

# 3) 想连校对的可自动修订一起应用（默认关闭，改前请复核 diff）
python scripts/pipeline.py run --input 稿子.txt --out out/ --fix-proofread

# 4) 从维基文库抓取后直接跑完全程
python scripts/pipeline.py run --wikisource-prefix '三命通會 (四庫全書本)/卷' --out out/ --profile siku --normalize

# 5) 只看已有输出目录的摘要
python scripts/pipeline.py inspect --out out/书名/
```

### 开关

| 参数 | 默认 | 说明 |
|---|---|---|
| `--input FILE` | — | 本地原始文本（UTF-8）；与 `--wikisource-prefix` 二选一 |
| `--wikisource-prefix PREFIX` | — | 先调 `fetch_wikisource.py --mode html` 抓取、按 manifest 拼接为 `00_source.txt` |
| `--out DIR` | 必填 | 输出目录，所有中间与最终产物都落在这里 |
| `--profile default\|siku` | `default` | 传给 OCR 后校：`siku` 才启用异体归正（26 字表） |
| `--normalize` | 关 | 执行繁简+异体归正；缺 opencc/zhconv 时该阶段自动 `skipped`，不影响后续 |
| `--no-fix-ocr` | — | OCR 只扫描不改字 |
| `--fix-proofread` | 关 | 应用出版校对的可确定性修订（只改 `fixable` 项） |
| `--no-html` | — | 不生成 `report.html` |
| `--skills-dir PATH` | — | 指定四个技能所在目录 |

## 产物目录

```
out/
  00_source.txt          维基抓取拼接稿（仅 --wikisource-prefix 时）
  00_raw/                维基逐页原始文件 + manifest.json
  01_clean.txt/.json     清理稿 + 清理统计
  02_normalized.txt/.json 归正稿 + 替换统计（仅 --normalize）
  03_ocr_scan.json       OCR 扫描报告（全部命中）
  03_ocr_fixed.txt/.json OCR 修订稿 + 改动记录（有 fix 命中时）
  04_proofread.json      出版校对报告
  04_proofread_fixed.txt 校对修订稿（仅 --fix-proofread）
  05_audit.json          质量体检报告
  06_compressed.txt      可逆压缩稿（喂 LLM 用）
  06_restored.txt        还原稿（与最终正文逐字节一致）
  06_saver.json          压缩统计
  pipeline_report.json   汇总（schema classics-pipeline/1）
  report.html            可视化报告（流程卡片 + KPI + 命中明细 + 阶段明细）
```

## 判定口径（verdict）

- `FAIL`：任一阶段 failed，或压缩还原不一致，或体检 verdict = FAIL
- `WARN`：体检 WARN，或 OCR 有 review/flag 待人工，或校对仍有 error 级问题未修（`--fix-proofread` 后按 `error_after_fix` 计算）
- `PASS`：以上都没有
- 进程退出码：FAIL → 1，其余 → 0（适合接 CI）

## 关键不变量（违反即返工）

- **宁可漏报，不可误报**：OCR 的 review/flag 与校对的异形词/直引号/行首标点/语病一律不自动改；`--fix-proofread` 也只改 `fixable` 项。
- **「乾」受保护**：归正、OCR、压缩三处都保护「乾」；归正阶段校验 `qian_protected == qian_restored`。
- **缺字不补**：`?`/`??`/`□`/拉丁残留只标不改（flag）。
- **压缩只承诺字符省幅**：`char_ratio` 是字符比，不是 token 比；token 收益须用目标模型 tokenizer 复核；推理任务慎用压缩稿。
- **逐字节还原**：压缩阶段一定跑 decompress 并与最终正文比对字节，不一致判失败。
- **四库本必须 `--profile siku`**：`default` 不做异体归正；非四库本不要开 `siku`。
- **点校本标点有著作权**：抓取与整理不等于可以整篇移植现代点校本标点。
- **不替代人工终审**：流水线给的是确定性改字、提示与体检，最终仍须人看 diff 与待核项。

## 自检

```bash
python scripts/self_check.py                       # 默认 ~/.workbuddy/skills
python scripts/self_check.py --skills-dir ./skills  # CI 里指向克隆下来的四个技能
```

覆盖 51–52 项：技能发现、默认链路、产物齐全、OCR fix 生效、保护字、`--fix-proofread`、`--no-fix-ocr`、`--normalize`（有依赖 ok / 无依赖优雅跳过）、`inspect`、错误路径。

## 实测示例

《五行大义》（80,362 字，维基通行本）：清理折叠空行 1 处 → 归正 5 处（徳→德，乾 108 处保护一致）→ OCR fix 2 处（甲巳→甲己）→ 校对 3 条 info 异形词 → 体检 PASS → 压缩 3.79% 且无损 → 总结论 PASS。可视化见 `docs/index.html`。
