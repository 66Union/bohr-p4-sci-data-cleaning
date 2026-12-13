"""cleaning/io.py --- 输入发现 / 解码 / 解析。

契约见 references/INTERFACE.md §1：纯 Python 3 标准库，无网络，不抛异常，
所有输出确定性（不依赖 cwd，不依赖 time/random/hash 顺序）。

对外：
    discover(input_dir, case_path=None) -> Inputs
    read_text_any(path) -> (text, encoding_used, degraded)
    sniff_delimiter(sample) -> str
    parse_dictionary(text) -> list[FieldSpec]
    parse_qc_rules(paths, fields) -> dict
    parse_workorder(text) -> list[dict]
    infer_fields(header) -> list[FieldSpec]
"""

from __future__ import annotations

import csv
import datetime
import io as _io
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "FieldSpec",
    "Table",
    "Inputs",
    "discover",
    "read_text_any",
    "read_table",
    "read_xlsx",
    "decode_bytes",
    "sniff_delimiter",
    "parse_dictionary",
    "parse_qc_rules",
    "parse_workorder",
    "infer_fields",
    "strip_invisible",
    "normalize_spaces",
    "fullwidth_to_halfwidth",
    "repair_mojibake",
    "clean_header_cell",
]

# --------------------------------------------------------------------------
# 字符表
# --------------------------------------------------------------------------

_CTRL = "".join(chr(c) for c in list(range(0x00, 0x09)) + [0x0B, 0x0C] + list(range(0x0E, 0x20)) + [0x7F])
_INVISIBLE_CHARS = (
    "\ufeff"
    "\u200b\u200c\u200d\u200e\u200f\u2060\u2061\u2062\u2063\u180e\u00ad\ufffd"
) + _CTRL
_INVISIBLE_TABLE = {ord(c): None for c in _INVISIBLE_CHARS}

_SPACE_CHARS = (
    "\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f"
)
_SPACE_TABLE = {ord(c): " " for c in _SPACE_CHARS}

# 全角 U+FF01..U+FF5E 与 U+3000（全角空格）→ 半角
_FULLWIDTH_TABLE = {c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)}
_FULLWIDTH_TABLE[0x3000] = 0x20

# 同形标点（存储层注入的 Unicode 变体）
_LOOKALIKE_TABLE = {
    0x2212: "-",  # MINUS SIGN
    0x2010: "-",  # HYPHEN
    0x2011: "-",  # NON-BREAKING HYPHEN
    0x2012: "-",
    0x2013: "-",  # EN DASH
    0x2014: "-",  # EM DASH
    0xFF0E: ".",  # FULLWIDTH FULL STOP
    0xFF0C: ",",  # FULLWIDTH COMMA
    0xFF0F: "/",
    0xFF05: "%",
    0xB5: "u",  # MICRO SIGN µ -> u（仅用于单位归一，不动原文）
}

