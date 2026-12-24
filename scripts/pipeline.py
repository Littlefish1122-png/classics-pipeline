#!/usr/bin/env python3
"""古籍电子化流水线：把四个技能串成「取源 -> 清理 -> 归正 -> OCR 后校 -> 出版校对 -> 体检 -> 压缩」一条链。

用法：
    python scripts/pipeline.py run --input 原始文本.txt --out 输出目录
    python scripts/pipeline.py run --wikisource-prefix '三命通會 (四庫全書本)/卷' --out out/
    python scripts/pipeline.py run --input 四庫本.txt --out out/ --profile siku --normalize
    python scripts/pipeline.py run --input 稿子.txt --out out/ --no-fix-ocr --fix-proofread

只编排、不重复造轮子：每一步都调用对应技能目录里的脚本（subprocess），
产物全部落在 --out 目录，汇总为 pipeline_report.json（schema classics-pipeline/1）与 report.html。

零依赖（仅用标准库）；被调用的 normalize 阶段需要 opencc-python-reimplemented + zhconv，
缺依赖时该阶段自动记为 skipped 而不是失败。
"""
from __future__ import annotations

import argparse
import hashlib
import html as htmlmod
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

SCHEMA = "classics-pipeline/1"
VERSION = "0.1.0"
SKILL_NAME = "classics-pipeline"

# 阶段 -> (所属技能目录, 脚本相对路径)
TOOLS = {
    "fetch_wikisource": ("classics-fulltext-fetch", "scripts/fetch_wikisource.py"),
    "clean": ("classics-fulltext-fetch", "scripts/clean_text.py"),
    "normalize": ("classics-fulltext-fetch", "scripts/normalize_text.py"),
    "audit": ("classics-fulltext-fetch", "scripts/audit_text.py"),
    "ocr": ("classics-ocr-proofread", "scripts/rule_engine.py"),
    "proofread": ("cjk-proofread", "scripts/proofread.py"),
    "saver": ("cjk-token-saver", "scripts/saver.py"),
}


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def _read(path: Path) -> str:
    with open(path, "r", encoding="utf-8", newline="") as f:
        return f.read()


def _read_bytes(path: Path) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def _write_json(path: Path, data) -> None:
    _write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _load_json(path: Path):
    if not path.is_file():
        return None
    try:
        return json.loads(_read(path))
    except (ValueError, OSError):
        return None


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _count_chars(text: str) -> int:
    # 与 audit_text / cjk-token-saver 的 chars 口径一致：按字符总数（含空白）计
    return len(text)


def resolve_skills_dir(explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_dir():
            return p
        # 也允许直接传入某个技能目录，自动上跳一级
        if (p / "scripts").is_dir() and p.name in {v[0] for v in TOOLS.values()}:
            return p.parent
        raise SystemExit(f"--skills-dir 不存在：{explicit}")
    env = os.environ.get("CLASSICS_SKILLS_DIR")
    if env and Path(env).expanduser().is_dir():
        return Path(env).expanduser()
    default = Path.home() / ".workbuddy" / "skills"
    if default.is_dir():
        return default
    raise SystemExit(
        "找不到技能目录。请设置环境变量 CLASSICS_SKILLS_DIR，或用 --skills-dir 指定"
        "（即包含 classics-fulltext-fetch / classics-ocr-proofread / cjk-proofread / cjk-token-saver 的目录）。"
    )


def tool_path(skills_dir: Path, key: str) -> Path:
    skill, rel = TOOLS[key]
    p = skills_dir / skill / rel
    if not p.is_file():
        raise SystemExit(f"缺少被调用的脚本：{p}\n请确认四个技能已安装在同一目录（--skills-dir）。")
    return p


def run_cmd(cmd: list[str], timeout: int = 1800) -> dict:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    t0 = time.time()
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, env=env,
        )
        rc = proc.returncode
        out = proc.stdout.decode("utf-8", "replace")
        err = proc.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        rc, out, err = 124, "", f"timeout after {timeout}s"
    return {"rc": rc, "stdout": out, "stderr": err, "ms": int((time.time() - t0) * 1000)}


def _stage(sid: str, title: str, skill: str, status: str, **kw) -> dict:
    d = {
        "id": sid,
        "title": title,
        "skill": skill,
        "status": status,
        "duration_ms": kw.pop("duration_ms", 0),
        "inputs": kw.pop("inputs", []),
        "outputs": kw.pop("outputs", []),
        "metrics": kw.pop("metrics", {}),
        "notes": kw.pop("notes", []),
    }
    d.update(kw)
    return d


# ---------------------------------------------------------------- 各阶段

