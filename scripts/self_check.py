#!/usr/bin/env python3
"""classics-pipeline 自检：找齐四个技能、跑通流水线、验证各开关与产物。

用法：
    python scripts/self_check.py [--skills-dir PATH]
不传 --skills-dir 时读环境变量 CLASSICS_SKILLS_DIR，默认 ~/.workbuddy/skills。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import pipeline as pl  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "sample_raw.txt"
PASS = 0
FAIL = 0


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS  %s%s" % (name, ("  " + detail) if detail else ""))
    else:
        FAIL += 1
        print("FAIL  %s%s" % (name, ("  " + detail) if detail else ""))


def run(args: list[str], skills_dir: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["CLASSICS_SKILLS_DIR"] = str(skills_dir)
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "pipeline.py")] + args,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=600)


def load(out: Path) -> dict:
    return json.loads((out / "pipeline_report.json").read_text(encoding="utf-8"))


def stage(rep: dict, sid: str) -> dict:
    for s in rep["stages"]:
        if s["id"] == sid:
            return s
    return {}


def main() -> int:
    _utf8_stdio()
    ap = argparse.ArgumentParser(description="classics-pipeline 自检")
    ap.add_argument("--skills-dir", help="四个技能所在目录")
    args = ap.parse_args()

    # ---- 1. 技能发现与预检 ----
    try:
        skills_dir = pl.resolve_skills_dir(args.skills_dir)
    except SystemExit as exc:
        check("定位技能目录", False, str(exc))
        return 1
    check("定位技能目录", skills_dir.is_dir(), str(skills_dir))
    missing = []
    for key in ("clean", "normalize", "audit", "ocr", "proofread", "saver"):
        try:
            pl.tool_path(skills_dir, key)
        except SystemExit:
            missing.append(pl.TOOLS[key][0])
    check("四个技能的 6 个被调脚本齐全", not missing, ", ".join(missing) or "ok")

    has_opencc = True
    try:
        import opencc  # noqa: F401
        import zhconv  # noqa: F401
    except ImportError:
        has_opencc = False

    base = Path(tempfile.mkdtemp(prefix="classics-pipeline-selfcheck-"))
    out1 = base / "run_default"
    out2 = base / "run_fix"
    out3 = base / "run_nofix"
    out4 = base / "run_normalize"

    # ---- 2. 默认跑（本地输入，OCR fix 开，校对 fix 关）----
    res = run(["run", "--input", str(FIXTURE), "--out", str(out1)], skills_dir)
    check("默认跑退出码 0", res.returncode == 0, res.stderr.decode("utf-8", "replace")[-200:])
    rep = load(out1) if (out1 / "pipeline_report.json").is_file() else {}
    check("报告 schema 正确", rep.get("schema") == "classics-pipeline/1", str(rep.get("schema")))
    check("报告 verdict = WARN（有 error 级校对问题未修）", rep.get("verdict") == "WARN", str(rep.get("verdict")))
    sm = rep.get("summary", {})
    check("阶段数 6（取源/清理/OCR/校对/体检/压缩）", sm.get("stages") == 6, str(sm.get("stages")))
    check("本地输入时取源阶段 skipped", stage(rep, "fetch").get("status") == "skipped")
    check("清理阶段 ok", stage(rep, "clean").get("status") == "ok")
    check("OCR 阶段 ok 且 fix 3 条", stage(rep, "ocr").get("status") == "ok" and sm.get("ocr", {}).get("fix") == 3,
          str(sm.get("ocr")))
    check("OCR profile 默认 default", sm.get("ocr", {}).get("profile") == "default")
    check("校对阶段命中 3 条（error 2 / info 1）",
          sm.get("proofread", {}).get("total") == 3 and sm.get("proofread", {}).get("error") == 2
          and sm.get("proofread", {}).get("info") == 1, str(sm.get("proofread")))
    check("体检 PASS", sm.get("audit_verdict") == "PASS", str(sm.get("audit_verdict")))
    check("压缩无损", sm.get("compress", {}).get("lossless") is True)
    check("压缩省幅 > 0", sm.get("compress", {}).get("char_ratio_pct", 0) > 0,
          "%s%%" % sm.get("compress", {}).get("char_ratio_pct"))

    # ---- 3. 产物齐全 ----
    for name in ("01_clean.txt", "01_clean.json", "03_ocr_scan.json", "03_ocr_fixed.txt",
                 "03_ocr_fix.json", "04_proofread.json", "05_audit.json",
                 "06_compressed.txt", "06_restored.txt", "06_saver.json",
                 "pipeline_report.json", "report.html"):
        check("产物存在 %s" % name, (out1 / name).is_file())
    check("默认不生成校对修订稿", not (out1 / "04_proofread_fixed.txt").exists())
    check("默认不跑归正（无 02_normalized.txt）", not (out1 / "02_normalized.txt").exists())

    # ---- 4. 内容断言 ----
    final_text = (out1 / "06_restored.txt").read_text(encoding="utf-8")
    check("OCR fix 生效：乂云→又云", "又云" in final_text and "乂云" not in final_text)
    check("OCR fix 生效：甲巳→甲己", "甲己合土" in final_text)
    check("OCR fix 生效：㫑→助", "助也" in final_text and "㫑" not in final_text)
    check("保护字「乾」未被动", final_text.count("乾") == 2, "乾=%d" % final_text.count("乾"))
    check("校对未自动改：「光采」保留", "光采" in final_text)
    check("校对未自动改：半角逗号保留", "甲乙,丙丁" in final_text)
    check("还原稿与最终正文逐字节一致",
          (out1 / "06_restored.txt").read_bytes() == (out1 / "03_ocr_fixed.txt").read_bytes())
    html_text = (out1 / "report.html").read_text(encoding="utf-8")
    check("HTML 报告含结论与流程", "古籍电子化流水线报告" in html_text and "WARN" in html_text
          and "classics-ocr-proofread" in html_text)

    # ---- 5. --fix-proofread：校对自动修订 -> PASS ----
    res = run(["run", "--input", str(FIXTURE), "--out", str(out2), "--fix-proofread"], skills_dir)
    rep2 = load(out2) if (out2 / "pipeline_report.json").is_file() else {}
    check("--fix-proofread 退出码 0", res.returncode == 0)
    check("--fix-proofread 后 verdict = PASS", rep2.get("verdict") == "PASS", str(rep2.get("verdict")))
    check("error_after_fix = 0", rep2.get("summary", {}).get("proofread", {}).get("error_after_fix") == 0)
    t2 = (out2 / "06_restored.txt").read_text(encoding="utf-8")
    check("校对 fix：甲乙,丙丁 → 甲乙，丙丁", "甲乙，丙丁" in t2 and "甲乙,丙丁" not in t2)
    check("校对 fix：截止目前 → 截至目前", "截至目前" in t2 and "截止目前" not in t2)
    check("校对 fix 后「光采」仍保留（info 不代改）", "光采" in t2)

    # ---- 6. --no-fix-ocr：只扫描不改字 ----
    res = run(["run", "--input", str(FIXTURE), "--out", str(out3), "--no-fix-ocr"], skills_dir)
    rep3 = load(out3) if (out3 / "pipeline_report.json").is_file() else {}
    t3 = (out3 / "06_restored.txt").read_text(encoding="utf-8") if (out3 / "06_restored.txt").is_file() else ""
    check("--no-fix-ocr 不生成修订稿", not (out3 / "03_ocr_fixed.txt").exists())
    check("--no-fix-ocr 原文讹字保留", "乂云" in t3 and "㫑" in t3)
    check("--no-fix-ocr 仍报告 fix 命中数", rep3.get("summary", {}).get("ocr", {}).get("fix") == 3)

    # ---- 7. --normalize：有依赖则 ok，无依赖则优雅跳过 ----
    res = run(["run", "--input", str(FIXTURE), "--out", str(out4), "--normalize"], skills_dir)
    rep4 = load(out4) if (out4 / "pipeline_report.json").is_file() else {}
    ns = stage(rep4, "normalize")
    if has_opencc:
        check("--normalize 阶段 ok", ns.get("status") == "ok", str(ns.get("status")))
        check("归正保护「乾」计数一致", ns.get("metrics", {}).get("qian_preserved") is True)
        check("生成 02_normalized.txt", (out4 / "02_normalized.txt").is_file())
    else:
        check("缺 opencc 时 --normalize 优雅跳过", ns.get("status") == "skipped"
              and any("opencc" in n for n in ns.get("notes", [])), str(ns.get("status")))
        check("跳过归正后流水线仍跑完", rep4.get("verdict") in ("PASS", "WARN"))

    # ---- 8. inspect 子命令 ----
    res = run(["inspect", "--out", str(out1)], skills_dir)
    check("inspect 退出码 0", res.returncode == 0)
    try:
        info = json.loads(res.stdout.decode("utf-8"))
        ok_inspect = info.get("verdict") == "WARN" and "summary" in info
    except ValueError:
        ok_inspect = False
    check("inspect 输出 verdict 与 summary", ok_inspect)

    # ---- 9. 错误路径 ----
    try:
        pl.resolve_skills_dir(str(base / "no-such-dir"))
        ok_missing = False
    except SystemExit:
        ok_missing = True
    check("--skills-dir 不存在时明确报错", ok_missing)
    res = run(["run", "--out", str(base / "no-input")], skills_dir)
    check("既无 --input 也无 --wikisource-prefix 时报错",
          res.returncode != 0 and ("--input" in res.stderr.decode("utf-8", "replace")
                                   or "--input" in res.stdout.decode("utf-8", "replace")))

    shutil.rmtree(base, ignore_errors=True)

    print("\n结果：%d 通过 / %d 失败" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