_MOJIBAKE_HINTS = "ÃÂÄÅÆÇÐÑØÙÚÛÜÝÞßàáâãäåæçèéêëìíîïðñòóôõö÷øùúûüýþÿ渭锟斤拷"
_MOJIBAKE_SET = frozenset(_MOJIBAKE_HINTS)
_CJK_ANY = re.compile("[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_LATIN1_ONLY = re.compile("^[\t\n\r\x20-\x7e\u00a0-\u00ff]*$")

DATA_SUFFIXES = (".csv", ".tsv", ".tab", ".psv", ".txt", ".dat")
SHEET_SUFFIXES = (".xlsx", ".xls", ".xlsm", ".xlsb", ".ods")
# 纯标准库能解的是 OOXML 容器（xlsx / xlsm 同一套 zip+XML 结构）；.xls(BIFF) / .xlsb / .ods 不尝试
XLSX_SUFFIXES = (".xlsx", ".xlsm")
TEXT_MATERIAL_SUFFIXES = (".md", ".txt", ".json", ".yaml", ".yml", ".tsv", ".csv")

_DICT_HINTS = ("dictionary", "dict", "datadict", "data_dictionary", "schema", "fields", "数据字典", "字段说明", "变量说明", "字段定义")
_WORKORDER_HINTS = ("workorder", "work_order", "work-order", "cleaning_ticket", "ticket", "instruction", "instruction_list", "工单", "清洗工单", "任务单", "清洗要求")
_QC_HINTS = ("qc", "quality_rule", "quality_rules", "cleaning_rule", "cleaning_rules", "rules", "limits", "ranges", "unit_rules", "unit_rules_and_qc", "质控", "质量规则", "单位规则", "清洗规则")
_TASK_HINTS = ("task", "任务说明", "readme")


# --------------------------------------------------------------------------
# 数据结构（contract-literal）
# --------------------------------------------------------------------------


@dataclass
class FieldSpec:
    name: str
    raw_header: str
    unit: Optional[str]
    type: str
    lo: Optional[float]
    hi: Optional[float]
    missing_tokens: List[str]
    is_key: bool
    description: str
    quote: str


@dataclass
class Table:
    path: Path
    name: str
    encoding: str
    encoding_degraded: bool
    delimiter: str
    header: List[str]
    rows: List[List[str]]
    line_offsets: List[int]
    # 附加（可缺省）：表头原文，供 F2/F6 表头修复留痕；契约字段全部保留
    header_raw: Optional[List[str]] = None


@dataclass
class Inputs:
    root: Path
    case: dict
    case_id: str
    task_md: str
    tables: List[Table]
    fields: List[FieldSpec]
    qc: dict
    workorder: List[dict]
    dictionary_path: Optional[Path]
    qc_paths: List[Path]
    workorder_path: Optional[Path]
    warnings: List[str]


# --------------------------------------------------------------------------
# 文本工具
# --------------------------------------------------------------------------


def strip_invisible(s: str) -> str:
    """删除零宽/不可见字符与 U+FFFD。"""
    try:
        if not s:
            return ""
        return s.translate(_INVISIBLE_TABLE)
    except Exception:
        return s or ""


def normalize_spaces(s: str) -> str:
    """各类 Unicode 空白 → 普通空格（不含换行/制表）。"""
    try:
        return s.translate(_SPACE_TABLE)
    except Exception:
        return s


def fullwidth_to_halfwidth(s: str) -> str:
    """全角 ASCII 与全角空格 → 半角。"""
    try:
        return s.translate(_FULLWIDTH_TABLE)
    except Exception:
        return s


def normalize_unit_token(s: str) -> str:
    """单位文本归一：µ/μ→u、去空白、去全角、去 ^/·/*、l-1→/l，大小写保留。"""
    try:
        u = fullwidth_to_halfwidth(strip_invisible(normalize_spaces(s))).strip()
        u = u.replace("\u03bc", "u").replace("\u00b5", "u")
        u = u.replace("\u00b7", "").replace("*", "").replace("^", "")
        u = u.replace("\u207b\u00b9", "-1").replace("\u00b9", "1")
        u = u.replace(" ", "")
        low = u.lower()
        low = low.replace("l-1", "/l").replace("l1", "/l")
        low = low.replace("//", "/")
        return low
    except Exception:
        return ""


def _mojibake_score(s: str) -> int:
    try:
        return sum(1 for ch in s if ch in _MOJIBAKE_SET)
    except Exception:
        return 0


def repair_mojibake(text: str) -> Tuple[str, bool]:
    """还原「UTF-8 字节被当作 GBK 解码」的乱码（µg/mL → 渭g/mL）。

    判据（四道闸，全部满足才替换）：
      1. 原文含 CJK 字符；2. gb18030 回编码 → utf-8 严格解码成功且不等于原文；
      3. 还原结果不含 CJK；4. 还原结果只由 ASCII 与 Latin-1 补区（U+00A0–U+00FF）组成。
    这样只修「符号被错码」这一类注入故障，不会把正常中文改成拉丁字母。
    """
    try:
        if not text:
            return text, False
        if not _CJK_ANY.search(text):
            return text, False
        fixed = text.encode("gb18030", errors="strict").decode("utf-8", errors="strict")
        if not fixed or fixed == text:
            return text, False
        if _CJK_ANY.search(fixed):
            return text, False
        if not _LATIN1_ONLY.match(fixed):
            return text, False
        return fixed, True
    except Exception:
        pass
    return text, False


def clean_header_cell(s: str) -> str:
    """表头单元格清洗：BOM/不可见字符删除、markdown 装饰符（` * **）剥离、空白归一、strip。"""
    try:
        t = normalize_spaces(strip_invisible(str(s))).strip()
        t = t.strip("`").strip()
        t = t.replace("**", "").replace("__", "").strip("`").strip()
        return t
    except Exception:
        return ""


def decode_bytes(data: bytes) -> Tuple[str, str, bool]:
    """utf-8-sig → utf-8 → gb18030 → latin-1。返回 (text, encoding, degraded)。"""
    if data is None:
        return "", "utf-8", True
    try:
        if data[:3] == b"\xef\xbb\xbf":
            try:
                return data.decode("utf-8-sig"), "utf-8-sig", False
            except Exception:
                pass
        for enc, degraded in (("utf-8", False), ("gb18030", True), ("latin-1", True)):
            try:
                return data.decode(enc), enc, degraded
            except (UnicodeDecodeError, LookupError):
                continue
        return data.decode("latin-1", "replace"), "latin-1", True
    except Exception:
        return "", "latin-1", True


def read_text_any(path: Path) -> Tuple[str, str, bool]:
    """读文本并报告实际编码；失败返回 ("", "utf-8", True)。"""
    try:
        p = Path(path)
        data = p.read_bytes()
    except Exception:
        return "", "utf-8", True
    return decode_bytes(data)


# --------------------------------------------------------------------------
# 分隔符 / 表解析
# --------------------------------------------------------------------------

_DELIMS = (",", "\t", ";", "|")


def sniff_delimiter(sample: str) -> str:
    """按「众数×一致率」挑分隔符；完全确定（同分取 , 再按候选顺序）。"""
    try:
        if not sample:
            return ","
        lines = [ln for ln in sample.splitlines() if ln.strip()][:20]
        if not lines:
            return ","
        best = ","
        best_score = -1.0
        for d in _DELIMS:
            counts = [ln.count(d) for ln in lines]
            if not any(counts):
                continue
            # 确定性众数：按 (出现次数降序, 数值降序) 排序取首
            mode = sorted(counts, key=lambda c: (-counts.count(c), -c))[0]
            if mode <= 0:
                continue
            consistency = counts.count(mode) / float(len(counts))
            score = float(mode) * consistency
            if score > best_score:
                best, best_score = d, score
        return best
    except Exception:
        return ","


def read_table(path: Path) -> Optional[Table]:
    """读一张表；不可读/非表格返回 None（不抛）。"""
    try:
        p = Path(path)
        text, enc, degraded = read_text_any(p)
        if not text:
            return None
        text2, moj = repair_mojibake(text)
        if moj:
            text, degraded = text2, True
        delim = sniff_delimiter("\n".join(text.splitlines()[:20]))
        if p.suffix.lower() in (".tsv", ".tab", ".psv") and text.count("\t") >= text.count(","):
            delim = "\t"
        reader = csv.reader(_io.StringIO(text, newline=""), delimiter=delim)
        header: List[str] = []
        header_raw: List[str] = []
        rows: List[List[str]] = []
        offsets: List[int] = []
        pending_start = 1
        for rec in reader:
            end = reader.line_num or pending_start
            start = pending_start
            pending_start = end + 1
            if not rec:
                continue  # 纯空行（物理空行）
            if not header:
                header_raw = [str(c) for c in rec]
                header = [clean_header_cell(c) for c in rec]
                continue
            cells = [str(c) for c in rec]
            if len(cells) < len(header):
                cells = cells + [""] * (len(header) - len(cells))
            rows.append(cells)
            offsets.append(start)
        if not header:
            return None
        return Table(
            path=p,
            name=p.name,
            encoding=enc,
            encoding_degraded=bool(degraded or moj),
            delimiter=delim,
            header=header,
            rows=rows,
            line_offsets=offsets,
            header_raw=header_raw,
        )
    except Exception:
        return None


# --------------------------------------------------------------------------
# xlsx / xlsm（OOXML）：纯标准库最小读取
# --------------------------------------------------------------------------
# 只用 zipfile + xml.etree.ElementTree；sharedStrings.xml 与工作表都走 iterparse
# 流式解析（不把 200MB XML 一次 read().decode() 成大字符串）。任何失败都返回空
# 结构 + warning 文本，绝不抛异常。

_XLSX_MAX_COL = 1024            # 整列套格式会造出 XFD 级稀疏单元格：超宽列忽略
_BUILTIN_DATE_FMT = frozenset(tuple(range(14, 23)) + (45, 46, 47))
_FMT_QUOTED = re.compile(r'"[^"]*"')
_FMT_BRACKET = re.compile(r"\[[^\]]*\]")
_FMT_ESCAPED = re.compile(r"\\.")
_LOCAL_CACHE: Dict[str, str] = {}   # '{ns}row' → 'row'：热路径上重复 100 万次，缓存后只剩一次字典查


def _xlsx_local(tag: Any) -> str:
    """'{ns}row' → 'row'（带小缓存，工作表里命名空间标签只有十几种）。"""
    try:
        s = str(tag or "")
        hit = _LOCAL_CACHE.get(s)
        if hit is not None:
            return hit
        v = s.split("}", 1)[1] if s[:1] == "{" else s
        if len(_LOCAL_CACHE) < 64:
            _LOCAL_CACHE[s] = v
        return v
    except Exception:
        return ""


def _xlsx_col_index(ref: Any) -> int:
    """单元格引用 'B12' → 1（0 起）；没有列字母返回 -1。"""
    try:
        n = 0
        letters = 0
        for ch in str(ref or ""):
            if "A" <= ch <= "Z":
                n = n * 26 + (ord(ch) - 64)
            elif "a" <= ch <= "z":
                n = n * 26 + (ord(ch) - 96)
            else:
                break
            letters += 1
        if letters == 0:
            return -1
        return n - 1
    except Exception:
        return -1


def _xlsx_fmt_is_date(code: Any) -> bool:
    """自定义 numFmt 是否日期格式。

    去掉引号字面量、方括号段（[Red] / [$-409] / [h]）与转义字符后，含 y 或 d
    才算日期——hh:mm:ss 这类纯时间格式不含 y/d，仍按数值/文本处理。
    """
    try:
        c = str(code or "")
        if not c:
            return False
        c = _FMT_QUOTED.sub("", c)
        c = _FMT_BRACKET.sub("", c)
        c = _FMT_ESCAPED.sub("", c)
        c = c.lower()
        return ("y" in c) or ("d" in c)
    except Exception:
        return False


def _xlsx_styles(zf: zipfile.ZipFile) -> Tuple[List[str], Dict[str, str]]:
    """→ (cellXfs 每格的 numFmtId, {numFmtId: formatCode})；读不到返回 ([], {})。"""
    xf_ids: List[str] = []
    custom: Dict[str, str] = {}
    try:
        raw = zf.read("xl/styles.xml")
    except Exception:
        return xf_ids, custom
    try:
        root = ET.fromstring(raw)
    except Exception:
        return xf_ids, custom
    try:
        for el in root.iter():
            if _xlsx_local(el.tag) == "numFmt":
                fid = str(el.get("numFmtId") or "").strip()
                if fid:
                    custom[fid] = str(el.get("formatCode") or "")
        for el in root.iter():
            if _xlsx_local(el.tag) != "cellXfs":
                continue
            for xf in list(el):
                if _xlsx_local(xf.tag) == "xf":
                    xf_ids.append(str(xf.get("numFmtId") or "").strip())
            break
    except Exception:
        return xf_ids, custom
    return xf_ids, custom


def _xlsx_is_date_cell(style_idx: Any, xf_ids: List[str], custom: Dict[str, str]) -> bool:
    """单元格样式索引 → 是否日期格式（内置 14–22/45–47，或自定义 code 含 y/d）。"""
    try:
        i = int(str(style_idx or "").strip())
    except Exception:
        return False
    if i < 0 or i >= len(xf_ids):
        return False
    fid = xf_ids[i]
    if not fid:
        return False
    try:
        if int(fid) in _BUILTIN_DATE_FMT:
            return True
    except Exception:
        pass
    return _xlsx_fmt_is_date(custom.get(fid, ""))


def _xlsx_serial_to_date(text: Any, date1904: bool = False) -> str:
    """Excel 日期序列号 → 'YYYY-MM-DD'；非数值原样返回。

    1900 系统：序列 1 = 1900-01-01；序列 60 是 Lotus 闰年幽灵日，落 1900-02-28。
    """
    try:
        f = float(str(text).strip())
    except Exception:
        return str(text)
    try:
        if date1904:
            base = datetime.datetime(1904, 1, 1)
            days = f
        elif int(f) == 60:
            return "1900-02-28"
        elif f < 60:
            base = datetime.datetime(1899, 12, 31)
            days = f
        else:
            base = datetime.datetime(1899, 12, 30)
            days = f
        return (base + datetime.timedelta(days=days)).strftime("%Y-%m-%d")
    except Exception:
        return str(text)


def _xlsx_shared_strings(zf: zipfile.ZipFile) -> List[str]:
    """逐 <si> 流式收集共享字符串（<r><t> 多段拼接）；缺失/损坏返回已收集部分。"""
    out: List[str] = []
    try:
        with zf.open("xl/sharedStrings.xml") as fh:
            root = None
            for event, elem in ET.iterparse(fh, events=("start", "end")):
                if root is None:
                    root = elem
                if event != "end" or _xlsx_local(elem.tag) != "si":
                    continue
                parts: List[str] = []
                for t in elem.iter():
                    if _xlsx_local(t.tag) == "t":
                        parts.append(t.text or "")
                out.append("".join(parts))
                elem.clear()
                if root is not None and len(out) % 2048 == 0:
                    try:
                        root.clear()
                    except Exception:
                        pass
    except Exception:
        return out
    return out


def _xlsx_date1904(zf: zipfile.ZipFile) -> bool:
    """workbookPr date1904="1"（Mac 1904 日期系统）。"""
    try:
        root = ET.fromstring(zf.read("xl/workbook.xml"))
        for el in root.iter():
            if _xlsx_local(el.tag) == "workbookPr":
                return str(el.get("date1904") or "").strip().lower() in ("1", "true")
    except Exception:
        return False
    return False


def _xlsx_sheet_path(zf: zipfile.ZipFile) -> str:
    """优先 xl/worksheets/sheet1.xml；否则按 workbook.xml 第一个 sheet 的 r:id → rels。"""
    try:
        names = set(zf.namelist())
    except Exception:
        return ""
    if "xl/worksheets/sheet1.xml" in names:
        return "xl/worksheets/sheet1.xml"

    rid = ""
    try:
        wb = ET.fromstring(zf.read("xl/workbook.xml"))
        for el in wb.iter():
            if _xlsx_local(el.tag) != "sheet":
                continue
            for k, v in el.attrib.items():
                if _xlsx_local(k) == "id" and str(v).strip():
                    rid = str(v).strip()
                    break
            break
    except Exception:
        rid = ""

    if rid:
        try:
            rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for el in rels.iter():
                if _xlsx_local(el.tag) != "Relationship":
                    continue
                if str(el.get("Id") or "").strip() != rid:
                    continue
                tgt = str(el.get("Target") or "").strip()
                if not tgt:
                    continue
                if tgt.startswith("/"):
                    cand = tgt.lstrip("/")
                elif tgt.startswith("xl/"):
                    cand = tgt
                else:
                    cand = "xl/" + tgt.lstrip("/")
                cand = cand.replace("/./", "/")
                if cand in names:
                    return cand
        except Exception:
            pass
    cands = sorted(n for n in names if n.startswith("xl/worksheets/") and n.endswith(".xml"))
    return cands[0] if cands else ""


def _xlsx_cell_text(cell: Any, shared: List[str], xf_ids: List[str],
                    custom: Dict[str, str], date1904: bool) -> str:
    """单个 <c> → 文本。公式只取 <v> 缓存值；日期样式转 ISO。"""
    try:
        ctype = str(cell.get("t") or "").strip()
        val: Optional[str] = None
        inline: List[str] = []
        for ch in cell:
            lt = _xlsx_local(ch.tag)
            if lt == "v":
                val = ch.text if ch.text is not None else ""
            elif lt == "is":
                for t in ch.iter():
                    if _xlsx_local(t.tag) == "t":
                        inline.append(t.text or "")
        if ctype == "inlineStr":
            return "".join(inline)
        if ctype == "s":
            try:
                idx = int(str(val if val is not None else "").strip())
            except Exception:
                return ""
            if 0 <= idx < len(shared):
                return shared[idx]
            return ""
        if val is None:
            return ""
        raw = str(val)
        if ctype == "b":
            s = raw.strip()
            if s in ("1", "true", "TRUE"):
                return "TRUE"
            if s in ("0", "false", "FALSE"):
                return "FALSE"
            return s
        if ctype in ("str", "e", "d"):
            return raw
        if _xlsx_is_date_cell(cell.get("s"), xf_ids, custom):
            return _xlsx_serial_to_date(raw, date1904)
        return raw
    except Exception:
        return ""


def _xlsx_sheet_rows(zf: zipfile.ZipFile, sheet_path: str, shared: List[str],
                     xf_ids: List[str], custom: Dict[str, str], date1904: bool
                     ) -> Tuple[List[str], List[List[str]], List[int]]:
    """流式读工作表 → (header, rows, line_offsets)，行号用 <row r="N"> 的真实 N。"""
    by_row: Dict[int, List[str]] = {}
    max_col = -1
    row_no = 0
    seen = 0
    with zf.open(sheet_path) as fh:
        root = None
        for event, elem in ET.iterparse(fh, events=("start", "end")):
            if root is None:
                root = elem
            if event != "end" or _xlsx_local(elem.tag) != "row":
                continue
            try:
                rn = int(str(elem.get("r") or "").strip())
            except Exception:
                rn = row_no + 1
            row_no = rn
            cells: Dict[int, str] = {}
            seq = -1
            for ch in elem:
                if _xlsx_local(ch.tag) != "c":
                    continue
                ci = _xlsx_col_index(ch.get("r"))
                if ci < 0:
                    ci = seq + 1       # 无 r 属性：按出现顺序补列号
                if ci >= _XLSX_MAX_COL:
                    continue
                seq = ci
                cells[ci] = _xlsx_cell_text(ch, shared, xf_ids, custom, date1904)
            if cells:
                width = max(cells) + 1
                row = [""] * width
                for ci, value in cells.items():
                    row[ci] = value
                by_row[rn] = row
                if width - 1 > max_col:
                    max_col = width - 1
            else:
                by_row[rn] = []
            seen += 1
            elem.clear()
            if root is not None and seen % 2048 == 0:
                try:
                    root.clear()       # 防止 20 万行把整棵 XML 树留在内存里
                except Exception:
                    pass

    nums = sorted(by_row)
    header_no = -1
    for rn in nums:
        if any(str(c).strip() for c in by_row[rn]):
            header_no = rn
            break
    if header_no < 0:
        return [], [], []
    width = max_col + 1
    header = list(by_row.get(header_no) or [])
    header += [""] * (width - len(header))
    last = nums[-1]
    rows: List[List[str]] = []
    offsets: List[int] = []
    for rn in range(header_no + 1, last + 1):
        row = list(by_row.get(rn) or [])
        if len(row) < width:
            row += [""] * (width - len(row))
        rows.append(row[:width])
        offsets.append(rn)
    return header, rows, offsets


def read_xlsx(path: Path) -> Tuple[List[str], List[List[str]], List[int], str]:
    """读 .xlsx / .xlsm 的第一张工作表。

    返回 (header, rows, line_offsets, warnings_text)：
      * header / rows 是**原文**（表头清洗交给调用方，便于留 HEADER_FIX 证据）；
      * line_offsets 是表内真实行号（`<row r="12">` → 12）；
      * 任何失败都不抛异常：返回 ([], [], [], 原因)，原因写进 warnings_text。
    """
    try:
        p = Path(path)
    except Exception:
        return [], [], [], "路径无法解析"
    try:
        if not p.is_file():
            return [], [], [], "文件不存在"
        with zipfile.ZipFile(str(p), "r") as zf:
            shared = _xlsx_shared_strings(zf)
            xf_ids, custom = _xlsx_styles(zf)
            date1904 = _xlsx_date1904(zf)
            sheet_path = _xlsx_sheet_path(zf)
            if not sheet_path:
                return [], [], [], "未找到工作表（xl/worksheets/*.xml 缺失）"
            header, rows, offsets = _xlsx_sheet_rows(
                zf, sheet_path, shared, xf_ids, custom, date1904
            )
        if not header:
            return [], [], [], "工作表为空（无表头行）"
        return header, rows, offsets, ""
    except zipfile.BadZipFile:
        return [], [], [], "不是有效的 xlsx（zip 容器损坏）"
    except (KeyError, zipfile.LargeZipFile) as exc:
        return [], [], [], "xlsx 结构异常：%s" % type(exc).__name__
    except Exception as exc:  # noqa: BLE001 - 契约：解析器不抛异常
        msg = " ".join(str(exc).split())[:80]
        return [], [], [], "解析失败：%s: %s" % (type(exc).__name__, msg)


# --------------------------------------------------------------------------
# 字典键同义词
# --------------------------------------------------------------------------

_KEY_ALIASES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("name", ("name", "field", "column", "variable", "var", "col", "column name", "field name", "parameter", "metric", "item", "字段", "字段名", "列名", "变量", "变量名", "参数", "指标", "指标名", "属性")),
    ("unit", ("unit", "units", "uom", "unit of measure", "measured in", "单位", "计量单位", "量纲")),
    ("type", ("type", "dtype", "datatype", "data type", "format", "value type", "类型", "数据类型", "取值类型")),
    ("min", ("min", "minimum", "lower", "low", "lo", "min value", "lower bound", "下限", "最小值", "下界")),
    ("max", ("max", "maximum", "upper", "high", "hi", "max value", "upper bound", "上限", "最大值", "上界")),
    ("range", ("range", "allowed range", "bounds", "plausible range", "valid range", "interval", "范围", "取值范围", "合理范围", "物理范围", "允许范围")),
    ("missing", ("missing", "missing code", "missing value", "missing values", "missing token", "na code", "null code", "缺失", "缺失码", "缺失值", "缺失标记")),
    ("key", ("key", "primary key", "pk", "id field", "is key", "unique", "主键", "唯一键", "是否主键")),
    ("desc", ("description", "desc", "definition", "meaning", "note", "notes", "remark", "comment", "说明", "含义", "备注", "描述", "定义")),
    ("precision", ("precision", "decimals", "decimal places", "digits", "精度", "小数位", "有效位")),
    ("lod", ("lod", "loq", "dl", "mdl", "detection limit", "检出限", "定量限")),
)