def stage_fetch(args, skills_dir: Path, out: Path, stages: list) -> Path:
    fetch_py = tool_path(skills_dir, "fetch_wikisource")
    raw_dir = out / "00_raw"
    cmd = [sys.executable, str(fetch_py), "--prefix", args.wikisource_prefix, "--mode", "html", "--out", str(raw_dir)]
    res = run_cmd(cmd, timeout=1800)
    manifest = _load_json(raw_dir / "manifest.json")
    if res["rc"] != 0 or not manifest or not manifest.get("pages"):
        stages.append(_stage(
            "fetch", "取源（维基文库）", "classics-fulltext-fetch", "failed",
            duration_ms=res["ms"], notes=[(res["stderr"] or res["stdout"])[-500:]],
        ))
        raise SystemExit("取源失败，详见报告/终端输出。")
    parts = []
    for page in manifest["pages"]:
        fp = raw_dir / page["file"]
        if fp.is_file():
            parts.append(_read(fp).strip("\n"))
    source = out / "00_source.txt"
    _write(source, "\n\n".join(parts) + "\n")
    stages.append(_stage(
        "fetch", "取源（维基文库）", "classics-fulltext-fetch", "ok",
        duration_ms=res["ms"], inputs=[f"wikisource:{args.wikisource_prefix}"],
        outputs=["00_source.txt", "00_raw/"],
        metrics={"pages": len(manifest["pages"]), "chars": _count_chars(_read(source)),
                 "prefix": args.wikisource_prefix},
        notes=["抓取的是维基文库渲染 HTML 清洗前的文本，已按 manifest 顺序拼接；后续清理阶段会去标签。"],
    ))
    return source


def stage_clean(args, skills_dir: Path, out: Path, current: Path, stages: list) -> Path:
    py = tool_path(skills_dir, "clean")
    dst = out / "01_clean.txt"
    rpt = out / "01_clean.json"
    res = run_cmd([sys.executable, str(py), str(current), str(dst), "--report", str(rpt)])
    data = _load_json(rpt) or {}
    if res["rc"] != 0 or not dst.is_file():
        stages.append(_stage("clean", "清理", "classics-fulltext-fetch", "failed", duration_ms=res["ms"],
                             inputs=[current.name], notes=[(res["stderr"] or res["stdout"])[-500:]]))
        raise SystemExit("清理阶段失败。")
    metrics = {k: v for k, v in data.items() if isinstance(v, (int, float))}
    metrics["chars"] = _count_chars(_read(dst))
    changed = sum(v for k, v in metrics.items() if isinstance(v, (int, float)) and k not in ("chars",))
    metrics["changed_total"] = changed
    stages.append(_stage("clean", "清理（去标签/还原转义/折叠空行）", "classics-fulltext-fetch", "ok",
                         duration_ms=res["ms"], inputs=[current.name], outputs=["01_clean.txt", "01_clean.json"],
                         metrics=metrics))
    return dst


def stage_normalize(args, skills_dir: Path, out: Path, current: Path, stages: list) -> Path:
    py = tool_path(skills_dir, "normalize")
    variants = skills_dir / "classics-fulltext-fetch" / "assets" / "variant_table.json"
    dst = out / "02_normalized.txt"
    rpt = out / "02_normalize.json"
    cmd = [sys.executable, str(py), str(current), str(dst), "--report", str(rpt)]
    if variants.is_file():
        cmd += ["--variants", str(variants)]
    res = run_cmd(cmd)
    blob = res["stdout"] + "\n" + res["stderr"]
    if res["rc"] != 0 and ("缺少依赖" in blob or "No module named" in blob):
        stages.append(_stage("normalize", "繁简与异体归正", "classics-fulltext-fetch", "skipped",
                             duration_ms=res["ms"], inputs=[current.name],
                             notes=["缺少 opencc / zhconv，已跳过归正阶段（原文继续流转）。"
                                    "安装：pip install opencc-python-reimplemented zhconv"]))
        return current
    data = _load_json(rpt) or {}
    if res["rc"] != 0 or not dst.is_file():
        stages.append(_stage("normalize", "繁简与异体归正", "classics-fulltext-fetch", "failed",
                             duration_ms=res["ms"], inputs=[current.name],
                             notes=[(res["stderr"] or res["stdout"])[-500:]]))
        return current
    metrics = {k: v for k, v in data.items() if isinstance(v, (int, float))}
    metrics["chars"] = _count_chars(_read(dst))
    qian_ok = data.get("qian_protected", 0) == data.get("qian_restored", 0)
    metrics["qian_preserved"] = qian_ok
    stages.append(_stage("normalize", "繁简与异体归正（保护「乾」）", "classics-fulltext-fetch", "ok",
                         duration_ms=res["ms"], inputs=[current.name], outputs=["02_normalized.txt", "02_normalize.json"],
                         metrics=metrics,
                         notes=[] if qian_ok else ["「乾」保护前后计数不一致，请人工核对！"]))
    return dst


