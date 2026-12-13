#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_multitable.py --- cleaning/multitable.py 的多表能力自测（纯标准库）。

用法
    python -B c2/tests/test_multitable.py
    python -B c2/tests/test_multitable.py --keep      # 保留临时目录便于复查

覆盖（对应任务约定 1..6）
    ① same_header   同表头双表：仍走 engine 合并，multitable 返回空（零产物、零改动）
    ② join          主键可对齐的两张异构表：左连接进主表，matched/新增列正确，行数不增
    ③ no_key        无共同主键：只独立清洗 + 落盘，不并表，join_report.status="no_key"
    ④ cap           待处理表 > 4 张：只处理前 4 张并写 notes
    ⑤ determinism   同一输入两次运行，全部产物逐字节一致
    ⑥ robustness    坏参数（res=None / out_dir 不存在）不抛异常

断言口径：cleaned.csv 行数不变（左连接不增行）、列数增加、join_report 数字正确、
两次运行字节一致。退出码 0=全过 1=有 FAIL；最后一行固定 `MTEST pass=N fail=M`。
"""

from __future__ import annotations

import csv
import io
import shutil
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent          # c2/tests
C2 = HERE.parent                                # c2
SCRIPTS = C2 / "skill" / "scripts"              # c2/skill/scripts
TMP = C2 / "scratch" / "mt-test"

sys.path.insert(0, str(SCRIPTS))

from cleaning import engine, io as cio, multitable, report  # noqa: E402

RESULTS = []  # [(state, name, detail)]


# ---------------------------------------------------------------- 断言小工具
def check(name: str, cond: bool, detail: str = "") -> bool:
    state = "PASS" if cond else "FAIL"
    RESULTS.append((state, name, detail))
    print("[%s] %-38s %s" % (state, name, detail))
    return bool(cond)


def eq(name: str, got, want) -> bool:
    if got == want:
        return check(name, True, "")
    return check(name, False, "got=%r want=%r" % (got, want))


# ---------------------------------------------------------------- 造数据
DICT_MAIN = (
    "| name | unit | type | key |\n"
    "| --- | --- | --- | --- |\n"
    "| sample_id | | text | yes |\n"
    "| ph | | number | |\n"
    "| nitrate_mgL | mg/L | number | |\n"
    "| operator | | text | |\n"
    "| weather | | text | |\n"
)

MAIN_CSV = (
    "sample_id,ph,nitrate_mgL\n"
    "S-01,7.2,4.8\n"
    "S-02,6.8,5.1\n"
    "S-03,7.4,3.2\n"
    "S-04,6.9,6.0\n"
)

SAMPLER_CSV = (
    "sample_id,operator,weather\n"
    "S-01,Liu,clear\n"
    "S-03,Wang,rain\n"
    "S-09,Zhao,snow\n"
)


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    return path


def read_text(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def csv_rows(path: Path):
    """→ list[list[str]]（含表头行）；读不到返回 []。"""
    try:
        return [row for row in csv.reader(io.StringIO(read_text(path), newline=""))]
    except Exception:
        return []


def data_rows(path: Path) -> int:
    rows = csv_rows(path)
    return max(0, len(rows) - 1)


def dir_files(base: Path):
    try:
        return sorted(p.name for p in base.iterdir() if p.is_file())
    except Exception:
        return []


def prepare(root: Path, tag: str, files: dict) -> tuple:
    """落地 input 目录 → discover → clean → 写出 cleaned.csv（模拟 run_skill 第 3 步）。"""
    d = root / tag / "input"
    d.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        write(d / name, text)
    inp = cio.discover(d)
    res = engine.clean(inp)
    out = root / tag / "out"
    out.mkdir(parents=True, exist_ok=True)
    write(out / "cleaned.csv", report.cleaned_csv(res))
    return inp, res, out


# ---------------------------------------------------------------- 场景 ①
def case_same_header(root: Path) -> None:
    inp, res, out = prepare(
        root,
        "same_header",
        {
            "main.csv": "sample_id,ph\nS-01,7.2\nS-02,6.8\n",
            "main2.csv": "sample_id,ph\nS-03,7.4\nS-04,6.9\n",
            "data_dictionary.md": "| name | unit | type | key |\n| --- | --- | --- | --- |\n"
                                  "| sample_id | | text | yes |\n| ph | | number | |\n",
        },
    )
    before = (out / "cleaned.csv").read_bytes()
    mt = multitable.extend(inp, res, out, {})
    joined = [p.name for p in out.iterdir() if p.name.startswith("cleaned_")] if out.is_dir() else []

    eq("same_header.tables_in", len(inp.tables), 2)
    eq("same_header.engine_merged_rows", len(res.rows), 4)          # 两表已由 engine 合并
    eq("same_header.mt_empty", (mt["tables"], mt["artifacts"], mt["join_report"]), ([], {}, {}))
    eq("same_header.mt_no_notes", mt["notes"], [])
    eq("same_header.no_extra_csv", joined, [])                      # 未生成 cleaned_*.csv
    eq("same_header.no_join_report", (out / "join_report.json").exists(), False)
    eq("same_header.cleaned_untouched", (out / "cleaned.csv").read_bytes(), before)
    eq("same_header.header_width", len(res.header), 2)


# ---------------------------------------------------------------- 场景 ②
def case_join(root: Path, tag: str = "join") -> tuple:
    inp, res, out = prepare(
        root,
        tag,
        {
            "main.csv": MAIN_CSV,
            "sampler.csv": SAMPLER_CSV,
            "data_dictionary.md": DICT_MAIN,
        },
    )
    before_rows = len(res.rows)
    before_cols = len(res.header)
    before_bytes = (out / "cleaned.csv").read_bytes()
    mt = multitable.extend(inp, res, out, report.collect_numbers(inp, res))
    return inp, res, out, mt, before_rows, before_cols, before_bytes


def case_join_asserts(root: Path) -> None:
    inp, res, out, mt, before_rows, before_cols, before_bytes = case_join(root)
    jr = mt["join_report"]
    written = csv_rows(out / "cleaned.csv")

    eq("join.secondary_count", len(mt["tables"]), 1)
    rec = mt["tables"][0] if mt["tables"] else {}
    eq("join.record_file", rec.get("file"), "sampler.csv")
    eq("join.record_rows", (rec.get("rows_in"), rec.get("rows_out")), (3, 3))
    eq("join.record_key_fields", rec.get("key_fields"), ["sample_id"])
    eq("join.record_columns", rec.get("columns"), 3)

    eq("join.rows_unchanged", len(res.rows), before_rows)           # 左连接不增行
    eq("join.rows_on_disk", max(0, len(written) - 1), before_rows)
    eq("join.cols_added", len(res.header) - before_cols, 2)
    eq("join.header", res.header, ["sample_id", "ph", "nitrate_mgL", "operator", "weather"])
    eq("join.csv_header", written[0] if written else [], res.header)
    eq("join.row_width_ok", all(len(r) == len(res.header) for r in written), True)
    eq("join.row_width_in_mem", all(len(r) == len(res.header) for r in res.rows), True)

    eq("join.report_status", jr.get("status"), "joined")
    eq("join.report_key", jr.get("key"), "sample_id")
    eq("join.report_matched", jr.get("matched"), 2)
    eq("join.report_unmatched_right", jr.get("unmatched_right"), 1)
    eq("join.report_rows_left", jr.get("rows_left"), before_rows)
    eq("join.report_added_columns", jr.get("added_columns"), ["operator", "weather"])
    eq("join.report_tables_joined", jr.get("tables_joined"), 1)
    eq("join.report_columns_after", jr.get("columns_after"), len(res.header))

    got = {row[0]: row for row in written[1:]}
    row_s01 = got.get("S-01", [""] * 5)
    row_s03 = got.get("S-03", [""] * 5)
    row_s02 = got.get("S-02", [""] * 5)
    row_s04 = got.get("S-04", [""] * 5)
    eq("join.value_matched", [row_s01[3], row_s01[4]], ["Liu", "clear"])
    eq("join.value_matched2", [row_s03[3], row_s03[4]], ["Wang", "rain"])
    eq("join.value_unmatched_blank", [row_s02[3], row_s04[4]], ["", ""])

    eq("join.artifacts", sorted(mt["artifacts"].keys()), ["cleaned_sampler", "join_report"])
    eq("join.secondary_rows_on_disk", data_rows(out / "cleaned_sampler.csv"), 3)
    eq("join.json_exists", (out / "join_report.json").exists(), True)
    eq("join.cleaned_not_old", (out / "cleaned.csv").read_bytes() != before_bytes, True)
    eq("join.cleaned_matches_res", (out / "cleaned.csv").read_bytes(), report.cleaned_csv(res).encode("utf-8"))
    eq("join.no_crlf", b"\r" in (out / "cleaned.csv").read_bytes(), False)
    eq("join.no_bom", (out / "cleaned.csv").read_bytes()[:3] == b"\xef\xbb\xbf", False)

    # 新增列必须登记进状态计数/字段清单，否则 report 的 A04（行×列）回算对不上
    st = res.status_values or {}
    eq("join.status_keys_match_header", sorted(st.keys()), sorted(res.header))
    eq("join.status_total", sum(sum(v.values()) for v in st.values()), len(res.rows) * len(res.header))
    eq("join.status_new_col_missing", (st.get("operator") or {}).get("MISSING"), 2)
    eq("join.field_issues_rows", len(res.field_issues or []), len(res.header))


# ---------------------------------------------------------------- 场景 ③
def case_no_key(root: Path) -> None:
    inp, res, out = prepare(
        root,
        "no_key",
        {
            "main.csv": MAIN_CSV,
            "notes.csv": "note_id,comment\nN-1,alpha\nN-2,beta\n",
            "data_dictionary.md": DICT_MAIN,
        },
    )
    before = (out / "cleaned.csv").read_bytes()
    cols_before = len(res.header)
    mt = multitable.extend(inp, res, out, {})
    jr = mt["join_report"]

    eq("no_key.secondary_count", len(mt["tables"]), 1)
    rec = mt["tables"][0] if mt["tables"] else {}
    eq("no_key.record_file", rec.get("file"), "notes.csv")
    eq("no_key.record_key_fields", rec.get("key_fields"), [])
    eq("no_key.status", jr.get("status"), "no_key")
    eq("no_key.tables_joined", jr.get("tables_joined"), 0)
    eq("no_key.added_columns", jr.get("added_columns"), [])
    eq("no_key.matched", jr.get("matched"), 0)
    eq("no_key.not_joined", len(res.header), cols_before)
    eq("no_key.main_untouched", (out / "cleaned.csv").read_bytes(), before)
    eq("no_key.secondary_saved", data_rows(out / "cleaned_notes.csv"), 2)
    eq("no_key.artifacts", sorted(mt["artifacts"].keys()), ["cleaned_notes", "join_report"])
    eq("no_key.join_report_written", (out / "join_report.json").exists(), True)


# ---------------------------------------------------------------- 场景 ④
def case_cap(root: Path) -> None:
    files = {"main.csv": MAIN_CSV, "data_dictionary.md": DICT_MAIN}
    for i in range(1, 6):
        files["extra%d.csv" % i] = "other%d_id,value\nX-%d,%d\n" % (i, i, i)
    inp, res, out = prepare(root, "cap", files)
    mt = multitable.extend(inp, res, out, {})
    notes = " ".join(mt["notes"])

    eq("cap.tables_processed", len(mt["tables"]), multitable.MAX_TABLES)
    eq("cap.notes_cap", "TABLE_CAP" in notes, True)
    eq("cap.files_sorted", [t["file"] for t in mt["tables"]],
       ["extra1.csv", "extra2.csv", "extra3.csv", "extra4.csv"])
    eq("cap.rows_left", len(res.rows), 4)


# ---------------------------------------------------------------- 场景 ⑤
def case_determinism(root: Path) -> None:
    _i1, _r1, out_a, _m1, _br, _bc, _bb = case_join(root, "det_a")
    _i2, _r2, out_b, _m2, _br2, _bc2, _bb2 = case_join(root, "det_b")
    names = ("cleaned.csv", "cleaned_sampler.csv", "join_report.json")
    same = []
    diff = []
    for name in names:
        a = (out_a / name).read_bytes() if (out_a / name).is_file() else b""
        b = (out_b / name).read_bytes() if (out_b / name).is_file() else b""
        (same if a == b and a else diff).append(name)
    eq("det.products_present", sorted(same), sorted(names))
    eq("det.bytes_identical", diff, [])


# ---------------------------------------------------------------- 场景 ⑥
def case_robust(root: Path) -> None:
    safe = True
    detail = ""
    try:
        empty = multitable.extend(None, None, root / "robust" / "out", None)
        safe = isinstance(empty, dict) and empty.get("tables") == [] and empty.get("artifacts") == {}
        detail = "res=None → %r" % (empty,)
    except Exception as exc:  # noqa: BLE001 - 测试就是要抓这个
        safe, detail = False, "%s: %s" % (type(exc).__name__, exc)
    check("robust.no_raise_on_none", safe, detail)

    inp, res, out = prepare(
        root,
        "robust_ok",
        {"main.csv": MAIN_CSV, "sampler.csv": SAMPLER_CSV, "data_dictionary.md": DICT_MAIN},
    )
    safe2, detail2 = True, ""
    try:
        mt = multitable.extend(inp, res, out / "nested" / "deep", {})
        safe2 = (out / "nested" / "deep" / "cleaned_sampler.csv").exists() and mt["join_report"].get("status") == "joined"
        detail2 = "out_dir 自动建目录 → status=%r" % (mt["join_report"].get("status"),)
    except Exception as exc:  # noqa: BLE001
        safe2, detail2 = False, "%s: %s" % (type(exc).__name__, exc)
    check("robust.out_dir_created", safe2, detail2)


# ---------------------------------------------------------------- main
def main(argv) -> int:
    keep = "--keep" in argv
    shutil.rmtree(TMP, ignore_errors=True)
    TMP.mkdir(parents=True, exist_ok=True)
    print("TMP = %s" % TMP)
    try:
        case_same_header(TMP)
        case_join_asserts(TMP)
        case_no_key(TMP)
        case_cap(TMP)
        case_determinism(TMP)
        case_robust(TMP)
    except Exception as exc:  # noqa: BLE001 - 测试脚本自身异常也落成 FAIL
        check("harness.no_crash", False, "%s: %s" % (type(exc).__name__, exc))
        print(traceback.format_exc())

    n_pass = sum(1 for s, _n, _d in RESULTS if s == "PASS")
    n_fail = sum(1 for s, _n, _d in RESULTS if s == "FAIL")
    if n_fail:
        print("FAILED:")
        for s, n, d in RESULTS:
            if s == "FAIL":
                print("  - %s %s" % (n, d))
    if keep:
        print("KEEP tmp: %s" % TMP)
    else:
        shutil.rmtree(TMP, ignore_errors=True)
    print("MTEST pass=%d fail=%d" % (n_pass, n_fail))
    return 0 if n_fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