_CANON_OF_ALIAS: Dict[str, str] = {}
for _canon, _aliases in _KEY_ALIASES:
    for _a in _aliases:
        _CANON_OF_ALIAS[_a] = _canon


def _canon_key(raw: str) -> Optional[str]:
    try:
        k = clean_header_cell(str(raw)).strip("*`_ ").lower()
        k = re.sub(r"\s+", " ", k)
        if k in _CANON_OF_ALIAS:
            return _CANON_OF_ALIAS[k]
        k2 = k.replace("_", " ").replace("-", " ")
        if k2 in _CANON_OF_ALIAS:
            return _CANON_OF_ALIAS[k2]
    except Exception:
        return None
    return None


def _pick(d: dict, canon: str) -> str:
    v = d.get(canon)
    if v is None:
        return ""
    return str(v).strip()


_UNIT_RE_TEXT = re.compile(r"([A-Za-z\u00b5\u03bc%\u2030][A-Za-z0-9\u00b5\u03bc%\u2030/\-\^\.\u00b7 ]{0,15})")
_NUM_IN_TEXT = re.compile(r"[-+]?\d+(?:[.,]\d+)?")
_RANGE_SPLIT = re.compile(r"(?<=[0-9])\s*(?:\.\.|-|\u2013|\u2014|~|\uff5e|\u81f3|\bto\b)\s*(?=[0-9+\-])")
_NUM_PREFIX = re.compile(r"^\s*([-+]?\d+(?:[.,]\d+)?)")