def stage_ocr(args, skills_dir: Path, out: Path, current: Path, stages: list) -> tuple[Path, dict]:
    py = tool_path(skills_dir, "ocr")
    scan_rpt = out / "03_ocr_scan.json"
    res = run_cmd([sys.executable, str(py), "scan", str(current), "--profile", args.profile,
                   "--report", str(scan_rpt), "--quiet"])
    scan = _load_json(scan_rpt) or {}
    summ = scan.get("summary", {})
    metrics = {
        "profile": args.profile,
        "total": summ.get("total", 0),
        "fix": summ.get("fix", 0),
        "review": summ.get("review", 0),
        "flag": summ.get("flag", 0),
        "by_rule": summ.get("by_rule", {}),
    }
    outputs = ["03_ocr_scan.json"]
    notes = []
    if res["rc"] != 0:
        stages.append(_stage("ocr", "古籍 OCR 讹字后校", "classics-ocr-proofread", "failed", duration_ms=res["ms"],
                             inputs=[current.name], metrics=metrics, notes=[(res["stderr"] or res["stdout"])[-500:]]))
        return current, metrics
    dur = res["ms"]
    if args.fix_ocr and metrics["fix"] > 0:
        dst = out / "03_ocr_fixed.txt"
        fix_rpt = out / "03_ocr_fix.json"
        fres = run_cmd([sys.executable, str(py), "fix", str(current), "-o", str(dst),
                        "--profile", args.profile, "--report", str(fix_rpt)])
        dur += fres["ms"]
        if fres["rc"] != 0 or not dst.is_file():
            stages.append(_stage("ocr", "古籍 OCR 讹字后校", "classics-ocr-proofread", "failed",
                                 duration_ms=dur, inputs=[current.name],
                                 metrics=metrics, outputs=outputs,
                                 notes=["fix 失败（保护字计数变化或写入错误）：" + (fres["stderr"] or fres["stdout"])[-400:]]))
            return current, metrics
        metrics["fix_applied"] = metrics["fix"]
        outputs += ["03_ocr_fixed.txt", "03_ocr_fix.json"]
        notes.append("只用 fix 规则改字；review/flag 原样保留，等待人工据上下文或对校本判定。")
        current = dst
    elif args.fix_ocr and metrics["fix"] == 0:
        notes.append("没有 fix 命中，未生成修订稿。")
    else:
        notes.append("--no-fix-ocr：只扫描未改字。")
    stages.append(_stage("ocr", "古籍 OCR 讹字后校", "classics-ocr-proofread", "ok",
                         duration_ms=dur,
                         inputs=["前序阶段产物"],
                         outputs=outputs, metrics=metrics, notes=notes))
    return current, metrics


def stage_proofread(args, skills_dir: Path, out: Path, current: Path, stages: list) -> Path:
    py = tool_path(skills_dir, "proofread")
    rpt = out / "04_proofread.json"
    cmd = [sys.executable, str(py), str(current), "--report", str(rpt)]
    dst = None
    if args.fix_proofread:
        dst = out / "04_proofread_fixed.txt"
        cmd += ["--fix", str(dst)]
    res = run_cmd(cmd)
    data = _load_json(rpt) or {}
    summ = data.get("summary", {})
    if res["rc"] != 0 or not rpt.is_file():
        stages.append(_stage("proofread", "现代出版级校对", "cjk-proofread", "failed", duration_ms=res["ms"],
                             inputs=[current.name], notes=[(res["stderr"] or res["stdout"])[-500:]]))
        return current
    metrics = {
        "total": summ.get("total", 0),
        "error": summ.get("error", 0),
        "warn": summ.get("warn", 0),
        "info": summ.get("info", 0),
        "fixable": summ.get("fixable", 0),
        "by_category": summ.get("by_category", {}),
    }
    outputs = ["04_proofread.json"]
    notes = ["只做提示的类别（异形词/直引号/行首标点/语病）不会自动改。"]
    if args.fix_proofread and dst is not None and dst.is_file():
        outputs.append("04_proofread_fixed.txt")
        current = dst
        notes.append("已按 --fix-proofread 应用可确定性自动修订的项，请复核 diff。")
    stages.append(_stage("proofread", "现代出版级校对（标点/数字/错别字/异形词/语病）", "cjk-proofread", "ok",
                         duration_ms=res["ms"], inputs=[current.name if not args.fix_proofread else "前序阶段产物"],
                         outputs=outputs, metrics=metrics, notes=notes))
    return current


