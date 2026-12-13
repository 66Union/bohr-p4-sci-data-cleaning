#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_xlsx.py --- cleaning/io.py 的 xlsx 读取自测（纯标准库，自己用 zipfile 造样本）。

用法
    python -B c2/skill/scripts/tests/test_xlsx.py
    python -B c2/skill/scripts/tests/test_xlsx.py --keep     # 保留临时 xlsx 便于复查

覆盖
    1. 普通字符串 + 数值（sharedStrings / inlineStr / t="b" / 公式取 <v> 缓存值）
    2. 日期样式（内置 numFmtId=14、自定义 164 "yyyy年m月d日"、以及 hh:mm:ss 不误转）
    3. 空行 / 缺行 / 合并单元格 / 稀疏真实行号（2,3,4,5,6）
    4. workbook.xml 的 r:id → rels 映射（没有 sheet1.xml 的情况）
    5. 坏 zip / 非 xlsx / 无工作表的 zip / 不存在的路径：不抛异常且给 warning
    6. discover()：.xlsx 收成 Table（encoding="xlsx"、delimiter="\t"、未降级），.xls 继续降级

退出码 0=全过，1=有 FAIL。最后一行固定打印 `XLSXTEST pass=N fail=M`。
"""

from __future__ import annotations

import shutil
import sys
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent      # c2/tests
C2 = HERE.parent                            # c2
SCRIPTS = C2 / "skill" / "scripts"          # c2/skill/scripts
TMP = C2 / "scratch" / "xlsx-test"

sys.path.insert(0, str(SCRIPTS))

from cleaning import io as cio  # noqa: E402

NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
RNS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_RNS = "http://schemas.openxmlformats.org/package/2006/relationships"

RESULTS = []  # [(state, name, detail)]


# ---------------------------------------------------------------- 断言小工具
def check(name: str, cond: bool, detail: str = "") -> bool:
    state = "PASS" if cond else "FAIL"
    RESULTS.append((state, name, detail))
    print("[%s] %-34s %s" % (state, name, detail))
    return bool(cond)


def eq(name: str, got, want) -> bool:
    if got == want:
        return check(name, True, "")
    return check(name, False, "got=%r want=%r" % (got, want))


def safe_read(path: Path):
    """调 read_xlsx，把「抛异常」变成可断言的返回值。"""
    try:
        return cio.read_xlsx(path), ""
    except Exception as exc:  # noqa: BLE001 - 测试就是要抓这个
        return None, "%s: %s" % (type(exc).__name__, exc)


# ---------------------------------------------------------------- 造 xlsx
def _sheet_xml(rows: list, tail: str = "") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="%s"><sheetData>%s</sheetData>%s</worksheet>' % (NS, "".join(rows), tail)
    )


def _shared_xml(items: list) -> str:
    body = "".join(
        '<si><t xml:space="preserve">%s</t></si>' % escape(str(x)) for x in items
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="%s" count="%d" uniqueCount="%d">%s</sst>'
        % (NS, len(items), len(items), body)
    )


def _styles_xml(date_code: str = 'yyyy"年"m"月"d"日"', time_code: str = "hh:mm:ss") -> str:
    """cellXfs: 0=普通, 1=内置日期 14, 2=自定义日期 164, 3=自定义时间 165。"""
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="%s">'
        '<numFmts count="2">'
        '<numFmt numFmtId="164" formatCode="%s"/>'
        '<numFmt numFmtId="165" formatCode="%s"/>'
        "</numFmts>"
        '<cellStyleXfs count="1"><xf numFmtId="0"/></cellStyleXfs>'
        '<cellXfs count="4">'
        '<xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="164"/><xf numFmtId="165"/>'
        "</cellXfs>"
        "</styleSheet>" % (NS, escape(date_code, {'"': "&quot;"}), escape(time_code))
    )


_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    '<Override PartName="/xl/worksheets/sheet1.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    '<Override PartName="/xl/styles.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
    "</Types>"
)

_ROOT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="%s">'
    '<Relationship Id="rId1" Type="%s/officeDocument" Target="xl/workbook.xml"/>'
    "</Relationships>" % (PKG_RNS, RNS)
)


def _workbook_xml(sheet_name: str = "Sheet1", rid: str = "rId1") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="%s" xmlns:r="%s">'
        '<sheets><sheet name="%s" sheetId="1" r:id="%s"/></sheets>'
        "</workbook>" % (NS, RNS, escape(sheet_name), rid)
    )


def _workbook_rels(sheet_target: str = "worksheets/sheet1.xml", rid: str = "rId1") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="%s">'
        '<Relationship Id="%s" Type="%s/worksheet" Target="%s"/>'
        '<Relationship Id="rId99" Type="%s/styles" Target="styles.xml"/>'
        "</Relationships>" % (PKG_RNS, rid, RNS, sheet_target, RNS)
    )


def write_zip(path: Path, parts: list) -> None:
    """固定 ZipInfo 时间戳，产物可复现。"""
    with zipfile.ZipFile(str(path), "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in parts:
            info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data.encode("utf-8"))


def make_xlsx(path: Path, rows: list, shared: list = None, styles: str = None,
              sheet_name: str = "Sheet1", sheet_part: str = "xl/worksheets/sheet1.xml",
              rid: str = "rId1", tail: str = "") -> None:
    parts = [
        ("[Content_Types].xml", _CONTENT_TYPES),
        ("_rels/.rels", _ROOT_RELS),
        ("xl/workbook.xml", _workbook_xml(sheet_name, rid)),
        ("xl/_rels/workbook.xml.rels", _workbook_rels(sheet_part.replace("xl/", ""), rid)),
        (sheet_part, _sheet_xml(rows, tail)),
        ("xl/styles.xml", styles if styles is not None else
         '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
         '<styleSheet xmlns="%s"><cellXfs count="1"><xf numFmtId="0"/></cellXfs></styleSheet>' % NS),
    ]
    if shared is not None:
        parts.append(("xl/sharedStrings.xml", _shared_xml(shared)))
    write_zip(path, parts)


# ---------------------------------------------------------------- 用例
def case_plain(d: Path) -> None:
    """普通字符串 + 数值 + inlineStr + 布尔 + 公式缓存值。"""
    p = d / "plain.xlsx"
    shared = ["sample_id", "ph", "flag", "S-001"]
    rows = [
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c>'
        '<c r="C1" t="s"><v>2</v></c></row>',
        '<row r="2"><c r="A2" t="s"><v>3</v></c><c r="B2"><v>7.25</v></c>'
        '<c r="C2" t="inlineStr"><is><t>ok</t></is></c></row>',
        '<row r="3"><c r="A3"><v>42</v></c><c r="B3"><v>8</v></c>'
        '<c r="C3" t="b"><v>1</v></c></row>',
        '<row r="4"><c r="A4"><v>43</v></c><c r="B4"><f>4+5</f><v>9</v></c>'
        '<c r="C4" t="b"><v>0</v></c></row>',
    ]
    make_xlsx(p, rows, shared=shared)
    (h, r, o, w), err = safe_read(p)
    eq("plain.no_exception", err, "")
    eq("plain.header", h, ["sample_id", "ph", "flag"])
    eq("plain.rows", r, [["S-001", "7.25", "ok"], ["42", "8", "TRUE"], ["43", "9", "FALSE"]])
    eq("plain.offsets", o, [2, 3, 4])
    eq("plain.warn", w, "")


def case_dates(d: Path) -> None:
    """内置 14 / 自定义 164 日期样式 → YYYY-MM-DD；hh:mm:ss 不误转。"""
    p = d / "dates.xlsx"
    rows = [
        '<row r="1"><c r="A1" t="inlineStr"><is><t>sample_id</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>sampled_on</t></is></c>'
        '<c r="C1" t="inlineStr"><is><t>qc_date</t></is></c>'
        '<c r="D1" t="inlineStr"><is><t>value</t></is></c>'
        '<c r="E1" t="inlineStr"><is><t>clock</t></is></c></row>',
        '<row r="2"><c r="A2" t="inlineStr"><is><t>S-9</t></is></c>'
        '<c r="B2" s="2"><v>45356</v></c>'      # 自定义日期 164 -> 2024-03-05
        '<c r="C2" s="1"><v>45292</v></c>'      # 内置日期 14   -> 2024-01-01
        '<c r="D2" s="0"><v>12.5</v></c>'       # 普通数值不动
        '<c r="E2" s="3"><v>0.5</v></c></row>',  # 时间样式：不按日期转
    ]
    make_xlsx(p, rows, styles=_styles_xml())
    (h, r, o, w), err = safe_read(p)
    eq("dates.no_exception", err, "")
    eq("dates.header", h, ["sample_id", "sampled_on", "qc_date", "value", "clock"])
    eq("dates.rows", r, [["S-9", "2024-03-05", "2024-01-01", "12.5", "0.5"]])
    eq("dates.offsets", o, [2])
    eq("dates.warn", w, "")


def case_empty_merged(d: Path) -> None:
    """空行 / 缺行 / 合并单元格（只留左上角）/ 稀疏真实行号。"""
    p = d / "gaps.xlsx"
    rows = [
        '<row r="1"><c r="A1" t="inlineStr"><is><t>id</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>site</t></is></c>'
        '<c r="C1" t="inlineStr"><is><t>value</t></is></c></row>',
        '<row r="2"><c r="A2"><v>1</v></c>'
        '<c r="B2" t="inlineStr"><is><t>R1</t></is></c></row>',   # C2 在合并区里，缺 <c>
        '<row r="4"><c r="A4"><v>3</v></c><c r="C4"><v>9</v></c></row>',  # 整行 r=3 缺失
        '<row r="5"/>',                                          # 空行元素
        '<row r="6"><c r="A6"><v>5</v></c>'
        '<c r="B6" t="inlineStr"><is><t>R3</t></is></c><c r="C6"/></row>',
    ]
    tail = '<mergeCells count="1"><mergeCell ref="B2:C2"/></mergeCells>'
    make_xlsx(p, rows, tail=tail)
    (h, r, o, w), err = safe_read(p)
    eq("gaps.no_exception", err, "")
    eq("gaps.header", h, ["id", "site", "value"])
    eq("gaps.offsets", o, [2, 3, 4, 5, 6])
    eq("gaps.rows", r, [
        ["1", "R1", ""],
        ["", "", ""],
        ["3", "", "9"],
        ["", "", ""],
        ["5", "R3", ""],
    ])
    eq("gaps.width_uniform", [len(x) for x in r], [3, 3, 3, 3, 3])
    eq("gaps.warn", w, "")


def case_rid_sheet(d: Path) -> None:
    """没有 sheet1.xml：按 workbook.xml 第一个 sheet 的 r:id → rels 找表。"""
    p = d / "rid.xlsx"
    rows = [
        '<row r="3"><c r="A3" t="inlineStr"><is><t>only</t></is></c></row>',
        '<row r="4"><c r="A4"><v>1</v></c></row>',
    ]
    make_xlsx(p, rows, sheet_part="xl/worksheets/sheet9.xml", rid="rId7")
    (h, r, o, w), err = safe_read(p)
    eq("rid.no_exception", err, "")
    eq("rid.header", h, ["only"])
    eq("rid.rows", r, [["1"]])
    eq("rid.offsets", o, [4])       # 表头在真实第 3 行
    eq("rid.warn", w, "")


def case_broken(d: Path) -> None:
    """坏 zip / 纯文本 / 无工作表的 zip / 不存在的路径：都不抛异常且给 warning。"""
    bad = d / "broken.xlsx"
    bad.write_bytes(b"PK\x03\x04 this is not really a zip" + b"\x00" * 64)
    (h, r, o, w), err = safe_read(bad)
    eq("badzip.no_exception", err, "")
    check("badzip.empty", (h, r, o) == ([], [], []), "header=%r rows=%r" % (h, r))
    check("badzip.warning", bool(w), "warn=%r" % (w,))

    txt = d / "plaintext.xlsx"
    txt.write_text("a,b\n1,2\n", encoding="utf-8")
    (h, r, o, w), err = safe_read(txt)
    eq("text.no_exception", err, "")
    check("text.warning", (h, r, o) == ([], [], []) and bool(w), "warn=%r" % (w,))

    nosheet = d / "nosheet.xlsx"
    write_zip(nosheet, [("hello.txt", "hi")])
    (h, r, o, w), err = safe_read(nosheet)
    eq("nosheet.no_exception", err, "")
    check("nosheet.warning", (h, r, o) == ([], [], []) and bool(w), "warn=%r" % (w,))

    missing = d / "missing.xlsx"
    (h, r, o, w), err = safe_read(missing)
    eq("missing.no_exception", err, "")
    check("missing.warning", (h, r, o) == ([], [], []) and bool(w), "warn=%r" % (w,))


def case_discover(root: Path) -> None:
    """discover()：xlsx 进 tables（encoding=xlsx / delimiter=\\t / 未降级），.xls 仍降级。"""
    d = root / "discover_input"
    d.mkdir(parents=True, exist_ok=True)
    rows = [
        '<row r="1"><c r="A1" t="inlineStr"><is><t>sample_id</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>ph</t></is></c></row>',
        '<row r="2"><c r="A2" t="inlineStr"><is><t>S-1</t></is></c>'
        '<c r="B2"><v>7.1</v></c></row>',
        '<row r="3"><c r="A3" t="inlineStr"><is><t>S-2</t></is></c>'
        '<c r="B3"><v>7.4</v></c></row>',
    ]
    make_xlsx(d / "measurements.xlsx", rows)
    (d / "legacy.xls").write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1old biff")

    try:
        inp = cio.discover(d)
    except Exception as exc:  # noqa: BLE001
        check("discover.no_exception", False, "%s: %s" % (type(exc).__name__, exc))
        return
    check("discover.no_exception", True)
    eq("discover.table_names", [t.name for t in inp.tables], ["measurements.xlsx"])
    t = inp.tables[0] if inp.tables else None
    eq("discover.encoding", t.encoding if t else None, "xlsx")
    eq("discover.delimiter", t.delimiter if t else None, "\t")
    eq("discover.encoding_degraded", t.encoding_degraded if t else None, False)
    eq("discover.header", t.header if t else None, ["sample_id", "ph"])
    eq("discover.rows", t.rows if t else None, [["S-1", "7.1"], ["S-2", "7.4"]])
    eq("discover.line_offsets", t.line_offsets if t else None, [2, 3])
    eq("discover.header_raw", getattr(t, "header_raw", None) if t else None, ["sample_id", "ph"])
    check("discover.xls_degraded",
          any("legacy.xls" in w and "UNSUPPORTED_FORMAT" in w for w in inp.warnings),
          "warnings=%s" % [w[:40] for w in inp.warnings][:6])
    check("discover.xlsx_not_degraded",
          not any("measurements.xlsx" in w and "UNSUPPORTED_FORMAT" in w for w in inp.warnings))

    d2 = root / "discover_bad"
    d2.mkdir(parents=True, exist_ok=True)
    (d2 / "broken.xlsx").write_bytes(b"not a zip at all")
    try:
        inp2 = cio.discover(d2)
        check("discover.bad_no_exception", True)
        check("discover.bad_degrades",
              not inp2.tables and any("broken.xlsx" in w and "UNSUPPORTED_FORMAT" in w for w in inp2.warnings),
              "tables=%d" % len(inp2.tables))
    except Exception as exc:  # noqa: BLE001
        check("discover.bad_no_exception", False, "%s: %s" % (type(exc).__name__, exc))


# ---------------------------------------------------------------- main
def main(argv: list) -> int:
    keep = "--keep" in argv
    shutil.rmtree(TMP, ignore_errors=True)
    TMP.mkdir(parents=True, exist_ok=True)
    print("TMP = %s" % TMP)
    try:
        case_plain(TMP)
        case_dates(TMP)
        case_empty_merged(TMP)
        case_rid_sheet(TMP)
        case_broken(TMP)
        case_discover(TMP)
    except Exception as exc:  # noqa: BLE001 - 测试脚本自身异常也要落成 FAIL
        check("harness.no_crash", False, "%s: %s" % (type(exc).__name__, exc))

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
    print("XLSXTEST pass=%d fail=%d" % (n_pass, n_fail))
    return 0 if n_fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