def _num_prefix(text: str) -> Optional[float]:
    try:
        m = _NUM_PREFIX.match(str(text) or "")
        if not m:
            return None
        return _to_float(m.group(1))
    except Exception:
        return None


def _parse_range(text: str) -> Tuple[Optional[float], Optional[float], Optional[str]]:
    """('0-100 mg/L' → (0.0, 100.0, 'mg/L'))；'≤100' → (None,100.0)；失败 (None,None,None)。

    区间符只在「数字-数字」之间切分，避免把 -200 的负号当成区间符。
    """
    try:
        t = clean_header_cell(text)
        if not t:
            return None, None, None
        unit = None
        m = _UNIT_RE_TEXT.search(t)
        if m:
            cand = m.group(1).strip()
            if cand and re.search(r"[A-Za-z%\u00b5\u03bc]", cand):
                unit = cand
        low = t.lower()
        if re.match(r"^\s*[\u2264<]", t) or "up to" in low or "\u4ee5\u4e0b" in t or "\u6700\u5927" in t:
            return None, _num_prefix(t), unit
        if re.match(r"^\s*[\u2265>]", t) or "\u4ee5\u4e0a" in t or "\u6700\u5c0f" in t:
            return _num_prefix(t), None, unit
        parts = _RANGE_SPLIT.split(t)
        if len(parts) >= 2:
            lo = _num_prefix(parts[0])
            hi = _num_prefix(parts[1])
            if lo is not None and hi is not None:
                return (min(lo, hi), max(lo, hi), unit)
        if ("," in t and "[" in t) or ("," in t and len(_NUM_IN_TEXT.findall(t)) >= 2):
            items = [x for x in re.split(r"[,;\u3001\s]+", t.strip("[]() ")) if x]
            if len(items) >= 2:
                lo = _to_float(items[0])
                hi = _to_float(items[1])
                if lo is not None and hi is not None:
                    return (min(lo, hi), max(lo, hi), unit)
        val = _num_prefix(t)
        return val, val, unit
    except Exception:
        return None, None, None


def _to_float(text: str) -> Optional[float]:
    try:
        s = clean_header_cell(str(text)).replace(",", "")
        if not s:
            return None
        return float(s)
    except Exception:
        return None


_TRUE_TOKENS = frozenset(("y", "yes", "true", "1", "t", "是", "主键", "key", "pk", "x", "\u2713"))


def _is_true(text: str) -> bool:
    try:
        return clean_header_cell(str(text)).lower() in _TRUE_TOKENS
    except Exception:
        return False


_TYPE_MAP = {
    "number": "number",
    "numeric": "number",
    "num": "number",
    "float": "number",
    "double": "number",
    "int": "number",
    "integer": "number",
    "decimal": "number",
    "数值": "number",
    "数字": "number",
    "数量": "number",
    "date": "date",
    "datetime": "date",
    "timestamp": "date",
    "time": "date",
    "日期": "date",
    "时间": "date",
    "text": "text",
    "string": "text",
    "str": "text",
    "categorical": "text",
    "category": "text",
    "文本": "text",
    "字符": "text",
    "标识": "text",
}


def _norm_type(text: str, fallback: str = "unknown") -> str:
    try:
        t = clean_header_cell(str(text)).lower()
        if not t:
            return fallback
        if t in _TYPE_MAP:
            return _TYPE_MAP[t]
        for k, v in _TYPE_MAP.items():
            if k and k in t:
                return v
    except Exception:
        return fallback
    return fallback


_MISSING_SPLIT = re.compile(r"[,;/\uff1b\u3001|\uff0c]+")


def _split_missing(text: str) -> List[str]:
    out: List[str] = []
    try:
        for part in _MISSING_SPLIT.split(str(text)):
            p = clean_header_cell(part)
            if p and p.lower() not in [x.lower() for x in out]:
                out.append(p)
    except Exception:
        pass
    return out