def stage_audit(args, skills_dir: Path, out: Path, current: Path, stages: list) -> dict:
    py = tool_path(skills_dir, "audit")
    rpt = out / "05_audit.json"
    res = run_cmd([sys.executable, str(py), str(current), "--report", str(rpt)])
    data = _load_json(rpt) or {}
    one = (data.get("results") or [{}])[0]
    verdict = one.get("verdict", "FAIL" if res["rc"] != 0 else "PASS")
    flags = one.get("flags", [])
    metrics = {
        "verdict": verdict,
        "chars": one.get("chars", 0),
        "counts": one.get("counts", {}),
        "flags": flags,
    }
    notes = [f"{f.get('level')} {f.get('item')}: {f.get('msg')}" for f in flags]
    stages.append(_stage("audit", "交付前质量体检", "classics-fulltext-fetch",
                         "ok" if res["rc"] == 0 or verdict else "failed",
                         duration_ms=res["ms"], inputs=[current.name], outputs=["05_audit.json"],
                         metrics=metrics, notes=notes))
    return metrics


def stage_compress(args, skills_dir: Path, out: Path, current: Path, stages: list) -> dict:
    py = tool_path(skills_dir, "saver")
    dst = out / "06_compressed.txt"
    rpt = out / "06_saver.json"
    res = run_cmd([sys.executable, str(py), "compress", "--input", str(current),
                   "--output", str(dst), "--report", str(rpt)])
    data = _load_json(rpt) or {}
    stats = data.get("stats", {})
    if res["rc"] != 0 or not dst.is_file():
        stages.append(_stage("compress", "转 LLM 用 token 压缩", "cjk-token-saver", "failed", duration_ms=res["ms"],
                             inputs=[current.name], notes=[(res["stderr"] or res["stdout"])[-500:]]))
        return {"lossless": False}
    back = out / "06_restored.txt"
    dres = run_cmd([sys.executable, str(py), "decompress", "--input", str(dst), "--output", str(back)])
    lossless = dres["rc"] == 0 and back.is_file() and _read_bytes(back) == _read_bytes(current)
    metrics = {
        "raw_chars": stats.get("raw_chars", 0),
        "coded_chars": stats.get("coded_chars", 0),
        "char_ratio": stats.get("char_ratio", 0),
        "char_ratio_pct": round(100 * stats.get("char_ratio", 0), 2),
        "table_version": data.get("table_version"),
        "phrases_in_table": data.get("phrases_in_table"),
        "lossless": lossless,
    }
    notes = ["char_ratio 是字符级省幅，不是 token 比；token 收益须用目标模型 tokenizer 复核。",
             "压缩稿用于喂给 LLM 省上下文，推理任务慎用；需要原文时用 decompress 还原。"]
    if not lossless:
        notes.append("还原后与原文不字节一致，压缩阶段判失败！")
    stages.append(_stage("compress", "转 LLM 用 token 压缩（可逆）", "cjk-token-saver",
                         "ok" if lossless else "failed",
                         duration_ms=res["ms"] + dres["ms"], inputs=[current.name],
                         outputs=["06_compressed.txt", "06_restored.txt", "06_saver.json"],
                         metrics=metrics, notes=notes))
    return metrics


# ---------------------------------------------------------------- 汇总与报告

def build_summary(stages: list, audit: dict, ocr: dict, proof: dict, saver: dict,
                  fix_proofread: bool = False) -> dict:
    err = proof.get("error", 0)
    fixable = proof.get("fixable", 0)
    remaining_error = max(0, err - fixable) if fix_proofread else err
    return {
        "stages": len(stages),
        "ok": sum(s["status"] == "ok" for s in stages),
        "skipped": sum(s["status"] == "skipped" for s in stages),
        "failed": sum(s["status"] == "failed" for s in stages),
        "ocr": {"fix": ocr.get("fix", 0), "review": ocr.get("review", 0), "flag": ocr.get("flag", 0),
                "total": ocr.get("total", 0), "profile": ocr.get("profile", "default")},
        "proofread": {"total": proof.get("total", 0), "error": err,
                      "warn": proof.get("warn", 0), "info": proof.get("info", 0),
                      "fixable": fixable, "error_after_fix": remaining_error},
        "audit_verdict": audit.get("verdict"),
        "compress": {"char_ratio_pct": saver.get("char_ratio_pct", 0),
                     "raw_chars": saver.get("raw_chars", 0), "coded_chars": saver.get("coded_chars", 0),
                     "lossless": saver.get("lossless", False)},
        "final_chars": _last_chars(stages),
    }


def _last_chars(stages: list) -> int:
    for name in ("compress", "audit", "proofread"):
        for s in stages:
            if s["id"] == name:
                m = s["metrics"]
                if "chars" in m:
                    return m["chars"]
                if "raw_chars" in m:
                    return m["raw_chars"]
    return 0


