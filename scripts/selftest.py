#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""selftest.py --- 内置自测（8 类场景，全部 exit 0 才算过）。

覆盖 INTERFACE.md §4 要求的折磨测试：
    1 empty_dir       空目录（无 case.json / 无表）
    2 bad_json        case.json 坏 JSON（仍能按可发现文件清洗）
    3 header_only     仅表头 / 全列空（每列 100% 缺失）
    4 gb18030         GB18030 乱码 + UTF-8 被当 GBK 的 mojibake
    5 key_conflict    主键冲突（大小写/空格/全角）→ D2 合并
    6 unit_missing    单位缺失/混用 + 4 组必测换算 + mW/MW 不互转
    7 scale           10 万行规模（可 --rows 调整）
    8 determinism     同一输入跑两次，8 个产物逐字节相同

用法：
    python -B c2/skill/scripts/selftest.py [--rows 100000] [--quick] [--keep] [--verbose]
退出码：全部通过 0，否则 1。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_HERE = Path(__file__).resolve()
_SCRIPTS = _HERE.parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

try:
    from cleaning import engine, io as cio, report
except Exception:  # 导入失败也要给出可读结论而不是 traceback 退出码 2
    print("SELFTEST import FAILED: %s" % sys.exc_info()[1])
    print("SELFTEST pass=0 fail=1")
    raise SystemExit(1)

_OUTPUT_FILES = (
    "cleaned.csv",
    "change_log.csv",
    "field_issues.csv",
    "quality_report.md",
    "assertions.json",
    "comparison.json",
    "rules_effective.json",
    "workorder_trace.csv",
)


# --------------------------------------------------------------------------
# 脚手架
# --------------------------------------------------------------------------


class Ctx:
    def __init__(self, root: Path, verbose: bool = False) -> None:
        self.root = root
        self.verbose = verbose
        self.results: List[Tuple[str, bool, str, float]] = []

    def case_dir(self, name: str) -> Path:
        p = self.root / name / "input"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def out_dir(self, name: str, tag: str = "out") -> Path:
        p = self.root / name / tag
        p.mkdir(parents=True, exist_ok=True)
        return p

    def record(self, name: str, ok: bool, detail: str, elapsed: float) -> None:
        self.results.append((name, bool(ok), detail, elapsed))
        line = "SELFTEST %-14s %s  %6.2fs  %s" % (name, "PASS" if ok else "FAIL", elapsed, detail)
        try:
            print(line)
        except Exception:
            try:  # 控制台编码不支持某些字符时退化为纯 ASCII 行
                print("SELFTEST %-14s %s  %6.2fs" % (name, "PASS" if ok else "FAIL", elapsed))
            except Exception:
                pass

    def run(self, name: str, fn) -> None:
        t0 = time.monotonic()
        try:
            ok, detail = fn(self)
        except Exception:
            ok = False
            detail = "EXC " + " | ".join(traceback.format_exc().strip().splitlines()[-2:])
            if self.verbose:
                traceback.print_exc()
        self.record(name, ok, detail, time.monotonic() - t0)