_KEY_NAME_RE = re.compile(
    r"(^|[^a-z])(id|ids|no|num|code|key|uid|sample|specimen|subject|site|plot|batch|run|rep|replicate|well|plate|station)([^a-z]|$)",
    re.I,
)
_DATE_NAME_RE = re.compile(r"(date|time|day|week|month|year|timestamp|datetime|\u65e5\u671f|\u65f6\u95f4)", re.I)


def _looks_key_name(name: str) -> bool:
    try:
        n = clean_header_cell(name)
        if not n:
            return False
        if n.lower() in ("id", "pk", "key", "no", "\u7f16\u53f7", "\u4e3b\u952e"):
            return True
        return bool(_KEY_NAME_RE.search(n.replace("_", " ")))
    except Exception:
        return False


def _make_field(row: dict, raw_quote: str) -> Optional[FieldSpec]:
    try:
        name = clean_header_cell(_pick(row, "name"))
        if not name:
            return None
        unit = _pick(row, "unit") or None
        lo = _to_float(_pick(row, "min"))
        hi = _to_float(_pick(row, "max"))
        rlo, rhi, runit = _parse_range(_pick(row, "range"))
        if lo is None:
            lo = rlo
        if hi is None:
            hi = rhi
        if unit is None and runit:
            unit = runit
        if lo is not None and hi is not None and lo > hi:
            lo, hi = hi, lo
        ftype = _norm_type(_pick(row, "type"))
        missing = _split_missing(_pick(row, "missing"))
        # 显式 key 列优先；只有字典没给 key 列时才用字段名启发式（否则 site/plot 会被误判成主键）
        key_cell = _pick(row, "key")
        if key_cell not in (None, ""):
            is_key = _is_true(key_cell)
        else:
            is_key = _looks_key_name(name)
        desc = _pick(row, "desc")
        quote = clean_header_cell(raw_quote)[:200] or name
        if ftype in ("date", "text"):
            lo, hi = None, None      # 非数值字段的"范围"是取值域描述，不是物理边界
        return FieldSpec(
            name=name,
            raw_header=name,
            unit=unit,
            type=ftype,
            lo=lo,
            hi=hi,
            missing_tokens=missing,
            is_key=is_key,
            description=desc,
            quote=quote,
        )
    except Exception:
        return None


# --------------------------------------------------------------------------
# 字典解析：JSON / markdown 表格 / key: value 块
# --------------------------------------------------------------------------


def _fields_from_json_obj(data: Any) -> List[FieldSpec]:
    out: List[FieldSpec] = []
    try:
        if isinstance(data, dict):
            for key in ("fields", "columns", "dictionary", "variables", "schema"):
                v = data.get(key)
                if isinstance(v, list):
                    out.extend(_fields_from_json_list(v))
                    if out:
                        return out
                if isinstance(v, dict):
                    out.extend(_fields_from_mapping(v))
                    if out:
                        return out
            out.extend(_fields_from_mapping(data))
            return out
        if isinstance(data, list):
            return _fields_from_json_list(data)
    except Exception:
        return out
    return out


def _fields_from_json_list(items: List[Any]) -> List[FieldSpec]:
    out: List[FieldSpec] = []
    try:
        for it in items:
            if isinstance(it, str):
                out.append(
                    FieldSpec(
                        name=clean_header_cell(it),
                        raw_header=clean_header_cell(it),
                        unit=None,
                        type="unknown",
                        lo=None,
                        hi=None,
                        missing_tokens=[],
                        is_key=_looks_key_name(it),
                        description="",
                        quote=clean_header_cell(it),
                    )
                )
            elif isinstance(it, dict):
                row = {}
                for k, v in it.items():
                    canon = _canon_key(str(k))
                    if canon:
                        row[canon] = v
                if "name" not in row:
                    for k, v in it.items():
                        if isinstance(v, str) and k.lower() in ("name", "field", "column"):
                            row["name"] = v
                f = _make_field(row, json.dumps(it, ensure_ascii=False, sort_keys=True)[:200])
                if f is not None:
                    out.append(f)
    except Exception:
        return out
    return out


def _fields_from_mapping(mapping: dict) -> List[FieldSpec]:
    out: List[FieldSpec] = []
    try:
        for name, spec in mapping.items():
            if not isinstance(name, str):
                continue
            row: Dict[str, Any] = {"name": name}
            quote = name
            if isinstance(spec, dict):
                for k, v in spec.items():
                    canon = _canon_key(str(k))
                    if canon and canon != "name":
                        row[canon] = v
                quote = json.dumps({name: spec}, ensure_ascii=False, sort_keys=True)[:200]
            elif isinstance(spec, str):
                # "mg/L | number | 0-100 | NA" 之类
                parts = [p.strip() for p in spec.split("|")]
                if parts and parts[0]:
                    row["unit"] = parts[0]
                if len(parts) > 1:
                    row["type"] = parts[1]
                if len(parts) > 2:
                    row["range"] = parts[2]
                quote = spec
            f = _make_field(row, quote)
            if f is not None:
                out.append(f)
    except Exception:
        return out
    return out


_MD_SEP = re.compile(r"^\s*\|?\s*:?-{2,}")