def decide_verdict(stages: list, audit: dict, ocr: dict, proof: dict, saver: dict,
                   fix_proofread: bool = False) -> str:
    if any(s["status"] == "failed" for s in stages):
        return "FAIL"
    if saver and not saver.get("lossless", True):
        return "FAIL"
    if audit.get("verdict") == "FAIL":
        return "FAIL"
    if audit.get("verdict") == "WARN":
        return "WARN"
    if ocr.get("review", 0) or ocr.get("flag", 0):
        return "WARN"
    err = proof.get("error", 0)
    remaining = max(0, err - proof.get("fixable", 0)) if fix_proofread else err
    if remaining:
        return "WARN"
    return "PASS"


def _esc(s) -> str:
    return htmlmod.escape(str(s), quote=True)


def render_html(rep: dict) -> str:
    s = rep["summary"]
    verdict = rep["verdict"]
    vclass = {"PASS": "v-pass", "WARN": "v-warn", "FAIL": "v-fail"}.get(verdict, "v-warn")
    vtext = {"PASS": "通过", "WARN": "有提醒", "FAIL": "未通过"}.get(verdict, verdict)

    # 流程卡片
    cards = []
    for i, st in enumerate(rep["stages"], 1):
        status = st["status"]
        cls = {"ok": "s-ok", "skipped": "s-skip", "failed": "s-fail"}.get(status, "s-skip")
        label = {"ok": "完成", "skipped": "跳过", "failed": "失败"}.get(status, status)
        m = st.get("metrics", {})
        kv = []
        for k in ("chars", "total", "fix", "review", "flag", "error", "warn", "info",
                  "verdict", "char_ratio_pct", "lossless", "changed_total", "pages"):
            if k in m and m[k] not in (None, [], {}):
                v = m[k]
                if k == "char_ratio_pct":
                    v = f"{v}%"
                if k == "lossless":
                    v = "是" if v else "否"
                kv.append(f"<span><b>{_esc(k)}</b> {_esc(v)}</span>")
        kvs = "".join(kv[:6])
        cards.append(
            f'<div class="step {cls}" data-step="{i}">'
            f'<div class="step-top"><span class="num">{i}</span><span class="badge">{label}</span></div>'
            f'<div class="step-title">{_esc(st["title"])}</div>'
            f'<div class="skill">{_esc(st["skill"])}</div>'
            f'<div class="kvs">{kvs}</div>'
            f'<div class="ms">{st.get("duration_ms", 0)} ms</div>'
            f'</div>'
        )
    flow_html = '<div class="arrow">→</div>'.join(cards)

    # 明细表：OCR 命中、校对问题
    ocr_rows = []
    for hit in (rep.get("_ocr_hits") or [])[:30]:
        act = hit.get("action", "")
        acls = {"fix": "tag-fix", "review": "tag-review", "flag": "tag-flag"}.get(act, "tag-flag")
        delta = f'{_esc(hit.get("text", ""))} → {_esc(hit.get("replacement", ""))}' if hit.get("replacement") else _esc(hit.get("text", ""))
        ocr_rows.append(
            f'<tr><td>{hit.get("line", "")}:{hit.get("col", "")}</td><td><span class="tag {acls}">{_esc(act)}</span></td>'
            f'<td class="mono">{_esc(hit.get("rule", ""))}</td><td class="mono">{delta}</td><td>{_esc(hit.get("message", ""))}</td></tr>'
        )
    ocr_table = (
        "<table><thead><tr><th>位置</th><th>动作</th><th>规则</th><th>原文 → 替换/候选</th><th>说明</th></tr></thead>"
        f'<tbody>{"".join(ocr_rows) or "<tr><td colspan=5>无命中</td></tr>"}</tbody></table>'
    ) if ocr_rows else '<p class="muted">无 OCR 命中。</p>'

    pr_rows = []
    for it in (rep.get("_proof_issues") or [])[:30]:
        sev = it.get("severity", "")
        scls = {"error": "tag-error", "warn": "tag-review", "info": "tag-info"}.get(sev, "tag-info")
        fixable = "可自动修" if it.get("fixable") else "仅提示"
        pr_rows.append(
            f'<tr><td>{it.get("line", "")}:{it.get("col", "")}</td><td><span class="tag {scls}">{_esc(sev)}</span></td>'
            f'<td>{_esc(it.get("category", ""))}</td><td class="mono">{_esc(it.get("match", ""))}</td>'
            f'<td>{_esc(it.get("message", ""))}</td><td>{fixable}</td></tr>'
        )
    pr_table = (
        "<table><thead><tr><th>位置</th><th>级别</th><th>类别</th><th>命中</th><th>说明</th><th>能否自动修</th></tr></thead>"
        f'<tbody>{"".join(pr_rows) or "<tr><td colspan=6>无问题</td></tr>"}</tbody></table>'
    ) if pr_rows else '<p class="muted">无校对问题。</p>'

    # 阶段笔记/产物
    detail_blocks = []
    for i, st in enumerate(rep["stages"], 1):
        notes = "".join(f"<li>{_esc(n)}</li>" for n in st.get("notes", []))
        outs = "".join(f'<code>{_esc(o)}</code> ' for o in st.get("outputs", []))
        detail_blocks.append(
            f'<div class="detail"><h3><span class="dn">{i}</span>{_esc(st["title"])} '
            f'<small>{_esc(st["skill"])} · {_esc(st["status"])} · {st.get("duration_ms", 0)} ms</small></h3>'
            f'{("<p>产物：" + outs + "</p>") if outs else ""}'
            f'{("<ul>" + notes + "</ul>") if notes else ""}</div>'
        )
    details_html = "".join(detail_blocks)

    kpi = [
        ("最终字数", f'{s["final_chars"]:,}'),
        ("OCR 命中", f'{s["ocr"]["total"]}（fix {s["ocr"]["fix"]} / review {s["ocr"]["review"]} / flag {s["ocr"]["flag"]}）'),
        ("校对问题", f'{s["proofread"]["total"]}（error {s["proofread"]["error"]} / warn {s["proofread"]["warn"]} / info {s["proofread"]["info"]}）'),
        ("质量体检", str(s["audit_verdict"])),
        ("压缩字符省幅", f'{s["compress"]["char_ratio_pct"]}%'),
        ("无损还原", "是" if s["compress"]["lossless"] else "否"),
    ]
    kpi_html = "".join(f'<div class="kpi"><div class="kv">{_esc(v)}</div><div class="kl">{_esc(k)}</div></div>' for k, v in kpi)

    tpl = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>古籍电子化流水线报告 · __TITLE__</title>
