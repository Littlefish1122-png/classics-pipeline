# classics-pipeline · 古籍电子化流水线

[![ci](https://github.com/Littlefish1122-png/classics-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/Littlefish1122-png/classics-pipeline/actions/workflows/ci.yml)

把四个独立技能串成一条**可复现、可复核**的古籍电子化流水线：

```
取源 → 清理 → 繁简/异体归正(可选) → 古籍 OCR 讹字后校 → 中文出版级校对 → 质量体检 → token 可逆压缩
```

它本身不写规则：每一步都调用对应技能里的脚本（subprocess），把所有中间产物落盘，最后汇总为 `pipeline_report.json`（schema `classics-pipeline/1`）和一份可视化 `report.html`。

## 它串起的四个技能

| 阶段 | 技能 | 做什么 |
|---|---|---|
| 取源 | [classics-fulltext-fetch](https://github.com/Littlefish1122-png/classics-fulltext-fetch) | 维基文库按前缀抓取（可选） |
| 清理 / 归正 / 体检 | 同上 | 去标签、归一、`乾` 保护、异常字符体检 |
| OCR 后校 | [classics-ocr-proofread](https://github.com/Littlefish1122-png/classics-ocr-proofread) | 20 条规则：fix 自动改 / review 待核 / flag 只标 |
| 出版校对 | [cjk-proofread](https://github.com/Littlefish1122-png/cjk-proofread) | 220 条现代出版规范规则 |
| 压缩 | [cjk-token-saver](https://github.com/Littlefish1122-png/cjk-token-saver) | 高频短语可逆替换 + 逐字节还原校验 |

## 快速开始

前提：四个技能已安装在同一个目录（默认 `~/.workbuddy/skills`，或 `--skills-dir` / `CLASSICS_SKILLS_DIR` 指定）。

```bash
# 本地文本，默认链路
python scripts/pipeline.py run --input 原始.txt --out out/书名/

# 四库本：siku profile + 归正（归正需 pip install opencc-python-reimplemented zhconv）
python scripts/pipeline.py run --input 四库本.txt --out out/ --profile siku --normalize

# 连校对的可自动修订一起应用
python scripts/pipeline.py run --input 稿子.txt --out out/ --fix-proofread

# 从维基文库抓取后直接跑完全程
python scripts/pipeline.py run --wikisource-prefix '三命通會 (四庫全書本)/卷' --out out/ --profile siku --normalize

# 查看已有输出摘要
python scripts/pipeline.py inspect --out out/书名/
```

## 输出

```
00_source.txt / 00_raw/     维基抓取（仅 --wikisource-prefix）
01_clean.txt + .json        清理
02_normalized.txt + .json   归正（仅 --normalize）
03_ocr_scan.json             OCR 扫描
03_ocr_fixed.txt + .json     OCR 修订（有 fix 命中时）
04_proofread.json            出版校对
04_proofread_fixed.txt       校对修订（仅 --fix-proofread）
05_audit.json                质量体检
06_compressed.txt            压缩稿
06_restored.txt              还原稿（与最终正文逐字节一致）
06_saver.json                压缩统计
pipeline_report.json         汇总报告（schema classics-pipeline/1）
report.html                  可视化报告
```

## 判定口径

- `FAIL`：任一阶段失败 / 压缩还原不一致 / 体检 FAIL
- `WARN`：体检 WARN，或 OCR 有 review/flag，或校对仍有未修的 error（`--fix-proofread` 后看 `error_after_fix`）
- `PASS`：其余情况

退出码：`FAIL` → 1，其余 → 0。

## 设计原则

- **宁可漏报，不可误报**：review/flag、异形词、直引号、语病等一律不自动改。
- **确定性留痕**：每阶段的 JSON 报告都在输出目录；HTML 只读这些报告，不另算。
- **可降级**：归正缺 `opencc`/`zhconv` 时自动 `skipped`，原文继续往下走，不失败。
- **压缩必须逐字节可逆**：压缩后立刻 `decompress` 并比对字节，不一致判 FAIL。
- **不替代人工**：流水线给的是确定性改字、提示与体检，最终看 diff 和待核项。

## 自检

```bash
python scripts/self_check.py
python scripts/self_check.py --skills-dir .ci-skills   # CI 用
```

## 实测

《五行大义》（80,362 字）：清理折叠空行 1 处 → 归正 5 处（`徳→德`，`乾` 108 处保护一致）→ OCR fix 2 处（`甲巳→甲己`）→ 校对 3 条 info 异形词 → 体检 PASS → 压缩 3.79% 且无损 → 结论 **PASS**。报告见 `docs/index.html`（由本次运行 `report.html` 直接生成）。

## 许可

MIT