def _md_cells(line: str) -> List[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _parse_md_tables(text: str) -> List[FieldSpec]:
    out: List[FieldSpec] = []
    try:
        lines = text.splitlines()
        i = 0
        n = len(lines)
        while i < n - 1:
            if "|" in lines[i] and _MD_SEP.match(lines[i + 1]) and "-" in lines[i + 1]:
                header = _md_cells(lines[i])
                canons = [_canon_key(h) for h in header]
                if "name" not in canons:
                    i += 1
                    continue
                j = i + 2
                while j < n and "|" in lines[j] and lines[j].strip():
                    cells = _md_cells(lines[j])
                    row = {}
                    for idx, canon in enumerate(canons):
                        if canon and idx < len(cells):
                            row[canon] = cells[idx]
                    f = _make_field(row, lines[j])
                    if f is not None and f.name:
                        out.append(f)
                    j += 1
                i = j
                continue
            i += 1
    except Exception:
        return out
    return out


_KV_LINE = re.compile(r"^\s*(?:[-*+\u2022]\s*)?([A-Za-z\u4e00-\u9fff][A-Za-z0-9 _\-\u4e00-\u9fff]{0,30}?)\s*[:：]\s*(.*)$")
_HEAD_LINE = re.compile(r"^\s*#{1,6}\s*(.+?)\s*$")
_BULLET_NAME = re.compile(r"^\s*[-*+\u2022]\s*\**([^*:：]{1,40})\**\s*[:：]\s*(.*)$")


def _parse_kv_blocks(text: str) -> List[FieldSpec]:
    """支持：
    name: Pb / unit: mg/L / range: 0-200 连续块；
    ## Pb 标题 + 后续 key: value；
    - **Pb**: 铅，mg/L
    """
    out: List[FieldSpec] = []
    try:
        blocks: List[Tuple[str, List[str]]] = []
        cur_name = ""
        cur_lines: List[str] = []
        saw_kv = False
        for line in text.splitlines():
            if not line.strip():
                continue
            hm = _HEAD_LINE.match(line)
            if hm:
                if cur_name or saw_kv:
                    blocks.append((cur_name, cur_lines))
                cur_name = clean_header_cell(hm.group(1))
                cur_lines = []
                saw_kv = False
                continue
            bm = _BULLET_NAME.match(line)
            if bm and _canon_key(bm.group(1)) == "name":
                if cur_name or saw_kv:
                    blocks.append((cur_name, cur_lines))
                cur_name = clean_header_cell(bm.group(2))
                cur_lines = []
                saw_kv = False
                continue
            m = _KV_LINE.match(line)
            if m:
                key = _canon_key(m.group(1))
                if key == "name":
                    if cur_name or saw_kv:
                        blocks.append((cur_name, cur_lines))
                    cur_name = clean_header_cell(m.group(2))
                    cur_lines = []
                    saw_kv = False
                    continue
                if key:
                    cur_lines.append(line)
                    saw_kv = True
                    continue
            if bm:
                # "### - 字段: 说明" 形式的名称行
                if cur_name or saw_kv:
                    blocks.append((cur_name, cur_lines))
                cur_name = clean_header_cell(bm.group(1))
                cur_lines = ["desc: " + clean_header_cell(bm.group(2))]
                saw_kv = True
                continue
            if cur_name:
                cur_lines.append(line)
        if cur_name or saw_kv:
            blocks.append((cur_name, cur_lines))

        for name, body in blocks:
            if not name:
                continue
            row: Dict[str, Any] = {"name": name}
            quote_parts: List[str] = []
            for line in body:
                m = _KV_LINE.match(line)
                if not m:
                    quote_parts.append(line.strip())
                    continue
                key = _canon_key(m.group(1))
                if key and key != "name":
                    row[key] = m.group(2)
                quote_parts.append(line.strip())
            quote = " ; ".join([p for p in quote_parts if p][:4])[:200]
            f = _make_field(row, quote)
            if f is not None:
                out.append(f)
    except Exception:
        return out
    return out


def parse_dictionary(text: str) -> List[FieldSpec]:
    """宽容解析数据字典；解析不出返回 []。"""
    try:
        if not text or not text.strip():
            return []
        stripped = text.strip()
        if stripped[0] in "{[":
            try:
                data = json.loads(stripped)
                fields = _fields_from_json_obj(data)
                if fields:
                    return fields
            except Exception:
                pass
        fields = _parse_md_tables(text)
        if fields:
            return fields
        fields = _parse_kv_blocks(text)
        if fields:
            return fields
    except Exception:
        return []
    return []


# --------------------------------------------------------------------------
# QC 规则解析
# --------------------------------------------------------------------------

_PER_FIELD_SPEC_KEYS = ("unit", "lo", "hi", "type", "missing", "precision", "lod", "max_missing_rate")


def _qc_spec_from_row(row: dict) -> Optional[Tuple[str, dict]]:
    try:
        name = _pick(row, "name")
        if not name:
            return None
        spec: Dict[str, Any] = {}
        unit = _pick(row, "unit")
        if unit:
            spec["unit"] = unit
        lo = _to_float(_pick(row, "min"))
        hi = _to_float(_pick(row, "max"))
        rlo, rhi, runit = _parse_range(_pick(row, "range"))
        if lo is None:
            lo = rlo
        if hi is None:
            hi = rhi
        if "unit" not in spec and runit:
            spec["unit"] = runit
        if lo is not None:
            spec["lo"] = lo
        if hi is not None:
            spec["hi"] = hi
        t = _pick(row, "type")
        if t:
            spec["type"] = _norm_type(t)
        miss = _split_missing(_pick(row, "missing"))
        if miss:
            spec["missing"] = miss
        prec = _to_float(_pick(row, "precision"))
        if prec is not None:
            spec["precision"] = int(prec)
        lod = _to_float(_pick(row, "lod"))
        if lod is not None:
            spec["lod"] = lod
        return (name, spec)
    except Exception:
        return None


def _merge_into_qc(qc: dict, payload: dict, field_names: Dict[str, str]) -> None:
    """把解析到的 QC 片段并入 qc（保持插入序，同名后者不覆盖已有键）。"""
    try:
        per = qc.setdefault("per_field", {})
        glob = qc.setdefault("global", {})
        for name, spec in payload.get("per_field", {}).items():
            target = field_names.get(clean_header_cell(name).lower(), clean_header_cell(name))
            slot = per.setdefault(target, {})
            for k, v in spec.items():
                if k not in slot:
                    slot[k] = v
        for k, v in payload.get("global", {}).items():
            if k not in glob:
                glob[k] = v
    except Exception:
        return


def _payload_from_json(data: Any) -> dict:
    out: Dict[str, Any] = {"per_field": {}, "global": {}}
    try:
        if isinstance(data, dict):
            if "fields" in data and isinstance(data["fields"], list):
                for it in data["fields"]:
                    if isinstance(it, dict):
                        row = {}
                        for k, v in it.items():
                            canon = _canon_key(str(k))
                            if canon:
                                row[canon] = v
                        got = _qc_spec_from_row(row)
                        if got:
                            out["per_field"][got[0]] = got[1]
            if "per_field" in data and isinstance(data["per_field"], dict):
                for name, spec in data["per_field"].items():
                    if isinstance(spec, dict):
                        out["per_field"].setdefault(clean_header_cell(str(name)), dict(spec))
                    elif spec is not None:
                        out["per_field"].setdefault(clean_header_cell(str(name)), {"value": spec})
            if "global" in data and isinstance(data["global"], dict):
                out["global"].update(data["global"])
            for name, spec in data.items():
                if name in ("fields", "per_field", "global"):
                    continue
                if isinstance(spec, dict):
                    row = {}
                    for k, v in spec.items():
                        canon = _canon_key(str(k))
                        if canon:
                            row[canon] = v
                    got = _qc_spec_from_row(row)
                    if got:
                        out["per_field"].setdefault(clean_header_cell(str(name)), got[1])
                        continue
                    # 纯指标→值 的映射，视为 global
                    for k, v in spec.items():
                        if k not in out["global"]:
                            out["global"][str(k)] = v
                elif isinstance(spec, (int, float, str)):
                    out["global"].setdefault(str(name), spec)
        elif isinstance(data, list):
            for it in data:
                if isinstance(it, dict):
                    row = {}
                    for k, v in it.items():
                        canon = _canon_key(str(k))
                        if canon:
                            row[canon] = v
                    got = _qc_spec_from_row(row)
                    if got:
                        out["per_field"].setdefault(got[0], got[1])
    except Exception:
        return out
    return out


def _payload_from_markdown(text: str) -> dict:
    out: Dict[str, Any] = {"per_field": {}, "global": {}}
    try:
        for f in _parse_md_tables_generic(text):
            got = _qc_spec_from_row(f)
            if got:
                out["per_field"].setdefault(got[0], got[1])
        for line in text.splitlines():
            m = _KV_LINE.match(line)
            if not m:
                continue
            key = clean_header_cell(m.group(1)).lower().replace(" ", "_")
            val = clean_header_cell(m.group(2))
            if not val:
                continue
            if key in ("max_missing_rate", "missing_rate_max", "global_max_missing_rate"):
                fv = _to_float(val)
                if fv is not None:
                    out["global"].setdefault("max_missing_rate", fv)
            elif key in ("iqr_multiplier", "iqr_k"):
                fv = _to_float(val)
                if fv is not None:
                    out["global"].setdefault("iqr_multiplier", fv)
            elif key in ("default_unit", "canonical_unit", "unit_default"):
                out["global"].setdefault("default_unit", val)
    except Exception:
        return out
    return out


def _parse_md_tables_generic(text: str) -> List[dict]:
    out: List[dict] = []
    try:
        lines = text.splitlines()
        i = 0
        n = len(lines)
        while i < n - 1:
            if "|" in lines[i] and _MD_SEP.match(lines[i + 1]):
                header = _md_cells(lines[i])
                canons = [_canon_key(h) for h in header]
                j = i + 2
                while j < n and "|" in lines[j] and lines[j].strip():
                    cells = _md_cells(lines[j])
                    row = {}
                    for idx, canon in enumerate(canons):
                        if canon and idx < len(cells):
                            row[canon] = cells[idx]
                    if row:
                        out.append(row)
                    j += 1
                i = j
                continue
            i += 1
    except Exception:
        return out
    return out


def parse_qc_rules(paths: List[Path], fields: List[FieldSpec]) -> dict:
    """逐指标单位/上下限/QC 判据。返回 {"per_field":{...},"global":{...}}。"""
    qc: Dict[str, Any] = {"per_field": {}, "global": {}}
    field_names: Dict[str, str] = {}
    try:
        for f in fields or []:
            if f and f.name:
                field_names[clean_header_cell(f.name).lower()] = f.name
    except Exception:
        field_names = {}
    try:
        for p in sorted([Path(x) for x in (paths or [])], key=lambda q: (q.name.lower(), q.name)):
            text, _enc, _deg = read_text_any(p)
            if not text.strip():
                continue
            payload: Optional[dict] = None
            stripped = text.strip()
            if stripped[:1] in "{[":
                try:
                    payload = _payload_from_json(json.loads(stripped))
                except Exception:
                    payload = None
            if payload is None:
                payload = _payload_from_markdown(text)
            if payload is None:
                payload = {"per_field": {}, "global": {}}
            _merge_into_qc(qc, payload, field_names)
    except Exception:
        pass
    # 字段声明里的缺失标记/单位补进 per_field（不覆盖 QC 显式声明）
    try:
        for f in fields or []:
            if not f:
                continue
            slot = qc["per_field"].setdefault(f.name, {})
            if f.unit and "unit" not in slot:
                slot["unit"] = f.unit
            if f.lo is not None and "lo" not in slot:
                slot["lo"] = f.lo
            if f.hi is not None and "hi" not in slot:
                slot["hi"] = f.hi
            if f.type and f.type != "unknown" and "type" not in slot:
                slot["type"] = f.type
            if f.missing_tokens and "missing" not in slot:
                slot["missing"] = list(f.missing_tokens)
    except Exception:
        pass
    return qc


# --------------------------------------------------------------------------
# 工单解析
# --------------------------------------------------------------------------

_WO_ITEM = re.compile(r"^\s*(?:(\d{1,3})[.)\u3001\uff09]|[-*+\u2022]|\((\d{1,3})\))\s*(.+)$")
_WO_ID = re.compile(r"^\s*(?:\[)?(?:W|WO|T|Q|工单|任务)?\s*[-#]?(\d{1,3})(?:\])?\s*[.:：、)]\s*(.+)$", re.I)

_ACTION_PATTERNS: Tuple[Tuple[str, str], ...] = (
    ("forbid_impute", r"(\u4e0d\u5f97\u586b\u8865|\u7981\u6b62\u586b\u8865|\u4e0d\u8981\u586b\u8865|\u4e0d\u5f97\u63d2\u8865|do not impute|no imputation|without imputation|never impute)"),
    ("impute", r"(\u586b\u8865|\u63d2\u8865|\u4f30\u503c|\u63a8\u7b97|impute|imputation|fill missing)"),
    ("dedupe", r"(\u53bb\u91cd|\u53bb\u9664\u91cd\u590d|\u5220\u9664\u91cd\u590d|dedup|de-dup|duplicate)"),
    ("winsorize", r"(\u76d6\u5e3d|\u7f29\u5c3e|\u622a\u65ad\u5230|winsor|cap\b|capping|clip)"),
    ("remove_outlier", r"(\u5254\u9664\u5f02\u5e38|\u5220\u9664\u5f02\u5e38|\u6392\u9664\u5f02\u5e38|remove outlier|drop outlier|exclude outlier)"),
    ("unit_convert", r"(\u5355\u4f4d\u7edf\u4e00|\u5355\u4f4d\u6362\u7b97|\u6362\u7b97|\u7edf\u4e00\u5355\u4f4d|\u8f6c\u6362\u5355\u4f4d|unit conver|convert unit|normalize unit|harmoniz)"),
    ("missing_classify", r"(\u7f3a\u5931|\u5220\u5931|\u672a\u68c0\u51fa|missing|not detected|censored|LOD|LOQ|ND)"),
    ("date_normalize", r"(\u65e5\u671f|\u65f6\u95f4|date|timestamp)"),
    ("key_normalize", r"(\u4e3b\u952e|key|ID \u89c4\u8303|normalize key)"),
    ("keep_raw", r"(\u4fdd\u7559\u539f\u503c|\u4e0d\u6539\u503c|keep raw|preserve original)"),
)


def _wo_action(text: str) -> str:
    try:
        low = str(text)
        for name, pat in _ACTION_PATTERNS:
            if re.search(pat, low, re.I):
                return name
    except Exception:
        return "inspect"
    return "inspect"


def _wo_fields(text: str, known: Sequence[str] = ()) -> List[str]:
    out: List[str] = []
    try:
        for name in known:
            if not name:
                continue
            if re.search(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])", str(text), re.I):
                out.append(name)
        if out:
            return out
        if known:
            return out  # 有数据字典时不猜字段名，避免把 ND/ISO 之类当成字段
        for m in re.finditer(r"\b([A-Z][A-Za-z]{0,3}|\u6c5e|\u955b|\u94c5|\u9557|\u7852|\u9549|\u94dc|\u950c|\u954d)\b", str(text)):
            tok = m.group(1)
            if tok not in out:
                out.append(tok)
    except Exception:
        return out
    return out[:12]