<style>
:root{--bg:#f7f5ef;--card:#fff;--ink:#1f2328;--muted:#6b6f76;--line:#e3dfd5;--accent:#8a5a2b;--ok:#1a7f37;--warn:#9a6700;--fail:#cf222e;--soft:#f3efe6}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font-family:"Noto Serif SC","Songti SC","STSong","Microsoft YaHei",serif;line-height:1.65}
.wrap{max-width:1120px;margin:0 auto;padding:32px 20px 60px}
header{display:flex;justify-content:space-between;align-items:flex-end;gap:16px;flex-wrap:wrap;border-bottom:2px solid var(--ink);padding-bottom:14px}
h1{font-size:26px;margin:0;letter-spacing:1px}
.meta{color:var(--muted);font-size:13px;font-family:ui-monospace,Consolas,monospace}
.verdict{display:inline-block;padding:4px 14px;border-radius:999px;font-weight:700;font-size:14px;border:1px solid currentColor}
.v-pass{color:var(--ok);background:#e8f5ec}.v-warn{color:var(--warn);background:#fff4d6}.v-fail{color:var(--fail);background:#ffe9e9}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:22px 0}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.kv{font-size:19px;font-weight:700;word-break:break-word}
.kl{font-size:12px;color:var(--muted);margin-top:2px}
h2{font-size:18px;margin:30px 0 12px;padding-left:10px;border-left:4px solid var(--accent)}
.flow{display:flex;align-items:stretch;gap:8px;overflow-x:auto;padding:6px 2px 12px}
.step{flex:1 0 150px;background:var(--card);border:1px solid var(--line);border-top:4px solid var(--line);border-radius:10px;padding:10px 12px;min-width:150px}
.s-ok{border-top-color:var(--ok)}.s-skip{border-top-color:#a0a4ab}.s-fail{border-top-color:var(--fail);background:#fff5f5}
.step-top{display:flex;justify-content:space-between;align-items:center;font-size:12px}
.num{display:inline-flex;width:22px;height:22px;border-radius:50%;background:var(--soft);align-items:center;justify-content:center;font-weight:700}
.badge{font-size:11px;padding:1px 8px;border-radius:999px;background:var(--soft);color:var(--muted)}
.s-ok .badge{color:var(--ok);background:#e8f5ec}.s-fail .badge{color:var(--fail);background:#ffe9e9}
.step-title{font-weight:700;font-size:13.5px;margin:7px 0 2px;line-height:1.4}
.skill{font-size:11px;color:var(--accent);font-family:ui-monospace,Consolas,monospace}
.kvs{display:flex;flex-wrap:wrap;gap:4px 8px;margin-top:7px;font-size:11.5px;color:var(--muted)}
.ms{font-size:10.5px;color:#9aa0a6;margin-top:5px;text-align:right;font-family:ui-monospace,monospace}
.arrow{align-self:center;color:var(--accent);font-size:20px;flex:0 0 auto}
table{width:100%;border-collapse:collapse;background:var(--card);font-size:12.5px;border:1px solid var(--line)}
th,td{padding:7px 9px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{background:var(--soft);font-weight:700;white-space:nowrap}
td.mono{font-family:ui-monospace,Consolas,monospace}
.tag{padding:1px 7px;border-radius:999px;font-size:11px;white-space:nowrap}
.tag-fix,.tag-error{background:#ffe9e9;color:var(--fail)}
.tag-review,.tag-info{background:#fff4d6;color:var(--warn)}
.tag-flag{background:#eef1f5;color:#475569}
.muted{color:var(--muted);font-size:13px}
.detail{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 16px;margin-bottom:10px}
.detail h3{font-size:14px;margin:4px 0 6px;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.detail h3 small{font-weight:400;color:var(--muted);font-size:11px;font-family:ui-monospace,monospace}
.dn{display:inline-flex;width:20px;height:20px;border-radius:50%;background:var(--soft);align-items:center;justify-content:center;font-size:11px}
.detail p{margin:4px 0;font-size:12.5px}
.detail ul{margin:4px 0 4px 18px;padding:0;font-size:12.5px;color:var(--muted)}
code{background:var(--soft);padding:1px 5px;border-radius:4px;font-size:11.5px;font-family:ui-monospace,Consolas,monospace}
footer{margin-top:26px;font-size:12px;color:var(--muted);border-top:1px solid var(--line);padding-top:12px}
@media (max-width:760px){.flow{flex-direction:column}.arrow{transform:rotate(90deg);text-align:center}}
</style>
</head>
<body>
<div class="wrap">
<header>
  <div>
    <h1>古籍电子化流水线报告</h1>
    <div class="meta">输入：__INPUT__ · 共 __CHARS__ 字 · 生成于 __TIME__</div>
  </div>
  <div><span class="verdict __VCLASS__">__VTEXT__（__VERDICT__）</span></div>
</header>

<div class="kpis">__KPIS__</div>

<h2>一、全流程</h2>
<p class="muted">取源 → 清理 → 归正（可选）→ OCR 讹字后校 → 现代出版级校对 → 体检 → 压缩。每个阶段调用一个独立技能脚本，产物全部留档。</p>
<div class="flow">__FLOW__</div>

<h2>二、OCR 讹字后校命中（前 30 条）</h2>
__OCR_TABLE__

<h2>三、现代出版级校对问题（前 30 条）</h2>
__PR_TABLE__

<h2>四、阶段明细</h2>
__DETAILS__

<footer>
口径说明：OCR 的 fix 为确定性改字，review/flag 只标不改；校对只对可自动修复项出修订稿（默认关闭，需 --fix-proofread）；
压缩 char_ratio 是字符级省幅、不是 token 比，且已做逐字节还原校验；体检 verdict 来自 classics-text-audit 指标阈值。
本报告由 classics-pipeline 自动生成，不替代人工终审。
</footer>
</div>
</body>
</html>
"""
    return (
        tpl.replace("__TITLE__", _esc(rep["input"]["name"]))
        .replace("__INPUT__", _esc(rep["input"]["name"]))
        .replace("__CHARS__", f'{rep["input"]["chars"]:,}')
        .replace("__TIME__", _esc(rep["generated_at"]))
        .replace("__VCLASS__", vclass)
        .replace("__VTEXT__", vtext)
        .replace("__VERDICT__", verdict)
        .replace("__KPIS__", kpi_html)
        .replace("__FLOW__", flow_html)
        .replace("__OCR_TABLE__", ocr_table)
        .replace("__PR_TABLE__", pr_table)
        .replace("__DETAILS__", details_html)
    )


# ---------------------------------------------------------------- 主流程

def cmd_run(args) -> int:
    skills_dir = resolve_skills_dir(args.skills_dir)
    out = Path(args.out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)

    # 预检：被调用脚本都在
    needed = ["clean", "audit", "ocr", "proofread", "saver"]
    if args.normalize:
        needed.append("normalize")
    if args.wikisource_prefix:
        needed.append("fetch_wikisource")
    for k in needed:
        tool_path(skills_dir, k)
    if not args.input and not args.wikisource_prefix:
        raise SystemExit("需要 --input 文本文件，或 --wikisource-prefix 从维基文库抓取。")
    if not args.wikisource_prefix and not Path(args.input).is_file():
        raise SystemExit(f"--input 不存在：{args.input}")

    stages: list = []
    current: Path

    if args.wikisource_prefix:
        if args.profile == "default":
            print("提示：四库全书本请显式传 --profile siku 才会启用异体归正。", file=sys.stderr)
        current = stage_fetch(args, skills_dir, out, stages)
    else:
        current = Path(args.input).expanduser().resolve()
        stages.append(_stage("fetch", "取源（本地文本）", "—", "skipped",
                             inputs=[args.input], notes=["输入为本地文本，跳过抓取阶段。"]))

    input_bytes = _read_bytes(current)
    input_meta = {"name": current.name, "path": str(current), "chars": _count_chars(_read(current)),
                  "bytes": len(input_bytes), "sha256": _sha256(input_bytes), "source": "wikisource" if args.wikisource_prefix else "local"}

    current = stage_clean(args, skills_dir, out, current, stages)
    if args.normalize:
        current = stage_normalize(args, skills_dir, out, current, stages)
    current, ocr = stage_ocr(args, skills_dir, out, current, stages)
    current = stage_proofread(args, skills_dir, out, current, stages)
    audit = stage_audit(args, skills_dir, out, current, stages)
    saver = stage_compress(args, skills_dir, out, current, stages)

    proof_rpt = _load_json(out / "04_proofread.json") or {}
    proof_sum = proof_rpt.get("summary", {})
    ocr_scan = _load_json(out / "03_ocr_scan.json") or {}
    ocr_hits = []
    for r in (ocr_scan.get("results") or []):
        ocr_hits.extend(r.get("hits") or [])

    summary = build_summary(stages, audit, ocr, proof_sum, saver, args.fix_proofread)
    verdict = decide_verdict(stages, audit, ocr, proof_sum, saver, args.fix_proofread)
    report = {
        "schema": SCHEMA,
        "version": VERSION,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "input": input_meta,
        "options": {
            "profile": args.profile, "normalize": bool(args.normalize),
            "fix_ocr": bool(args.fix_ocr), "fix_proofread": bool(args.fix_proofread),
            "wikisource_prefix": args.wikisource_prefix or "",
        },
        "verdict": verdict,
        "summary": summary,
        "stages": stages,
        "artifacts": {
            "clean": "01_clean.txt", "normalized": "02_normalized.txt" if args.normalize else None,
            "ocr_fixed": "03_ocr_fixed.txt", "proofread_fixed": "04_proofread_fixed.txt" if args.fix_proofread else None,
            "final_text": "06_restored.txt" if (out / "06_restored.txt").is_file() else current.name,
            "compressed": "06_compressed.txt",
            "report_json": "pipeline_report.json",
            "report_html": "report.html",
        },
    }

    # 给 HTML 的明细（不写进 JSON，避免报告过大）
    html_rep = dict(report)
    html_rep["_ocr_hits"] = ocr_hits
    html_rep["_proof_issues"] = proof_rpt.get("issues") or []

    _write_json(out / "pipeline_report.json", report)
    if not args.no_html:
        _write(out / "report.html", render_html(html_rep))

    print(f"流水线完成 => {verdict}  （{summary['ok']} ok / {summary['skipped']} skipped / {summary['failed']} failed）")
    print(f"  输入 {input_meta['name']}  {input_meta['chars']:,} 字")
    for st in stages:
        print(f"  - [{st['status']:7}] {st['title']}  ({st['duration_ms']} ms)")
    print(f"  产物目录：{out}")
    print(f"  报告：{out / 'pipeline_report.json'}   {out / 'report.html' if not args.no_html else ''}")
    return 0 if verdict != "FAIL" else 1


def cmd_inspect(args) -> int:
    """读取已有输出目录的 pipeline_report.json 并打印摘要。"""
    rpt = Path(args.out).expanduser().resolve()
    if rpt.is_dir():
        rpt = rpt / "pipeline_report.json"
    data = _load_json(rpt)
    if not data:
        raise SystemExit(f"读不到报告：{rpt}")
    print(json.dumps({"verdict": data.get("verdict"), "summary": data.get("summary")}, ensure_ascii=False, indent=2))
    return 0


def main(argv=None) -> int:
    _utf8_stdio()
    ap = argparse.ArgumentParser(description="古籍电子化流水线（串起四个技能）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="跑完整流水线")
    p.add_argument("--input", help="原始文本文件（UTF-8）")
    p.add_argument("--wikisource-prefix", help="改从维基文库按前缀抓取后再跑（需联网）")
    p.add_argument("--out", required=True, help="输出目录（不存在会自动创建）")
    p.add_argument("--profile", choices=["default", "siku"], default="default",
                   help="OCR 后校按底本选 profile：default 通用；siku 四库本额外启用异体归正")
    p.add_argument("--normalize", action="store_true", help="执行繁简+异体归正阶段（需 opencc + zhconv）")
    p.add_argument("--no-fix-ocr", dest="fix_ocr", action="store_false", default=True,
                   help="OCR 阶段只扫描不改字")
    p.add_argument("--fix-proofread", action="store_true", default=False,
                   help="应用出版校对的可确定性自动修订")
    p.add_argument("--no-html", action="store_true", help="不生成 report.html")
    p.add_argument("--skills-dir", help="四个技能所在目录（默认读 CLASSICS_SKILLS_DIR 或 ~/.workbuddy/skills）")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("inspect", help="查看已有输出目录的报告摘要")
    p.add_argument("--out", required=True, help="输出目录或 pipeline_report.json")
    p.set_defaults(func=cmd_inspect)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