def write_bytes(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def write_text(path: Path, text: str, encoding: str = "utf-8", bom: bool = False) -> Path:
    data = text.encode(encoding, errors="strict")
    if bom:
        data = b"\xef\xbb\xbf" + data
    return write_bytes(path, data)


def run_pipeline(case_dir: Path, out_dir: Path) -> Dict[str, Any]:
    """一次完整流水线：discover → clean → baseline → 报告 → 落盘。"""
    inp = cio.discover(case_dir)
    res = engine.clean(inp)
    base = engine.naive_baseline(inp)
    nums = report.collect_numbers(inp, res)
    checks = report.assertions(inp, res, nums)
    payload = {
        "cleaned.csv": report.cleaned_csv(res),
        "change_log.csv": report.change_log_csv(res),
        "field_issues.csv": report.field_issues_csv(res),
        "quality_report.md": report.quality_md(inp, res, checks, nums),
        "assertions.json": json.dumps(checks, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        "comparison.json": json.dumps(report.comparison_json(base, res, inp), ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        "rules_effective.json": json.dumps(report.rules_effective(inp, res), ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        "workorder_trace.csv": report.workorder_trace_csv(report.workorder_trace(inp, res)),
    }
    blobs: Dict[str, bytes] = {}
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in _OUTPUT_FILES:
        text = payload.get(name, "")
        data = text.encode("utf-8")
        (out_dir / name).write_bytes(data)
        blobs[name] = data
    return {
        "inp": inp,
        "res": res,
        "base": base,
        "nums": nums,
        "checks": checks,
        "blobs": blobs,
    }


def csv_lines(text: str) -> List[List[str]]:
    import csv as _csv
    import io as _io

    return [row for row in _csv.reader(_io.StringIO(text))]


def ok_all(conds: List[Tuple[bool, str]]) -> Tuple[bool, str]:
    bad = [msg for flag, msg in conds if not flag]
    if bad:
        return False, "; ".join(bad)[:400]
    return True, "; ".join(msg for _f, msg in conds)[:400]


# --------------------------------------------------------------------------
# 场景 1：空目录
# --------------------------------------------------------------------------


def case_empty_dir(ctx: Ctx) -> Tuple[bool, str]:
    d = ctx.case_dir("empty_dir")
    out = ctx.out_dir("empty_dir")
    r = run_pipeline(d, out)
    res = r["res"]
    conds = [
        (isinstance(r["blobs"].get("cleaned.csv"), bytes), "cleaned.csv 已生成"),
        (res.rows == [], "无表时 rows 为空"),
        (any("NO_TABLE" in n for n in res.notes), "notes 标注 NO_TABLE"),
        (any("未发现 case.json" in w for w in r["inp"].warnings), "warnings 记录缺 case.json"),
        (r["inp"].case_id == "unknown", "case_id 缺失回落 unknown"),
        (len(r["blobs"]["quality_report.md"]) > 50, "report 仍可生成"),
        (r["checks"]["total"] >= 8, "断言条目 >= 8"),
        (not r["blobs"]["cleaned.csv"] or r["blobs"]["cleaned.csv"].endswith(b"\n"), "CSV 以换行结束"),
    ]
    return ok_all(conds)


# --------------------------------------------------------------------------
# 场景 2：case.json 坏 JSON
# --------------------------------------------------------------------------


def case_bad_json(ctx: Ctx) -> Tuple[bool, str]:
    d = ctx.case_dir("bad_json")
    out = ctx.out_dir("bad_json")
    write_text(d / "case.json", '{"case_id": "BROKEN-01", "files": [')
    write_text(
        d / "data.csv",
        "id,value\nA-1,1.5\nA-2,2.5\n",
    )
    write_text(
        d / "data_dictionary.md",
        "| name | unit | type | range | key |\n| --- | --- | --- | --- | --- |\n"
        "| id | | text | | yes |\n| value | mg/L | number | 0-100 | |\n",
    )
    r = run_pipeline(d, out)
    res = r["res"]
    conds = [
        (r["inp"].case == {}, "坏 JSON → case={}"),
        (any("CASE:" in w for w in r["inp"].warnings), "warnings 记录 case.json 解析失败"),
        (len(res.rows) == 2, "仍按可发现文件清洗出 2 行（实际 %d）" % len(res.rows)),
        (res.header == ["id", "value"], "表头正确"),
        (r["inp"].case_id in ("unknown", "BROKEN-01"), "case_id 有确定回落"),
    ]
    return ok_all(conds)


# --------------------------------------------------------------------------
# 场景 3：仅表头 / 全列空
# --------------------------------------------------------------------------


def case_header_only(ctx: Ctx) -> Tuple[bool, str]:
    d = ctx.case_dir("header_only")
    out = ctx.out_dir("header_only")
    write_text(d / "empty.csv", "id,conc,note\n")
    r1 = run_pipeline(d, out / "only_header")

    d2 = ctx.case_dir("header_only_empty_cols")
    out2 = ctx.out_dir("header_only", "empty_cols")
    rows = ["id,conc,note"]
    for i in range(5):
        rows.append("R-%02d,," % i)
    write_text(d2 / "data.csv", "\n".join(rows) + "\n")
    r2 = run_pipeline(d2, out2)

    fi = r2["res"].field_issues
    rates = {x["field"]: x["missing_rate"] for x in fi}
    conds = [
        (r1["res"].rows == [], "仅表头 → 0 行"),
        (r1["res"].header == ["id", "conc", "note"], "仅表头仍保留表头"),
        (all(x["n_total"] == 0 for x in r1["res"].field_issues), "仅表头时 field_issues.n_total=0"),
        (len(r2["res"].rows) == 5, "全列空仍有 5 行（不删有 id 的行）"),
        (rates.get("conc") == 1.0 and rates.get("note") == 1.0, "空列 missing_rate=1.0（%s）" % rates),
        (r2["res"].status_values.get("conc", {}).get("MISSING", 0) == 5, "空列 MISSING=5"),
        (b"\n" in r2["blobs"]["field_issues.csv"], "field_issues.csv 正常"),
    ]
    return ok_all(conds)


# --------------------------------------------------------------------------
# 场景 4：GB18030 / mojibake
# --------------------------------------------------------------------------


def case_gb18030(ctx: Ctx) -> Tuple[bool, str]:
    d = ctx.case_dir("gb18030")
    out = ctx.out_dir("gb18030")
    body = (
        "样品编号,浓度,备注\n"
        "S-01,2500 µg/L,正常\n"
        "S-02,1.5 mg/L,\n"
        'S-03,"1,0 µg/L",偏低\n'
    )
    write_text(d / "data.csv", body, encoding="gb18030")
    write_text(
        d / "data_dictionary.md",
        "| name | unit | type | key |\n| --- | --- | --- | --- |\n"
        "| 样品编号 | | text | yes |\n| 浓度 | mg/L | number | |\n| 备注 | | text | |\n",
        encoding="gb18030",
    )

    # UTF-8 被当 GBK 解码后的乱码（µg/L → 渭g/L）
    moj = "µg/L".encode("utf-8").decode("gb18030")
    d2 = ctx.case_dir("gb18030_mojibake")
    out2 = ctx.out_dir("gb18030", "mojibake")
    write_text(d2 / "data.csv", "id,conc\nM-1,12.5 %s\n" % moj)
    write_text(
        d2 / "data_dictionary.md",
        "| name | unit | type |\n| --- | --- | --- |\n| id | | text |\n| conc | mg/L | number |\n",
    )

    r = run_pipeline(d, out)
    r2 = run_pipeline(d2, out2)
    tbl = r["inp"].tables[0] if r["inp"].tables else None
    vals = [row[1] for row in r["res"].rows]
    reps = cio.repair_mojibake(moj)
    conds = [
        (tbl is not None and tbl.encoding == "gb18030", "GB18030 回退解码（实际 %s）" % (tbl.encoding if tbl else "?")),
        (tbl is not None and tbl.encoding_degraded, "标记 encoding_degraded"),
        (tbl is not None and tbl.header[0] == "样品编号", "中文表头正确解码"),
        (vals == ["2.5", "1.5", "0.001"], "µg/L→mg/L ×0.001 且小数逗号修正（实际 %s）" % vals),
        (any("ENCODING" in w for w in r["inp"].warnings), "warnings 记录编码回退"),
        (reps[1] and reps[0] == "µg/L", "mojibake 还原 %r → %r" % (moj, reps[0])),
        (
            r2["res"].rows and r2["res"].rows[0][1] == "0.0125",
            "mojibake 修复后 12.5 µg/L → 0.0125 mg/L（实际 %s）" % (r2["res"].rows[0] if r2["res"].rows else None),
        ),
    ]
    return ok_all(conds)


# --------------------------------------------------------------------------
# 场景 5：主键冲突
# --------------------------------------------------------------------------


def case_key_conflict(ctx: Ctx) -> Tuple[bool, str]:
    d = ctx.case_dir("key_conflict")
    out = ctx.out_dir("key_conflict")
    write_text(
        d / "data.csv",
        "sample_id,pH,Pb\n"
        "S-01,7.2,\n"
        "S-01,7.2,12.5\n"
        " s-01 ,7.2,12.5\n"
        "Ｓ-01,7.2,12.5\n"
        "S-02,6.8,8\n",
    )
    write_text(
        d / "data_dictionary.md",
        "| name | unit | type | key |\n| --- | --- | --- | --- |\n"
        "| sample_id | | text | yes |\n| pH | | number | |\n| Pb | mg/L | number | |\n",
    )
    r = run_pipeline(d, out)
    res = r["res"]
    dups = res.duplicates
    conds = [
        (dups.get("key") == ["sample_id"], "识别主键 sample_id"),
        (dups.get("near_removed") == 2, "近似重复移除 2 行（实际 %s）" % dups.get("near_removed")),
        (len(dups.get("near_groups") or []) == 1, "near_groups 1 组（实际 %s）" % len(dups.get("near_groups") or [])),
        (len(res.rows) == 2, "输出 2 行（实际 %d）" % len(res.rows)),
        ([row[2] for row in res.rows] == ["12.5", "8"], "保留信息最全的一条（Pb=%s）" % [row[2] for row in res.rows]),
        (any(c.fault == "D2_near_dup" for c in res.changes), "change_log 记 D2_near_dup"),
        (all("|" in rid for rid in res.row_ids), "row_id 含主键"),
    ]
    return ok_all(conds)


# --------------------------------------------------------------------------
# 场景 6：单位缺失 / 混用 + 换算矩阵
# --------------------------------------------------------------------------


def case_unit_missing(ctx: Ctx) -> Tuple[bool, str]:
    d = ctx.case_dir("unit_missing")
    out = ctx.out_dir("unit_missing")
    # 无字典、无 QC：单位只能从单元格与表头推断
    write_text(
        d / "data.csv",
        "id,conc\n"
        "U-1,1\n"
        "U-2,2 mg/L\n"
        "U-3,3 µg/mL\n",
    )
    r = run_pipeline(d, out)
    u = r["res"].units.get("conc") or {}

    # 声明 µM，输入 mM/µM
    d2 = ctx.case_dir("unit_molar")
    out2 = ctx.out_dir("unit_missing", "molar")
    write_text(d2 / "data.csv", "id,c\nM-1,0.5 mM\nM-2,750 µM\n")
    write_text(d2 / "data_dictionary.md", "| name | unit | type |\n| --- | --- | --- |\n| id | | text |\n| c | µM | number |\n")
    r2 = run_pipeline(d2, out2)

    # 声明 mW，输入 MW：绝不互换
    d3 = ctx.case_dir("unit_power")
    out3 = ctx.out_dir("unit_missing", "power")
    write_text(d3 / "data.csv", "id,p\nP-1,5 MW\nP-2,5 mW\nP-3,7 W\n")
    write_text(d3 / "data_dictionary.md", "| name | unit | type |\n| --- | --- | --- |\n| id | | text |\n| p | mW | number |\n")
    r3 = run_pipeline(d3, out3)

    # ppm ≈ mg/L
    d4 = ctx.case_dir("unit_ppm")
    out4 = ctx.out_dir("unit_missing", "ppm")
    write_text(d4 / "data.csv", "id,c\nQ-1,12 ppm\nQ-2,3.5 mg/L\n")
    write_text(d4 / "data_dictionary.md", "| name | unit | type |\n| --- | --- | --- |\n| id | | text |\n| c | mg/L | number |\n")
    r4 = run_pipeline(d4, out4)

    conc = [row[1] for row in r["res"].rows]
    molar = [row[1] for row in r2["res"].rows]
    power = [row[1] for row in r3["res"].rows]
    ppm = [row[1] for row in r4["res"].rows]
    notes3 = " ".join(r3["res"].notes)
    conds = [
        (u.get("to") == "mg/L", "单位缺失时取众数为参照（to=%s）" % u.get("to")),
        (conc == ["1", "2", "3"], "同维度 1:1 不误改（实际 %s）" % conc),
        (any("UNIT_ASSUMED" in n or "众数" in n for n in r["res"].notes), "记录单位假设笔记"),
        (molar == ["500", "750"], "mM→µM ×1000（实际 %s）" % molar),
        (r2["res"].units.get("c", {}).get("to") == "µM", "units.to = 声明单位 µM（实际 %s）" % r2["res"].units.get("c")),
        (power == ["5", "5", "7000"], "mW/MW 不互换、W→mW ×1000（实际 %s）" % power),
        (any("UNIT_CASE_SENSITIVE" in n for n in r3["res"].notes), "mW/MW 大小写歧义留痕"),
        (r3["res"].units.get("p", {}).get("to") == "mW", "power 量纲 to=mW（实际 %s）" % r3["res"].units.get("p")),
        (ppm == ["12", "3.5"], "ppm≈mg/L 1:1（实际 %s）" % ppm),
    ]
    return ok_all(conds)


# --------------------------------------------------------------------------
# 场景 7：10 万行规模
# --------------------------------------------------------------------------


def case_scale(ctx: Ctx, n_rows: int) -> Tuple[bool, str]:
    d = ctx.case_dir("scale")
    out = ctx.out_dir("scale")
    lines = ["id,date,name,conc,pH,temp"]
    for i in range(n_rows):
        rid = "R%06d" % i
        if i % 97 == 0:
            lines.append("%s,2024/1/2,alpha,\"1,%03d.5\",7.2,20.1" % (rid, i % 1000))
        elif i % 89 == 0:
            lines.append("%s,02-Jan-24,beta,ND,7.1,19.9" % rid)
        elif i % 83 == 0:
            lines.append("%s,2024.3.4,gamma,-999,7.0,20.5" % rid)
        elif i % 79 == 0:
            lines.append("%s,45000,delta,12.5 mg/L,6.9," % rid)
        else:
            lines.append("%s,2024-01-02,alpha,%d.%d,7.2,20.1" % (rid, i % 50, i % 10))
    write_text(d / "data.csv", "\n".join(lines) + "\n")
    write_text(
        d / "data_dictionary.md",
        "| name | unit | type | range | key |\n| --- | --- | --- | --- | --- |\n"
        "| id | | text | | yes |\n| date | | date | | |\n| name | | text | | |\n"
        "| conc | mg/L | number | 0-100 | |\n| pH | | number | 0-14 | |\n| temp | C | number | -50-80 | |\n",
    )
    t0 = time.monotonic()
    r = run_pipeline(d, out)
    elapsed = time.monotonic() - t0
    res = r["res"]
    conds = [
        (len(res.rows) == n_rows, "rows_out=%d（期望 %d）" % (len(res.rows), n_rows)),
        (len(res.header) == 6, "列数 6"),
        (r["checks"]["passed"] == r["checks"]["total"], "断言全过 %d/%d" % (r["checks"]["passed"], r["checks"]["total"])),
        (len(r["blobs"]["cleaned.csv"]) > n_rows * 10, "cleaned.csv 尺寸正常"),
        (res.faults.get("F8_date_format", 0) > 0, "日期归一有命中"),
        (res.faults.get("M2_not_detected", 0) > 0, "ND 有命中"),
        (res.faults.get("M4_sentinel", 0) > 0, "-999 有命中"),
        (elapsed < 240, "耗时 %.1fs < 240s" % elapsed),
    ]
    return ok_all(conds)


# --------------------------------------------------------------------------
# 场景 8：双跑逐字节一致
# --------------------------------------------------------------------------


def _digest(blobs: Dict[str, bytes]) -> Dict[str, str]:
    return {k: hashlib.sha256(v).hexdigest() for k, v in sorted(blobs.items())}


def case_determinism(ctx: Ctx) -> Tuple[bool, str]:
    d = ctx.case_dir("determinism")
    write_text(
        d / "data.csv",
        "id,date,conc,note\n"
        "D-1,2024/1/2,\"1,234.5\",a\n"
        "D-2,02-Jan-24,ND,\n"
        "D-3,45000,-999,b\n"
        "D-1,2024-01-02,1234.5,a\n"
        "D-4,2024.3.4,<lod,\n",
    )
    write_text(
        d / "data_dictionary.md",
        "| name | unit | type | range | key |\n| --- | --- | --- | --- | --- |\n"
        "| id | | text | | yes |\n| date | | date | | |\n| conc | mg/L | number | 0-5000 | |\n| note | | text | | |\n",
    )
    write_text(d / "qc_rules.json", json.dumps({"per_field": {"conc": {"unit": "mg/L", "lo": 0, "hi": 5000}}}, ensure_ascii=False))
    write_text(d / "workorder.md", "1. 主键去重\n2. 禁止填补缺失值\n3. 单位统一 mg/L\n")

    a = run_pipeline(d, ctx.out_dir("determinism", "run_a"))
    b = run_pipeline(d, ctx.out_dir("determinism", "run_b"))
    da, db = _digest(a["blobs"]), _digest(b["blobs"])
    diff = [k for k in da if da.get(k) != db.get(k)]
    payload_ok = da == db
    # 同进程内再算一次指标，确认无状态残留
    nums2 = report.collect_numbers(a["inp"], engine.clean(a["inp"]))
    nums_ok = json.dumps(nums2, sort_keys=True, ensure_ascii=False) == json.dumps(a["nums"], sort_keys=True, ensure_ascii=False)
    conds = [
        (len(a["blobs"]) == len(_OUTPUT_FILES), "8 个产物齐全"),
        (payload_ok, "两次运行逐字节相同（差异 %s）" % (diff or "无")),
        (nums_ok, "重复 collect_numbers 结果一致"),
        (all(da.get(k) for k in _OUTPUT_FILES), "每个产物都有非空哈希"),
        (not a["blobs"]["cleaned.csv"].startswith(b"\xef\xbb\xbf"), "CSV 无 BOM"),
        (a["blobs"]["cleaned.csv"].count(b"\r") == 0, "CSV 无 CRLF"),
        (a["checks"]["passed"] == a["checks"]["total"], "断言全过"),
    ]
    return ok_all(conds)


# --------------------------------------------------------------------------
# 主入口
# --------------------------------------------------------------------------


def _force_utf8_stdout() -> None:
    """控制台默认 GBK 时打印 µ/中文会抛 UnicodeEncodeError；统一转 UTF-8 并容错。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")  # type: ignore[attr-defined]
        except Exception:
            pass


def main(argv: Optional[List[str]] = None) -> int:
    _force_utf8_stdout()
    ap = argparse.ArgumentParser(description="cleaning skill selftest")
    ap.add_argument("--rows", type=int, default=100000, help="规模场景行数（默认 100000）")
    ap.add_argument("--quick", action="store_true", help="规模场景降到 20000 行")
    ap.add_argument("--keep", action="store_true", help="保留临时目录便于排查")
    ap.add_argument("--verbose", action="store_true", help="打印 traceback")
    args = ap.parse_args(argv)

    rows = 20000 if args.quick else max(1000, int(args.rows or 100000))
    # 临时数据只落工作区 _scratch（不写系统 temp），且只回收本脚本自己的子目录
    root = _SCRIPTS.parents[2] / "_scratch" / "selftest-cleaning"
    try:
        if root.exists():
            shutil.rmtree(root, ignore_errors=True)
        root.mkdir(parents=True, exist_ok=True)
    except Exception:
        root = Path.cwd() / "_scratch_selftest"
        root.mkdir(parents=True, exist_ok=True)

    print("SELFTEST start python=%s root=%s rows=%d" % (sys.version.split()[0], root, rows))
    ctx = Ctx(root, verbose=args.verbose)

    ctx.run("empty_dir", lambda c: case_empty_dir(c))
    ctx.run("bad_json", lambda c: case_bad_json(c))
    ctx.run("header_only", lambda c: case_header_only(c))
    ctx.run("gb18030", lambda c: case_gb18030(c))
    ctx.run("key_conflict", lambda c: case_key_conflict(c))
    ctx.run("unit_missing", lambda c: case_unit_missing(c))
    ctx.run("scale", lambda c: case_scale(c, rows))
    ctx.run("determinism", lambda c: case_determinism(c))

    passed = sum(1 for _n, ok, _d, _e in ctx.results if ok)
    failed = len(ctx.results) - passed
    print("SELFTEST rules=%d fault_codes_defined=%d" % (len(engine.load_rules().get("fault_codes") or {}), len(engine.FAULT_CODES)))
    print("SELFTEST pass=%d fail=%d" % (passed, failed))

    if not args.keep:
        try:
            shutil.rmtree(root, ignore_errors=True)
        except Exception:
            pass
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