def parse_workorder(text: str, known_fields: Sequence[str] = ()) -> List[dict]:
    """条目式清洗工单 → [{"id","text","fields","action"}]；解析不出返回 []。"""
    out: List[dict] = []
    try:
        if not text or not text.strip():
            return []
        seq = 0
        for raw_line in text.splitlines():
            line = raw_line.rstrip()
            if not line.strip():
                continue
            if line.lstrip().startswith("#"):
                # 标题行本身是要求（## 1. 统一单位）
                title = line.lstrip("#").strip()
                if not title:
                    continue
                seq += 1
                out.append(
                    {
                        "id": "W%02d" % seq,
                        "text": title[:400],
                        "fields": _wo_fields(title, known_fields),
                        "action": _wo_action(title),
                    }
                )
                continue
            m = _WO_ITEM.match(line)
            if not m:
                continue
            body = m.group(3).strip()
            if not body or len(body) < 2:
                continue
            seq += 1
            wid = "W%02d" % seq
            im = _WO_ID.match(body)
            if im and len(im.group(2).strip()) > 2:
                wid = "W%s" % im.group(1).zfill(2)
                body = im.group(2).strip()
            out.append(
                {
                    "id": wid,
                    "text": body[:400],
                    "fields": _wo_fields(body, known_fields),
                    "action": _wo_action(body),
                }
            )
        # 去重（同 id 同 text）
        seen = set()
        uniq: List[dict] = []
        for it in out:
            sig = (it["id"], it["text"])
            if sig in seen:
                continue
            seen.add(sig)
            uniq.append(it)
        return uniq
    except Exception:
        return out


# --------------------------------------------------------------------------
# 字段推断
# --------------------------------------------------------------------------


def infer_fields(header: List[str]) -> List[FieldSpec]:
    """无字典时从表头推断 FieldSpec（单位留空，交由 engine 取众数并 flag U2）。"""
    out: List[FieldSpec] = []
    try:
        for idx, h in enumerate(header or []):
            raw = str(h)
            name = clean_header_cell(raw)
            if not name:
                name = "col_%d" % (idx + 1)
            ftype = "unknown"
            if _DATE_NAME_RE.search(name):
                ftype = "date"
            elif _looks_key_name(name):
                ftype = "text"
            unit = None
            um = re.search(r"[\(\[]([^\)\]]{1,20})[\)\]]\s*$", name)
            if um:
                cand = clean_header_cell(um.group(1))
                if re.search(r"[A-Za-z%\u00b5\u03bc]", cand):
                    unit = cand
            out.append(
                FieldSpec(
                    name=name,
                    raw_header=raw,
                    unit=unit,
                    type=ftype,
                    lo=None,
                    hi=None,
                    missing_tokens=[],
                    is_key=_looks_key_name(name),
                    description="",
                    quote=("表头推断（无数据字典）：%s" % raw)[:200],
                )
            )
    except Exception:
        return out
    return out


# --------------------------------------------------------------------------
# 发现
# --------------------------------------------------------------------------


def _iter_files(root: Path, warnings: List[str]) -> List[Path]:
    files: List[Path] = []
    try:
        if not root.exists() or not root.is_dir():
            warnings.append("IO: 输入目录不存在或不可读：%s" % root)
            return files
        for p in root.iterdir():
            try:
                if p.is_file():
                    files.append(p)
            except Exception:
                continue
    except Exception as exc:
        warnings.append("IO: 列目录失败 %s (%s)" % (root, type(exc).__name__))
        return files
    files.sort(key=lambda q: (q.name.lower(), q.name))
    return files


def _stems_hit(path: Path, hints: Sequence[str]) -> bool:
    try:
        stem = path.stem.lower()
        name = path.name.lower()
        for h in hints:
            if h in stem or h in name:
                return True
    except Exception:
        return False
    return False


def _load_case(path: Path, warnings: List[str]) -> dict:
    try:
        if not path or not path.exists():
            return {}
        text, _enc, _deg = read_text_any(path)
        if not text.strip():
            warnings.append("CASE: case.json 为空")
            return {}
        data = json.loads(text)
        if isinstance(data, dict):
            return data
        warnings.append("CASE: case.json 顶层不是对象，已忽略")
        return {}
    except Exception as exc:
        warnings.append("CASE: case.json 解析失败（%s），继续按可发现的文件清洗" % type(exc).__name__)
        return {}


def _empty_inputs(root: Path, warnings: List[Path]) -> Inputs:  # type: ignore[valid-type]
    return Inputs(
        root=root,
        case={},
        case_id="unknown",
        task_md="",
        tables=[],
        fields=[],
        qc={"per_field": {}, "global": {}},
        workorder=[],
        dictionary_path=None,
        qc_paths=[],
        workorder_path=None,
        warnings=[],
    )


def discover(input_dir: Path, case_path: Optional[Path] = None) -> Inputs:
    """扫描输入目录，装配 Inputs。任何失败都回落为空结构并写 warnings。"""
    warnings: List[str] = []
    root = Path(input_dir) if input_dir is not None else Path(".")
    try:
        files = _iter_files(root, warnings)

        # case.json
        case_file: Optional[Path] = None
        if case_path:
            case_file = Path(case_path)
        else:
            for p in files:
                if p.name.lower() == "case.json":
                    case_file = p
                    break
            if case_file is None:
                for p in files:
                    if p.suffix.lower() == ".json" and "case" in p.stem.lower():
                        case_file = p
                        break
        case = _load_case(case_file, warnings) if case_file else {}
        if case_file is None:
            warnings.append("CASE: 未发现 case.json")
        raw_id = case.get("case_id") if isinstance(case, dict) else None
        case_id = str(raw_id) if raw_id is not None and str(raw_id).strip() else "unknown"

        # task.md
        task_md = ""
        task_file: Optional[Path] = None
        for p in files:
            if p.name.lower() == "task.md":
                task_file = p
                break
        if task_file is None:
            for p in files:
                if p.suffix.lower() in (".md", ".txt") and _stems_hit(p, _TASK_HINTS):
                    task_file = p
                    break
        if task_file is not None:
            task_md, _e, _d = read_text_any(task_file)
            if not task_md.strip():
                warnings.append("TASK: %s 为空" % task_file.name)
        else:
            warnings.append("TASK: 未发现 task.md")

        declared = set()
        if isinstance(case, dict):
            for item in case.get("files") or []:
                try:
                    declared.add(str(item).lower())
                    declared.add(Path(str(item)).name.lower())
                except Exception:
                    continue

        dict_candidates: List[Path] = []
        qc_candidates: List[Path] = []
        wo_candidates: List[Path] = []
        data_candidates: List[Path] = []
        sheet_candidates: List[Path] = []

        for p in files:
            low = p.name.lower()
            if task_file is not None and p == task_file:
                continue
            if case_file is not None and p == case_file:
                continue
            suf = p.suffix.lower()
            if suf in SHEET_SUFFIXES:
                sheet_candidates.append(p)
                continue
            if suf not in TEXT_MATERIAL_SUFFIXES and low not in declared:
                continue
            if suf in (".json",) and "case" in p.stem.lower():
                continue
            if _stems_hit(p, _DICT_HINTS):
                dict_candidates.append(p)
                continue
            if _stems_hit(p, _WORKORDER_HINTS):
                wo_candidates.append(p)
                continue
            if _stems_hit(p, _QC_HINTS):
                qc_candidates.append(p)
                continue
            if suf in DATA_SUFFIXES:
                data_candidates.append(p)

        for p in sheet_candidates:
            if p.suffix.lower() in XLSX_SUFFIXES:
                continue  # xlsx/xlsm 下面按表解析，解析失败才降级
            warnings.append(
                "degradation: UNSUPPORTED_FORMAT %s（纯标准库不解 %s 二进制工作簿，已跳过；"
                "请另存为 csv/tsv 或 xlsx）" % (p.name, p.suffix.lower())
            )

        # 读表
        tables: List[Table] = []
        for p in data_candidates:
            t = read_table(p)
            if t is None or not t.header:
                warnings.append("TABLE: %s 无法解析为表格，已跳过" % p.name)
                continue
            if len(t.header) <= 1 and p.suffix.lower() == ".txt":
                # 单列 txt 多半是说明文本而非数据表
                warnings.append("TABLE: %s 单列文本，判为非数据表，已跳过" % p.name)
                continue
            if t.encoding_degraded:
                warnings.append(
                    "ENCODING: %s 以 %s 回退解码（degraded）；建议核对原始编码" % (t.name, t.encoding)
                )
            tables.append(t)

        # xlsx / xlsm：第一张工作表当成一张 Table（纯标准库解析，失败回落 UNSUPPORTED_FORMAT）
        for p in sheet_candidates:
            if p.suffix.lower() not in XLSX_SUFFIXES:
                continue
            x_header, x_rows, x_offsets, x_warn = read_xlsx(p)
            if not x_header:
                warnings.append(
                    "degradation: UNSUPPORTED_FORMAT %s（xlsx 解析失败：%s；已跳过；"
                    "请另存为 csv/tsv）" % (p.name, x_warn or "空工作表")
                )
                continue
            raw_header = [str(c) for c in x_header]
            tables.append(
                Table(
                    path=p,
                    name=p.name,
                    encoding="xlsx",
                    encoding_degraded=False,
                    delimiter="\t",
                    header=[clean_header_cell(c) for c in raw_header],
                    rows=x_rows,
                    line_offsets=x_offsets,
                    header_raw=raw_header,
                )
            )
        if not tables:
            warnings.append("TABLE: 未发现可解析的数据表（csv/tsv/xlsx）")

        # 字典
        fields: List[FieldSpec] = []
        dictionary_path: Optional[Path] = None
        for p in dict_candidates:
            text, enc, deg = read_text_any(p)
            if deg and text:
                warnings.append("ENCODING: 字典 %s 以 %s 回退解码" % (p.name, enc))
            got = parse_dictionary(text)
            if got:
                fields = got
                dictionary_path = p
                break
            warnings.append("DICT: %s 未能解析出字段定义" % p.name)
        if not fields and tables:
            fields = infer_fields(tables[0].header)
            warnings.append("DICT: 无可用数据字典，字段规格由表头推断（%d 列）" % len(tables[0].header))

        # QC
        qc = parse_qc_rules(qc_candidates, fields)
        if not qc_candidates:
            warnings.append("QC: 未发现逐指标单位/QC 规则文件，使用字典声明")
        else:
            if not qc.get("per_field"):
                warnings.append("QC: QC 文件存在但未解析出 per_field 规则")

        # 工单
        workorder: List[dict] = []
        workorder_path: Optional[Path] = None
        known = [f.name for f in fields]
        for p in wo_candidates:
            text, _enc, _deg = read_text_any(p)
            got = parse_workorder(text, known)
            if got:
                workorder = got
                workorder_path = p
                break
            warnings.append("WORKORDER: %s 未解析出条目" % p.name)
        if not workorder and task_md:
            got = parse_workorder(task_md, known)
            if got:
                workorder = got
                workorder_path = task_file
                warnings.append("WORKORDER: 未发现独立工单文件，条目取自 task.md")
        if not workorder:
            warnings.append("WORKORDER: 未发现清洗工单，按契约默认规则执行")

        return Inputs(
            root=root,
            case=case if isinstance(case, dict) else {},
            case_id=case_id,
            task_md=task_md,
            tables=tables,
            fields=fields,
            qc=qc,
            workorder=workorder,
            dictionary_path=dictionary_path,
            qc_paths=sorted(qc_candidates, key=lambda q: (q.name.lower(), q.name)),
            workorder_path=workorder_path,
            warnings=warnings,
        )
    except Exception as exc:
        warnings.append("IO: discover 异常兜底（%s）" % type(exc).__name__)
        out = _empty_inputs(root, warnings)
        out.warnings = warnings
        return out
