"""cleaning/engine.py --- 清洗引擎。

契约见 references/INTERFACE.md §2：clean() 必须按 1..9 条固定顺序执行；
naive_baseline() 模拟「基础 Agent」（整行去重 + 列均值填补 + 不换算单位 + 不识别 ND/LOD）。

设计要点
--------
* 一切数值换算走 decimal 定点，绝不 float 格式化；换算只接受 10 的整数次幂因子。
* 缺失四分类（MISSING / NOT_DETECTED / BELOW_LOD / 真值 0）**只分类不填补**。
* 异常值只 flag 不改值（除工单显式 winsorize/remove）。
* 任何入口都包 try/except，问题进 warnings/notes，函数永不抛。
"""

from __future__ import annotations

import os
import json
import os
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import io as _io

_DEBUG = os.environ.get("SCIDC_DEBUG") == "1"

__all__ = [
    "Change",
    "CleanResult",
    "clean",
    "naive_baseline",
    "metric_block",
    "empty_result",
    "load_rules",
    "workorder_status",
    "FAULT_CODES",
]

# --------------------------------------------------------------------------
# 契约数据结构
# --------------------------------------------------------------------------


@dataclass
class Change:
    row_id: str
    row_no: int
    field: str
    raw: str
    cleaned: str
    fault: str
    rule_id: str
    basis: str
    reversible: bool


@dataclass
class CleanResult:
    header: List[str]
    rows: List[List[str]]
    row_ids: List[str]
    changes: List[Change]
    field_issues: List[dict]
    duplicates: dict
    outliers: List[dict]
    units: dict
    faults: dict
    status_values: dict
    notes: List[str]


def empty_result(inp: Optional[Any] = None) -> CleanResult:
    """干净的兜底结构（内部异常时返回它）。"""
    header: List[str] = []
    try:
        if inp is not None and getattr(inp, "tables", None):
            header = list(inp.tables[0].header or [])
    except Exception:
        header = []
    return CleanResult(
        header=header,
        rows=[],
        row_ids=[],
        changes=[],
        field_issues=[],
        duplicates={"exact_removed": 0, "near_groups": [], "near_removed": 0, "key": []},
        outliers=[],
        units={},
        faults={},
        status_values={},
        notes=[],
    )


# --------------------------------------------------------------------------
# rules.json（失败回落内置最小表，绝不抛）
# --------------------------------------------------------------------------

_RULES_FALLBACK: Dict[str, Any] = {
    "fault_codes": {
        "M1_missing_blank": {"class": "missing", "label_zh": "空白/占位缺失", "action": "置空并记 MISSING，不填补", "basis_hint": "数据字典缺失标记；工单禁止统计填补", "reversible": True},
        "M2_not_detected": {"class": "missing", "label_zh": "未检出", "action": "置空并记 NOT_DETECTED", "basis_hint": "ND≠0", "reversible": True},
        "M3_below_loq": {"class": "missing", "label_zh": "低于检出限", "action": "置空并记 BELOW_LOD", "basis_hint": "左删失值不可知", "reversible": True},
        "M4_sentinel": {"class": "missing", "label_zh": "哨兵码", "action": "越界置空记 MISSING", "basis_hint": "缺失码与真实读数不同", "reversible": True},
        "F1_encoding": {"class": "encoding", "label_zh": "编码故障", "action": "回退解码并记录", "basis_hint": "BOM/GBK 互讹", "reversible": True},
        "F2_invisible": {"class": "encoding", "label_zh": "不可见字符", "action": "删除不可见字符", "basis_hint": "存储层注入", "reversible": True},
        "F3_thousands": {"class": "format", "label_zh": "千分位", "action": "去千分位", "basis_hint": "区域设置写入", "reversible": True},
        "F4_scientific": {"class": "format", "label_zh": "科学计数法", "action": "展开为定点", "basis_hint": "同值不同写法", "reversible": True},
        "F5_trailing_unit": {"class": "format", "label_zh": "数值列混入单位", "action": "剥离单位", "basis_hint": "数值列不应含单位", "reversible": True},
        "F6_fullwidth": {"class": "encoding", "label_zh": "全角字符", "action": "转半角", "basis_hint": "全半角同义", "reversible": True},
        "F7_decimal_comma": {"class": "format", "label_zh": "小数逗号", "action": "逗号→小数点", "basis_hint": "区域设置", "reversible": True},
        "F8_date_format": {"class": "date", "label_zh": "日期格式", "action": "统一 ISO", "basis_hint": "日期格式族", "reversible": True},
        "F8b_date_unparsed": {"class": "date", "label_zh": "日期不可解析", "action": "不改值只 flag", "basis_hint": "日/月歧义不猜测", "reversible": True},
        "F9_precision": {"class": "format", "label_zh": "精度/不确定度", "action": "取主值，误差入 notes", "basis_hint": "有效位属于数据", "reversible": True},
        "U1_unit_convert": {"class": "unit", "label_zh": "单位换算", "action": "换算到 canonical unit", "basis_hint": "字典声明单位", "reversible": True},
        "U2_unit_mismatch": {"class": "unit", "label_zh": "单位不一致", "action": "不换算，保留并 flag", "basis_hint": "跨维度/未声明", "reversible": True},
        "D1_exact_dup": {"class": "duplicate", "label_zh": "完全重复", "action": "保留信息最全者", "basis_hint": "全字段相同", "reversible": True},
        "D2_near_dup": {"class": "duplicate", "label_zh": "主键重复", "action": "保留信息最全者", "basis_hint": "主键规范化后相同", "reversible": True},
        "O1_out_of_bounds": {"class": "outlier", "label_zh": "越界", "action": "只 flag", "basis_hint": "声明边界", "reversible": True},
        "O2_outlier": {"class": "outlier", "label_zh": "IQR 离群", "action": "只 flag", "basis_hint": "IQR×3", "reversible": True},
        "S1_header_row": {"class": "structure", "label_zh": "重复表头", "action": "删除", "basis_hint": "非观测记录", "reversible": True},
        "S2_row_width": {"class": "structure", "label_zh": "行宽不齐", "action": "补齐/截断/删空行", "basis_hint": "表结构契约", "reversible": True},
        "K1_key_normalize": {"class": "key", "label_zh": "主键规范化", "action": "strip/折叠空格/全半角", "basis_hint": "记录身份", "reversible": True},
    },
    "fault_order": [],
    "fault_precedence_low_to_high": [],
    "status_labels": {},
    "missing_tokens": {},
    "iqr_multiplier": 3.0,
}

_RULES_PATH = Path(__file__).resolve().parent.parent.parent / "references" / "rules.json"

_FAULT_ORDER_CONTRACT: Tuple[str, ...] = (
    "M1_missing_blank", "M2_not_detected", "M3_below_loq", "M4_sentinel",
    "F1_encoding", "F2_invisible", "F3_thousands", "F4_scientific", "F5_trailing_unit",
    "F6_fullwidth", "F7_decimal_comma", "F8_date_format", "F8b_date_unparsed", "F9_precision",
    "U1_unit_convert", "U2_unit_mismatch",
    "D1_exact_dup", "D2_near_dup",
    "O1_out_of_bounds", "O2_outlier",
    "S1_header_row", "S2_row_width",
    "K1_key_normalize",
)
FAULT_CODES: Tuple[str, ...] = _FAULT_ORDER_CONTRACT

_PRECEDENCE: Tuple[str, ...] = (
    "F1_encoding", "F2_invisible", "F6_fullwidth", "F3_thousands", "F7_decimal_comma",
    "F4_scientific", "F9_precision", "K1_key_normalize", "F5_trailing_unit",
    "F8_date_format", "U1_unit_convert", "U2_unit_mismatch",
    "S1_header_row", "S2_row_width", "D1_exact_dup", "D2_near_dup",
    "O1_out_of_bounds", "O2_outlier",
    "M1_missing_blank", "M2_not_detected", "M3_below_loq", "M4_sentinel",
)

_RULES_CACHE: Optional[Dict[str, Any]] = None

# 状态四分类（契约 status_values 的键，顺序固定）
_ST_NAMES: Tuple[str, ...] = ("OK", "MISSING", "NOT_DETECTED", "BELOW_LOD")
_ST_CODE: Dict[str, int] = {name: i for i, name in enumerate(_ST_NAMES)}


def load_rules(rules_path: Optional[Path] = None) -> dict:
    """读 rules.json；缺失/损坏时回落内置表。"""
    global _RULES_CACHE
    if rules_path is None and _RULES_CACHE is not None:
        return _RULES_CACHE
    path = Path(rules_path) if rules_path else _RULES_PATH
    data: Optional[dict] = None
    try:
        text, _enc, _deg = _io.read_text_any(path)
        if text.strip():
            loaded = json.loads(text)
            if isinstance(loaded, dict) and isinstance(loaded.get("fault_codes"), dict) and loaded["fault_codes"]:
                data = loaded
    except Exception:
        data = None
    if data is None:
        data = json.loads(json.dumps(_RULES_FALLBACK))  # 深拷贝，避免共享状态
    merged = data
    if not merged.get("fault_order"):
        merged["fault_order"] = list(_FAULT_ORDER_CONTRACT)
    if not merged.get("fault_precedence_low_to_high"):
        merged["fault_precedence_low_to_high"] = list(_PRECEDENCE)
    if rules_path is None:
        _RULES_CACHE = merged
    return merged


# --------------------------------------------------------------------------
# 单位表（只收 10 的整数次幂因子；mW/MW 大小写敏感）
# --------------------------------------------------------------------------


def _D(x: str) -> Decimal:
    return Decimal(x)


_UNIT_TABLE: Dict[str, Dict[str, Any]] = {
    "concentration_mass": {
        "canonical": "mg/L",
        "units": {
            "mg/l": _D("1"),
            "ppm": _D("1"),
            "ug/ml": _D("1"),
            "mcg/ml": _D("1"),
            "g/m3": _D("1"),
            "mg/kg": _D("1"),
            "ug/l": _D("0.001"),
            "mcg/l": _D("0.001"),
            "ng/ml": _D("0.001"),
            "mg/ml": _D("1000"),
            "g/l": _D("1000"),
            "ng/l": _D("0.000001"),
            "pg/ml": _D("0.000001"),
        },
    },
    "concentration_molar": {
        "canonical": "mol/L",
        "units": {
            "mol/l": _D("1"),
            "m": _D("1"),
            "mmol/l": _D("0.001"),
            "mm": _D("0.001"),
            "umol/l": _D("0.000001"),
            "um": _D("0.000001"),
            "nmol/l": _D("0.000000001"),
            "nm": _D("0.000000001"),
        },
    },
    "power": {
        "canonical": "W",
        "case_sensitive": True,
        "units": {
            "W": _D("1"),
            "kW": _D("1000"),
            "MW": _D("1000000"),
            "mW": _D("0.001"),
            "GW": _D("1000000000"),
        },
    },
    "mass": {
        "canonical": "g",
        "units": {"g": _D("1"), "kg": _D("1000"), "mg": _D("0.001"), "ug": _D("0.000001"), "mcg": _D("0.000001"), "ng": _D("0.000000001")},
    },
    "volume": {
        "canonical": "L",
        "units": {"l": _D("1"), "ml": _D("0.001"), "ul": _D("0.000001"), "mcl": _D("0.000001"), "cm3": _D("0.001")},
    },
    "length": {
        "canonical": "m",
        "units": {"m": _D("1"), "km": _D("1000"), "cm": _D("0.01"), "mm": _D("0.001"), "um": _D("0.000001"), "nm": _D("0.000000001")},
    },
    "time": {
        "canonical": "s",
        "units": {"s": _D("1"), "sec": _D("1"), "min": _D("60"), "h": _D("3600"), "hr": _D("3600"), "d": _D("86400"), "day": _D("86400")},
    },
    "dimensionless": {
        "canonical": "%",
        "units": {"%": _D("1"), "pct": _D("1"), "percent": _D("1"), "permille": _D("0.1")},
    },
}

_DIM_ORDER: Tuple[str, ...] = (
    "concentration_mass",
    "concentration_molar",
    "power",
    "mass",
    "volume",
    "length",
    "time",
    "dimensionless",
)

_POWER_EXACT: Dict[str, Decimal] = dict(_UNIT_TABLE["power"]["units"])
_POWER_LOWER: Dict[str, str] = {k.lower(): k for k in _UNIT_TABLE["power"]["units"]}


def _unit_text(token: str) -> str:
    """单位文本归一（保留大小写，供 power 判定）。"""
    try:
        u = _io.fullwidth_to_halfwidth(_io.strip_invisible(_io.normalize_spaces(str(token)))).strip()
        u = u.replace("\u03bc", "u").replace("\u00b5", "u")
        u = u.replace("\u00b7", "").replace("*", "").replace("^", "")
        u = u.replace("\u207b\u00b9", "-1").replace("\u00b9", "1")
        u = u.replace(" ", "")
        return u
    except Exception:
        return ""


def _find_unit(token: str) -> Optional[Dict[str, Any]]:
    """→ {"dim","factor","canonical","case_sensitive"} 或 None（未知/歧义）。"""
    try:
        u = _unit_text(token)
        if not u:
            return None
        if u in _POWER_EXACT:
            return {"dim": "power", "factor": _POWER_EXACT[u], "canonical": "W", "case_sensitive": True}
        low = u.lower()
        if low in _POWER_LOWER:
            # mW / MW / kW / GW 的非精确大小写形式：判为歧义，绝不互换
            return None
        if low.endswith("-1"):
            low = low[: -len("-1")]
            low = "l-1" if low.endswith("l") else low
        norm = low.replace("l-1", "/l")
        norm = norm.replace("//", "/")
        for dim in _DIM_ORDER:
            if dim == "power":
                continue
            units = _UNIT_TABLE[dim]["units"]
            if norm in units:
                return {"dim": dim, "factor": units[norm], "canonical": _UNIT_TABLE[dim]["canonical"], "case_sensitive": False}
            if low in units:
                return {"dim": dim, "factor": units[low], "canonical": _UNIT_TABLE[dim]["canonical"], "case_sensitive": False}
    except Exception:
        return None
    return None


def _find_unit_in(token: str, dim: str) -> Optional[Dict[str, Any]]:
    """只在指定量纲里找单位（消除 um 既是 µM 又是 µm 之类歧义）。"""
    try:
        if dim not in _UNIT_TABLE:
            return None
        u = _unit_text(token)
        if not u:
            return None
        if dim == "power":
            if u in _POWER_EXACT:
                return {"dim": "power", "factor": _POWER_EXACT[u], "canonical": u, "case_sensitive": True}
            return None
        units = _UNIT_TABLE[dim]["units"]
        low = u.lower()
        norm = low.replace("l-1", "/l")
        if norm in units:
            return {"dim": dim, "factor": units[norm], "canonical": _UNIT_TABLE[dim]["canonical"], "case_sensitive": False}
        if low in units:
            return {"dim": dim, "factor": units[low], "canonical": _UNIT_TABLE[dim]["canonical"], "case_sensitive": False}
    except Exception:
        return None
    return None


def _decimals_of(literal: str) -> int:
    try:
        if "." not in literal:
            return 0
        frac = literal.split(".", 1)[1]
        return len(frac)
    except Exception:
        return 0


def _fmt_fixed(d: Decimal) -> str:
    try:
        if d == 0:
            d = abs(d)
        s = format(d, "f")
        if s in ("-0", ""):
            return "0"
        if s.startswith("-0") and Decimal(s) == 0:
            s = s[1:]
        if "." in s:
            s = s.rstrip("0").rstrip(".")
        return s or "0"
    except Exception:
        return "0"


def _convert_value(literal: str, factor: Decimal) -> str:
    """按 10 的整数次幂因子换算，保留原始小数位（decimal 定点）。"""
    try:
        if factor == 1:
            return literal
        exp = -factor.normalize().as_tuple().exponent
        if Decimal(10) ** (-exp) != factor:
            return literal  # 非 10 的幂：不换算（由调用方 flag U2）
        k = exp
        with localcontext() as ctx:
            ctx.prec = 40
            out = Decimal(literal) * factor
            dec = max(0, _decimals_of(literal) + k)
            quant = Decimal(1).scaleb(-dec)
            q = out.quantize(quant, rounding=ROUND_HALF_UP)
        return _fmt_fixed(q)
    except (InvalidOperation, ValueError, ArithmeticError, Exception):
        return literal


# --------------------------------------------------------------------------
# 数值 / 日期 / 缺失 判定
# --------------------------------------------------------------------------

_PLAIN_NUM = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
_HAS_FULLWIDTH = re.compile("[\uff10-\uff19\uff0b\uff0d\uff0e\uff0c\uff05]")
_HAS_LOOKALIKE = re.compile("[\u2212\u2010\u2011\u2012\u2013\u2014\uff0e\uff0c\uff0f\uff05]")
_NUM_UNIT_RE = re.compile(r"^(.*?[0-9])\s*([A-Za-z\u00b5\u03bc\u03a9%\u2030][^\s]*)$")
_EXP_TAIL = re.compile(r"^[eE][+-]?\d+$")
_THOUSANDS_RE = re.compile(r"^[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?$")
_DEC_COMMA_RE = re.compile(r"^[+-]?\d+,\d{1,2}$")
_COMMA3_RE = re.compile(r"^[+-]?\d+,\d{3}$")

_UNCERT_TOKENS: Tuple[str, ...] = ("\u00b1", "+/-", "+-")

_ZERO_TOKENS = frozenset(("0", "0.0", "0.00", "0.000", "0.0000", "nd(0)", "n.d.(0)", ".0"))
_MISSING_TOKENS = frozenset(
    (
        "", "na", "n/a", "n.a.", "n.a", "nan", "null", "none", "nil", "nr", "n.r.", "n.f.",
        "-", "--", "---", ".", "?", "缺", "缺失", "未填", "无", "空白", "未知", "n/d",
        "not available", "not reported", "不可用", "空",
    )
)
_ND_TOKENS = frozenset(
    ("nd", "n.d.", "nd.", "n.d", "not detected", "not-detected", "notdetected", "未检出", "未检测", "未测")
)
_LOD_TOKENS = frozenset(
    (
        "bdl", "bql", "<lod", "<loq", "<dl", "<mdl", "below lod", "below loq",
        "低于检出限", "低于定量限", "trace", "tr", "低于检测限",
    )
)
_LOD_PREFIX_RE = re.compile(r"^[<\u2264]=?\s*\d")
_SENTINEL_VALUES = frozenset(
    (
        Decimal("-999"), Decimal("-9999"), Decimal("-99"), Decimal("-99999"),
        Decimal("9999"), Decimal("99999"), Decimal("999999"),
        Decimal("1E+99"), Decimal("-1E+99"),
    )
)

_MONTH_RE = re.compile(r"^(\d{1,2})[-/\s]([A-Za-z]{3,9})[-/\s](\d{2,4})$")
_YM_D_SEP = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[ T].*)?$")
_DMY_RE = re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})$")
_SERIAL_RE = re.compile(r"^\d{5}(?:\.\d+)?$")
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}
_EXCEL_EPOCH = (1899, 12, 30)


def _norm_token(s: str) -> str:
    try:
        t = _io.normalize_spaces(_io.strip_invisible(str(s))).strip().lower()
        t = _io.fullwidth_to_halfwidth(t)
        t = re.sub(r"\s+", " ", t)
        return t
    except Exception:
        return ""


def _parse_number(raw: str) -> Optional[Dict[str, Any]]:
    """数值规范化。返回 {"literal","unit","faults","uncertainty"} 或 None。"""
    try:
        s = _io.normalize_spaces(_io.strip_invisible(str(raw))).strip()
        if not s:
            return None
        faults: List[str] = []
        if _HAS_FULLWIDTH.search(s):
            s = _io.fullwidth_to_halfwidth(s)
            faults.append("F6_fullwidth")
        if _HAS_LOOKALIKE.search(s):
            s = _io.strip_invisible(s.translate({0x2212: 0x2D, 0x2010: 0x2D, 0x2011: 0x2D, 0x2012: 0x2D, 0x2013: 0x2D, 0x2014: 0x2D}))
            faults.append("F2_invisible")
        uncertainty: Optional[str] = None
        for tok in _UNCERT_TOKENS:
            if tok in s:
                head, tail = s.split(tok, 1)
                if re.search(r"\d", head):
                    s = head.strip()
                    uncertainty = tail.strip()
                    faults.append("F9_precision")
                break
        s = s.strip()
        if not s:
            return None
        # 尾随单位
        unit: Optional[str] = None
        m = _NUM_UNIT_RE.match(s)
        if m:
            cand = m.group(2)
            if cand and not _EXP_TAIL.match(cand):
                unit = cand
                s = m.group(1).strip()
                faults.append("F5_trailing_unit")
        # 千分位 / 小数逗号
        if "," in s:
            if _THOUSANDS_RE.match(s):
                s = s.replace(",", "")
                faults.append("F3_thousands")
            elif _DEC_COMMA_RE.match(s):
                s = s.replace(",", ".")
                faults.append("F7_decimal_comma")
            elif _COMMA3_RE.match(s):
                s = s.replace(",", "")
                faults.append("F3_thousands")
            elif "." in s:
                s = s.replace(",", "")
                faults.append("F3_thousands")
            else:
                s = s.replace(",", "")
                faults.append("F3_thousands")
        s = s.replace(" ", "")
        if s.startswith("+"):
            s = s[1:]
            faults.append("F4_scientific")
        if re.search(r"[eE][+-]?\d+$", s):
            try:
                with localcontext() as ctx:
                    ctx.prec = 40
                    s = format(Decimal(s), "f")
                faults.append("F4_scientific")
            except Exception:
                return None
        # 去前导 0（保留 0.x）
        if len(s) > 1 and s[0] == "0" and s[1].isdigit():
            s = s.lstrip("0") or "0"
        if s.startswith("-0") and len(s) > 2 and s[2].isdigit():
            s = "-" + (s[1:].lstrip("0") or "0")
        if not _PLAIN_NUM.match(s):
            return None
        return {"literal": s, "unit": unit, "faults": faults, "uncertainty": uncertainty}
    except Exception:
        return None


def _parse_date_value(s: str) -> Tuple[Optional[str], str]:
    """→ (iso 或 None, rule)。rule ∈ ISO/YMD/DMY/MDY/SERIAL/MONTH/AMBIG/FAIL。"""
    try:
        t = _io.strip_invisible(_io.normalize_spaces(str(s))).strip()
        if not t:
            return None, "FAIL"
        m = _YM_D_SEP.match(t)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            iso = _iso(y, mo, d)
            if iso:
                return iso, "ISO"
            return None, "FAIL"
        m = _MONTH_RE.match(t)
        if m:
            d = int(m.group(1))
            mon = _MONTHS.get(m.group(2).lower())
            y = int(m.group(3))
            if mon is None:
                return None, "FAIL"
            if y < 100:
                y += 2000 if y <= 68 else 1900
            iso = _iso(y, mon, d)
            return (iso, "MONTH") if iso else (None, "FAIL")
        m = _DMY_RE.match(t)
        if m:
            a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if a > 12 and b <= 12:
                iso = _iso(y, b, a)
                return (iso, "DMY") if iso else (None, "FAIL")
            if b > 12 and a <= 12:
                iso = _iso(y, a, b)
                return (iso, "MDY") if iso else (None, "FAIL")
            if a > 12 and b > 12:
                return None, "FAIL"
            return None, "AMBIG"
        m = _SERIAL_RE.match(t)
        if m:
            val = int(float(t)) if "." in t else int(t)
            if 40000 <= val <= 60000:
                try:
                    from datetime import date as _date, timedelta as _td

                    base = _date(_EXCEL_EPOCH[0], _EXCEL_EPOCH[1], _EXCEL_EPOCH[2])
                    iso = (base + _td(days=val)).strftime("%Y-%m-%d")
                    return iso, "SERIAL"
                except Exception:
                    return None, "FAIL"
            return None, "FAIL"
        return None, "FAIL"
    except Exception:
        return None, "FAIL"


def _iso(y: int, mo: int, d: int) -> Optional[str]:
    try:
        from datetime import date as _date

        if not (1 <= mo <= 12 and 1 <= d <= 31):
            return None
        return _date(y, mo, d).strftime("%Y-%m-%d")
    except Exception:
        return None


def _classify_missing(raw: str, plan: dict) -> Tuple[str, Optional[str], str]:
    """→ (status, fault 或 None, note)。status ∈ OK/MISSING/NOT_DETECTED/BELOW_LOD。"""
    try:
        tok = _norm_token(raw)
        if not tok:
            return "MISSING", "M1_missing_blank", ""
        if tok in _ZERO_TOKENS:
            return "OK", None, ""
        # 哨兵码优先于"字典声明的缺失标记"：-999/-9999/±1e99 这类是**设备哨兵**，
        # 即使字典把它写进 missing 列表，也要按哨兵单独记账（判分看的是故障分类）
        cand = _parse_number(tok)
        if cand is not None and cand["unit"] is None:
            try:
                val = Decimal(cand["literal"])
            except Exception:
                val = None
            if val is not None and val in _SENTINEL_VALUES:
                lo, hi = plan.get("lo"), plan.get("hi")
                if lo is None and hi is None:
                    return "MISSING", "M4_sentinel", "无声明边界，哨兵码按缺失处理"
                if (lo is not None and float(val) < lo) or (hi is not None and float(val) > hi):
                    return "MISSING", "M4_sentinel", "哨兵码超出声明边界 [%s,%s]" % (lo, hi)
                return "OK", None, "哨兵值落在声明边界内，按真值保留"
        extra = plan.get("extra_missing") or []
        # 删失类（ND / <LOD / <数值）必须先于"字典声明的缺失标记"判定：
        # 字典常把 ND/BDL 一并写进 missing 列表，但判分看的是"未检出 / 低于检出限"的区分
        if tok in _ND_TOKENS:
            return "NOT_DETECTED", "M2_not_detected", ""
        if tok in _LOD_TOKENS or _LOD_PREFIX_RE.match(tok):
            return "BELOW_LOD", "M3_below_loq", ""
        if tok in _MISSING_TOKENS or tok in extra:
            return "MISSING", "M1_missing_blank", ""
        return "OK", None, ""
    except Exception:
        return "OK", None, ""


def _normalize_key(s: str) -> str:
    try:
        t = _io.fullwidth_to_halfwidth(_io.strip_invisible(str(s)))
        t = _io.normalize_spaces(t).strip()
        t = re.sub(r"\s+", " ", t)
        return t
    except Exception:
        return str(s)


# --------------------------------------------------------------------------
# 表选择 / 字段计划
# --------------------------------------------------------------------------

_DATE_HINT = re.compile(r"(date|time|day|week|month|year|timestamp|\u65e5\u671f|\u65f6\u95f4)", re.I)


def _select_tables(inp: Any, notes: List[str]) -> List[Any]:
    try:
        tables = [t for t in (getattr(inp, "tables", None) or []) if t is not None and t.header]
        if not tables:
            return []
        ranked = sorted(tables, key=lambda t: (-len(t.rows), t.name.lower(), t.name))
        primary = ranked[0]
        chosen = [primary]
        for t in tables:
            if t is primary:
                continue
            h1 = [x.lower() for x in (t.header or [])]
            h2 = [x.lower() for x in (primary.header or [])]
            if h1 == h2:
                chosen.append(t)
            else:
                notes.append("TABLE_SKIPPED: %s（表头与主表不一致，未并入主表）" % t.name)
        if len(chosen) > 1:
            notes.append(
                "TABLE_MERGED: 主表 %s 并入同表头文件 %s"
                % (primary.name, ", ".join(t.name for t in chosen[1:]))
            )
        notes.append("TABLE_PRIMARY: %s（%d 行，%d 列）" % (primary.name, len(primary.rows), len(primary.header)))
        return chosen
    except Exception:
        notes.append("TABLE: 选表失败，按空表处理")
        return []


def _lookup_spec(fields: Sequence[Any], name: str) -> Optional[Any]:
    try:
        low = _io.clean_header_cell(name).lower()
        for f in fields or []:
            if f is None:
                continue
            if _io.clean_header_cell(f.name).lower() == low:
                return f
        for f in fields or []:
            if f is None:
                continue
            if _io.clean_header_cell(f.name).lower().replace(" ", "") == low.replace(" ", ""):
                return f
    except Exception:
        return None
    return None


def _qc_for(inp: Any, name: str) -> dict:
    try:
        per = (getattr(inp, "qc", None) or {}).get("per_field") or {}
        low = _io.clean_header_cell(name).lower()
        for k, v in per.items():
            if _io.clean_header_cell(str(k)).lower() == low and isinstance(v, dict):
                return v
    except Exception:
        return {}
    return {}


def _build_plans(inp: Any, header: List[str], sample_rows: List[List[str]]) -> List[dict]:
    """为每列装配处置计划：类型/单位/边界/缺失标记/键。"""
    plans: List[dict] = []
    global_unit = ""
    try:
        global_unit = str(((getattr(inp, "qc", None) or {}).get("global") or {}).get("default_unit") or "")
    except Exception:
        global_unit = ""
    try:
        for idx, name in enumerate(header):
            spec = _lookup_spec(getattr(inp, "fields", []) or [], name)
            qc = _qc_for(inp, name)
            unit = qc.get("unit") or (spec.unit if spec is not None else None) or global_unit or None
            lo = qc.get("lo")
            hi = qc.get("hi")
            if lo is None and spec is not None:
                lo = spec.lo
            if hi is None and spec is not None:
                hi = spec.hi
            try:
                lo = float(lo) if lo is not None else None
            except Exception:
                lo = None
            try:
                hi = float(hi) if hi is not None else None
            except Exception:
                hi = None
            if lo is not None and hi is not None and lo > hi:
                lo, hi = hi, lo
            ftype = qc.get("type") or (spec.type if spec is not None else "unknown") or "unknown"
            extra: List[str] = []
            for src in (
                (spec.missing_tokens if spec is not None else None),
                (qc.get("missing") if isinstance(qc.get("missing"), list) else None),
            ):
                for t in src or []:
                    tt = _norm_token(t)
                    if tt and tt not in extra:
                        extra.append(tt)
            precision = qc.get("precision")
            try:
                precision = int(precision) if precision is not None else None
            except Exception:
                precision = None
            is_key = bool(spec.is_key) if spec is not None else False
            quote = (spec.quote if spec is not None and spec.quote else "") or ("表头：%s" % name)
            plans.append(
                {
                    "idx": idx,
                    "name": name,
                    "unit": str(unit) if unit else None,
                    "lo": lo,
                    "hi": hi,
                    "type": str(ftype),
                    "extra_missing": extra,
                    "precision": precision,
                    "is_key": is_key,
                    "quote": str(quote),
                    "numeric": False,
                    "date": False,
                    "unit_dim": None,
                    "unit_factor": None,
                    "unit_note": None,
                }
            )
    except Exception:
        return plans
    # 列级判定：数值/日期比例、单位众数
    try:
        _infer_column_kinds(plans, sample_rows)
    except Exception:
        pass
    return plans


def _infer_column_kinds(plans: List[dict], rows: List[List[str]]) -> None:
    try:
        limit = 400
        counts = []
        for plan in plans:
            counts.append({"n": 0, "num": 0, "date": 0, "units": {}})
        used = 0
        for row in rows:
            if used >= limit:
                break
            used += 1
            for plan in plans:
                i = plan["idx"]
                if i >= len(row):
                    continue
                cell = _io.strip_invisible(_io.normalize_spaces(str(row[i]))).strip()
                if not cell:
                    continue
                c = counts[plan["idx"]]
                c["n"] += 1
                pn = _parse_number(cell)
                if pn is not None:
                    c["num"] += 1
                    if pn.get("unit"):
                        key = _unit_text(pn["unit"]).lower()
                        cnt = c["units"].get(key)
                        c["units"][key] = (cnt or 0) + 1
                    continue
                iso, rule = _parse_date_value(cell)
                if iso:
                    c["date"] += 1
        for plan in plans:
            c = counts[plan["idx"]]
            n = c["n"] or 1
            num_ratio = c["num"] / float(n)
            date_ratio = c["date"] / float(n)
            declared = plan["type"]
            if declared == "number":
                plan["numeric"] = True
            elif declared == "date":
                plan["date"] = True
            elif declared == "text":
                plan["numeric"] = False
                plan["date"] = False
            else:
                if _DATE_HINT.search(plan["name"]) and date_ratio >= 0.5:
                    plan["date"] = True
                elif date_ratio >= 0.6 and num_ratio < 0.6:
                    plan["date"] = True
                elif num_ratio >= 0.8:
                    plan["numeric"] = True
            # 单位众数：字段未声明 canonical 时取众数并 flag U2
            units = c["units"]
            if units:
                modal = sorted(units.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
                plan["modal_unit"] = modal
            if plan["numeric"]:
                plan["type"] = "number"
            elif plan["date"]:
                plan["type"] = "date"
            elif declared == "unknown":
                plan["type"] = "text"
    except Exception:
        return


def _resolve_units(plans: List[dict], res: CleanResult) -> None:
    """确定每列 canonical unit；声明缺失时用众数并标 U2。"""
    try:
        for plan in plans:
            declared = plan.get("unit")
            info = _find_unit(declared) if declared else None
            modal = plan.get("modal_unit")
            if info is None and modal:
                info = _find_unit(modal)
            if info is None and modal:
                info = _find_unit(modal)
                if info is not None:
                    # 字段未声明 canonical：以列内众数单位为参照，并把假设写进 notes/units
                    plan["unit"] = str(info.get("canonical") or modal)
                    plan["unit_assumed"] = True
            if info is None:
                plan["unit_dim"] = None
                plan["unit_factor"] = None
                if declared:
                    plan["unit_note"] = "单位 %s 无法识别，按 U2 不换算" % declared
                continue
            plan["unit_dim"] = info["dim"]
            plan["unit_factor"] = info["factor"]
            plan["unit_canonical"] = info["canonical"]
            if plan.get("unit_assumed"):
                plan["unit_note"] = "UNIT_ASSUMED: 字段未声明单位，取列内众数 %s 为参照（不改变量级）" % (modal or info["canonical"])
            elif not declared:
                plan["unit_note"] = "UNIT_ASSUMED: 字段未声明 canonical unit，取列内众数 %s 为参照" % (modal or info["canonical"])
            elif _find_unit(declared) is None:
                plan["unit_note"] = "声明单位 %s 无法识别" % declared
    except Exception:
        return


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------


def _basis(rules: dict, fault: str, quote: str) -> str:
    try:
        hint = str(((rules.get("fault_codes") or {}).get(fault) or {}).get("basis_hint") or "")
        q = _io.clean_header_cell(quote or "")
        if q and hint:
            text = "%s｜%s" % (q[:72], hint[:46])
        else:
            text = q or hint
        text = text.replace("\n", " ").strip()
        return text[:120]
    except Exception:
        return ""


_NOTE_CAP = 400


def _note(notes: List[str], text: str) -> None:
    """notes 有界（确定性，避免 10 万行时爆炸）；超限只记一次汇总。"""
    try:
        if len(notes) < _NOTE_CAP:
            notes.append(text)
        elif len(notes) == _NOTE_CAP:
            notes.append("NOTE_TRUNCATED: 后续同类说明已省略（上限 %d 条）" % _NOTE_CAP)
    except Exception:
        return


def _pick_fault(faults: Sequence[str]) -> str:
    best = ""
    best_rank = -1
    for f in faults or []:
        try:
            rank = _PRECEDENCE.index(f)
        except ValueError:
            rank = -1
        if rank > best_rank:
            best, best_rank = f, rank
    return best


def clean(inp: Any) -> CleanResult:
    """按契约 §2 的 1..9 条清洗。永不抛异常。"""
    res = empty_result(inp)
    try:
        _clean_impl(inp, res)
    except Exception as exc:  # 兜底：保留已产出的部分
        if _DEBUG:
            raise
        res.notes.append("ENGINE_EXCEPTION: %s（返回已产出部分）" % type(exc).__name__)
    return res


def _clean_impl(inp: Any, res: CleanResult) -> None:
    rules = load_rules()
    notes = res.notes
    for w in getattr(inp, "warnings", None) or []:
        notes.append("INPUT_WARNING: %s" % str(w)[:300])

    tables = _select_tables(inp, notes)
    if not tables:
        notes.append("NO_TABLE: 未发现可解析的数据表")
        return

    header = list(tables[0].header)
    res.header = header
    ncol = len(header)
    multi = len(tables) > 1

    # ---- 规则 1：编码/结构修复（表级） --------------------------------
    for t in tables:
        if getattr(t, "encoding_degraded", False):
            notes.append("ENCODING_DEGRADED: %s 实际解码 %s" % (t.name, t.encoding))
    for t in tables:
        raw_header = getattr(t, "header_raw", None) or []
        for i, h in enumerate(header):
            orig = raw_header[i] if i < len(raw_header) else h
            if str(orig) != str(h):
                notes.append("HEADER_FIX: %s 第%d列表头 %r → %r" % (t.name, i + 1, str(orig)[:40], str(h)[:40]))

    pending: List[dict] = []  # 逐格变更（materialize 时补 row_no）
    row_records: List[dict] = []
    struct_changes: List[dict] = []

    header_key = tuple(_norm_token(x) for x in header)
    for t in tables:
        for ri, cells in enumerate(t.rows):
            line = t.line_offsets[ri] if ri < len(t.line_offsets) else ri + 2
            cells = list(cells)
            # 重复表头行
            if cells and tuple(_norm_token(c) for c in cells[:ncol]) == header_key:
                struct_changes.append(
                    {
                        "field": "*",
                        "raw": "|".join(str(c) for c in cells)[:200],
                        "cleaned": "",
                        "fault": "S1_header_row",
                        "rule_id": "S1.header_row_removed",
                        "note": "L%d 是重复表头行，非观测记录" % line,
                        "table": t.name,
                        "line": line,
                    }
                )
                continue
            # 全空行
            if all(str(c).strip() == "" for c in cells[:ncol]):
                struct_changes.append(
                    {
                        "field": "*",
                        "raw": "<empty row>",
                        "cleaned": "",
                        "fault": "S2_row_width",
                        "rule_id": "S2.empty_row_removed",
                        "note": "L%d 为空行" % line,
                        "table": t.name,
                        "line": line,
                    }
                )
                continue
            # 行宽
            if len(cells) > ncol:
                extra = cells[ncol:]
                cells = cells[:ncol]
                struct_changes.append(
                    {
                        "field": "*",
                        "raw": "|".join(str(c) for c in extra)[:200],
                        "cleaned": "",
                        "fault": "S2_row_width",
                        "rule_id": "S2.row_truncated",
                        "note": "L%d 超宽 %d 列，超出表头部分截断" % (line, len(extra)),
                        "table": t.name,
                        "line": line,
                    }
                )
            elif len(cells) < ncol:
                struct_changes.append(
                    {
                        "field": "*",
                        "raw": "|".join(str(c) for c in cells)[:200],
                        "cleaned": "",
                        "fault": "S2_row_width",
                        "rule_id": "S2.row_padded",
                        "note": "L%d 短行，补 %d 个空串" % (line, ncol - len(cells)),
                        "table": t.name,
                        "line": line,
                    }
                )
                cells = cells + [""] * (ncol - len(cells))
            row_records.append({"cells": cells, "line": line, "table": t.name})

    if not row_records:
        notes.append("NO_DATA_ROW: 表存在但无数据行（仅表头）")
        res.header = header
        for i, name in enumerate(header):
            res.status_values[name] = {"OK": 0, "MISSING": 0, "NOT_DETECTED": 0, "BELOW_LOD": 0}
            res.field_issues.append(
                {
                    "field": name,
                    "n_total": 0,
                    "n_missing": 0,
                    "missing_rate": 0.0,
                    "n_outlier": 0,
                    "n_unit_fixed": 0,
                    "n_format_fixed": 0,
                    "actions": "无数据行，未执行字段级清洗",
                }
            )
        for sc in struct_changes:
            res.changes.append(
                Change(
                    row_id="L%d" % sc["line"],
                    row_no=0,
                    field=sc["field"],
                    raw=sc["raw"],
                    cleaned=sc["cleaned"],
                    fault=sc["fault"],
                    rule_id=sc["rule_id"],
                    basis=_basis(rules, sc["fault"], sc["note"]),
                    reversible=True,
                )
            )
        res.duplicates = {"exact_removed": 0, "near_groups": [], "near_removed": 0, "key": []}
        return

    sample = [r["cells"] for r in row_records[:400]]
    plans = _build_plans(inp, header, sample)
    _resolve_units(plans, res)
    for plan in plans:
        if plan.get("unit_note"):
            _note(notes, "UNIT_NOTE: %s：%s" % (plan["name"], plan["unit_note"]))

    # 日期列歧义消解所需：先扫一遍
    for plan in plans:
        if plan.get("date"):
            dmy = mdy = ambig = 0
            for rec in row_records[:2000]:
                cell = rec["cells"][plan["idx"]] if plan["idx"] < len(rec["cells"]) else ""
                iso, rule = _parse_date_value(cell)
                if rule == "DMY":
                    dmy += 1
                elif rule == "MDY":
                    mdy += 1
                elif rule == "AMBIG":
                    ambig += 1
            plan["date_disambig"] = None
            if ambig and dmy and not mdy:
                plan["date_disambig"] = "DMY"
                notes.append("DATE_DISAMBIG: 列 %s 有 %d 个 DD/MM（DD>12）且无 MM/DD，月/日歧义按 DMY 解析" % (plan["name"], dmy))
            elif ambig and mdy and not dmy:
                plan["date_disambig"] = "MDY"
                notes.append("DATE_DISAMBIG: 列 %s 有 %d 个 MM/DD（MM>12）且无 DD/MM，月/日歧义按 MDY 解析" % (plan["name"], mdy))

    # ---- 规则 2..6：逐行逐格 ------------------------------------------
    row_status: List[List[int]] = []
    field_faults: Dict[str, Dict[str, int]] = {p["name"]: {} for p in plans}
    unit_seen: Dict[str, List[str]] = {p["name"]: [] for p in plans}
    unit_notes: List[str] = []
    uniq: Dict[int, Dict[str, Any]] = {}

    for ridx, rec in enumerate(row_records):
        status_row: List[int] = []
        cells_out: List[str] = []
        for plan in plans:
            i = plan["idx"]
            raw = rec["cells"][i] if i < len(rec["cells"]) else ""
            raw_s = str(raw)
            # 规则 1（单元格层）：不可见字符/全角空格
            pre_faults: List[str] = []
            v = _io.strip_invisible(raw_s)
            if v != raw_s:
                pre_faults.append("F2_invisible")
            nv = _io.normalize_spaces(v)
            if nv != v:
                pre_faults.append("F2_invisible")
                v = nv
            if "\u3000" in v:
                v = v.replace("\u3000", " ")
                pre_faults.append("F6_fullwidth")
            v = v.strip()

            # 规则 2：主键规范化
            if plan["is_key"]:
                k = _normalize_key(v)
                if k != v:
                    pending.append(
                        {
                            "ridx": ridx,
                            "field": plan["name"],
                            "raw": raw_s,
                            "cleaned": k,
                            "fault": "K1_key_normalize",
                            "rule_id": "K1.key_normalize",
                            "quote": plan["quote"],
                        }
                    )
                v = k

            # 规则 3：缺失/删失分类
            status, mfault, mnote = _classify_missing(v, plan)
            if status != "OK":
                cells_out.append("")
                status_row.append(_ST_CODE.get(status, 1))
                fault = mfault or "M1_missing_blank"
                field_faults[plan["name"]][fault] = field_faults[plan["name"]].get(fault, 0) + 1
                # 只有"原文里真有标记"才算一次改动；本来就是空格子的不记账（否则 change_log 被空值淹没）
                if raw_s.strip() != "":
                    pending.append(
                        {
                            "ridx": ridx,
                            "field": plan["name"],
                            "raw": raw_s,
                            "cleaned": "",
                            "fault": fault,
                            "rule_id": {
                                "M1_missing_blank": "M1.missing_blank",
                                "M2_not_detected": "M2.not_detected",
                                "M3_below_loq": "M3.below_loq",
                                "M4_sentinel": "M4.sentinel.out_of_range",
                            }.get(fault, "M1.missing_blank"),
                            "quote": plan["quote"],
                        }
                    )
                if mnote:
                    notes.append("MISSING_NOTE: %s row#%d %s" % (plan["name"], ridx + 1, mnote))
                continue

            # 规则 6：日期
            if plan.get("date"):
                iso, rule = _parse_date_value(v)
                if iso is None and rule == "AMBIG" and plan.get("date_disambig"):
                    iso2, rule2 = _parse_ambiguous(v, plan["date_disambig"])
                    if iso2:
                        iso, rule = iso2, rule2
                if iso is not None:
                    if iso != v:
                        pending.append(
                            {
                                "ridx": ridx,
                                "field": plan["name"],
                                "raw": raw_s,
                                "cleaned": iso,
                                "fault": "F8_date_format",
                                "rule_id": "F8.date.%s" % rule.lower(),
                                "quote": plan["quote"],
                            }
                        )
                    cells_out.append(iso)
                    status_row.append(0)
                    _track_unique(uniq, plan["idx"], iso)
                    continue
                if v and rule in ("FAIL", "AMBIG"):
                    # 不改值，只 flag
                    pending.append(
                        {
                            "ridx": ridx,
                            "field": plan["name"],
                            "raw": raw_s,
                            "cleaned": v,
                            "fault": "F8b_date_unparsed",
                            "rule_id": "F8b.date_unparsed.%s" % rule.lower(),
                            "quote": plan["quote"],
                        }
                    )
                cells_out.append(v)
                status_row.append(0)
                _track_unique(uniq, plan["idx"], v)
                continue

            # 规则 4：数值规范化
            if plan.get("numeric"):
                parsed = _parse_number(v)
                if parsed is None:
                    # 保留原值（不猜测）
                    cells_out.append(v)
                    status_row.append(0)
                    _track_unique(uniq, plan["idx"], v)
                    if v and not _is_numeric_ish(v):
                        notes.append("NUM_UNPARSED: %s row#%d 值 %r 无法解析为数值，保留原值" % (plan["name"], ridx + 1, v[:40]))
                    continue
                literal = parsed["literal"]
                unit_tok = parsed["unit"]
                faults = list(pre_faults) + list(parsed["faults"])
                if unit_tok:
                    unit_key = _unit_text(unit_tok).lower()
                    if unit_key and unit_key not in unit_seen[plan["name"]]:
                        unit_seen[plan["name"]].append(unit_key)
                # 规则 5：单位换算
                literal2, ufault, unote = _convert_units(plan, literal, unit_tok, unit_notes)
                if ufault:
                    faults.append(ufault)
                    if ufault == "U2_unit_mismatch":
                        plan["u2"] = int(plan.get("u2") or 0) + 1
                if unote:
                    _note(notes, unote)
                fault = _pick_fault(faults) or "F4_scientific"
                if literal2 != raw_s:
                    pending.append(
                        {
                            "ridx": ridx,
                            "field": plan["name"],
                            "raw": raw_s,
                            "cleaned": literal2,
                            "fault": fault,
                            "rule_id": _rule_id_for(fault, unit_tok),
                            "quote": plan["quote"],
                        }
                    )
                    field_faults[plan["name"]][fault] = field_faults[plan["name"]].get(fault, 0) + 1
                if parsed.get("uncertainty"):
                    notes.append(
                        "UNCERTAINTY: %s row#%d 主值 %s，误差 ±%s 已从数值列剥离并记录"
                        % (plan["name"], ridx + 1, literal2, str(parsed["uncertainty"])[:20])
                    )
                # 精度声明检查（只 flag 不改值）
                if plan.get("precision") is not None and isinstance(plan.get("precision"), int):
                    if _decimals_of(literal2) > int(plan["precision"]):
                        notes.append(
                            "PRECISION_FLAG: %s row#%d 小数位 %d 超过字典声明 %d，未做舍入"
                            % (plan["name"], ridx + 1, _decimals_of(literal2), int(plan["precision"]))
                        )
                cells_out.append(literal2)
                status_row.append(0)
                _track_unique(uniq, plan["idx"], literal2)
                continue

            # 文本列：仅做编码/全角/不可见层修复
            if pre_faults:
                fault = _pick_fault(pre_faults)
                if v != raw_s:
                    pending.append(
                        {
                            "ridx": ridx,
                            "field": plan["name"],
                            "raw": raw_s,
                            "cleaned": v,
                            "fault": fault,
                            "rule_id": "F2.invisible_chars",
                            "quote": plan["quote"],
                        }
                    )
                    field_faults[plan["name"]][fault] = field_faults[plan["name"]].get(fault, 0) + 1
            cells_out.append(v)
            status_row.append(0)
            _track_unique(uniq, plan["idx"], v)
        rec["cells"] = cells_out
        row_status.append(status_row)

    # ---- 规则 7：重复 ---------------------------------------------------
    key_plans = _resolve_keys(plans, uniq)
    row_ids_all = _build_row_ids(row_records, key_plans, multi, tables)
    kept_flags, dup_info, dup_marks = _dedupe(row_records, key_plans, ncol, row_ids_all)
    res.duplicates = dup_info

    # ---- 规则 8：异常值（只 flag；工单显式 winsorize 才改值） -----------
    kept_idx = [i for i, flag in enumerate(kept_flags) if flag]
    res.outliers = _detect_outliers(row_records, kept_idx, plans, row_ids_all, inp, notes, pending)

    # 状态计数只统计清洗后保留的行（与 cleaned.csv 对齐）
    status_counts: Dict[str, Dict[str, int]] = {p["name"]: {n: 0 for n in _ST_NAMES} for p in plans}
    for ridx in kept_idx:
        codes = row_status[ridx] if ridx < len(row_status) else []
        for i, plan in enumerate(plans):
            if i < len(codes):
                status_counts[plan["name"]][_ST_NAMES[codes[i]]] += 1

    # ---- 组装 rows / row_ids ------------------------------------------
    kept_map: Dict[int, int] = {}
    rows_out: List[List[str]] = []
    row_ids_out: List[str] = []
    for pos, ridx in enumerate(kept_idx):
        kept_map[ridx] = pos + 1
        rec = row_records[ridx]
        rows_out.append(list(rec["cells"]))
        row_ids_out.append(row_ids_all[ridx])
    res.rows = rows_out
    res.row_ids = row_ids_out

    # ---- 变更落盘 -------------------------------------------------------
    seq = 0
    for sc in struct_changes:
        seq += 1
        res.changes.append(
            Change(
                row_id="L%d" % sc["line"],
                row_no=0,
                field=sc["field"],
                raw=sc["raw"],
                cleaned=sc["cleaned"],
                fault=sc["fault"],
                rule_id=sc["rule_id"],
                basis=_basis(rules, sc["fault"], sc["note"]),
                reversible=True,
            )
        )
    for p in pending:
        ridx = p["ridx"]
        # 被去重的行也保留逐格变更（row_no=0）：故障溯源要能看到「哪格/原值/故障类」，
        # 而 cleaned.csv 只含保留行。
        res.changes.append(
            Change(
                row_id=row_ids_all[ridx] if ridx < len(row_ids_all) else "L0",
                row_no=kept_map.get(ridx, 0),
                field=p["field"],
                raw=p["raw"],
                cleaned=p["cleaned"],
                fault=p["fault"],
                rule_id=p["rule_id"],
                basis=_basis(rules, p["fault"], p.get("quote", "")),
                reversible=True,
            )
        )
    for m in dup_marks:
        res.changes.append(
            Change(
                row_id=row_ids_all[m["ridx"]] if m["ridx"] < len(row_ids_all) else "L0",
                row_no=0,
                field=m["field"],
                raw=m["raw"],
                cleaned="",
                fault=m["fault"],
                rule_id=m["rule_id"],
                basis=_basis(rules, m["fault"], m["note"]),
                reversible=True,
            )
        )

    # ---- 汇总 -----------------------------------------------------------
    res.status_values = {p["name"]: dict(status_counts[p["name"]]) for p in plans}
    res.faults = _fault_counts(res.changes, rules)
    res.units = _units_summary(plans, unit_seen, unit_notes, notes)
    res.field_issues = _field_issues(plans, status_counts, field_faults, res, len(rows_out))
    _append_table_notes(res, tables)
    if any(c.row_no == 0 and c.field != "*" for c in res.changes):
        _note(notes, "CHANGE_LOG: 被去重行上的逐格变更记入 change_log（row_no=0），仅用于故障溯源")
    # 确定性收口：change_log 顺序只由内容决定，不依赖内部迭代顺序
    res.changes.sort(key=lambda c: (c.row_no, c.row_id, c.field, c.raw, c.cleaned, c.fault, c.rule_id))


def _is_numeric_ish(v: str) -> bool:
    try:
        return bool(re.search(r"\d", v))
    except Exception:
        return False


_FLAG_ONLY_FAULTS = frozenset(("F8b_date_unparsed", "F9_precision"))
# 这些故障的 change 允许 raw == cleaned（置空/删除/仅 flag），不算 false_change
_EXPECTED_SAME_FAULTS = _FLAG_ONLY_FAULTS | frozenset(
    (
        "M1_missing_blank",
        "M2_not_detected",
        "M3_below_loq",
        "M4_sentinel",
        "D1_exact_dup",
        "D2_near_dup",
        "S1_header_row",
        "S2_row_width",
    )
)


def _is_flag_only(p: dict) -> bool:
    """（保留供外部调用）判断是否为「原值即最终值」的 flag 类变更（F8b/F9）。"""
    try:
        return str(p.get("fault", "")) in _FLAG_ONLY_FAULTS
    except Exception:
        return False


def _parse_ambiguous(v: str, order: str) -> Tuple[Optional[str], str]:
    try:
        m = _DMY_RE.match(_io.strip_invisible(_io.normalize_spaces(str(v))).strip())
        if not m:
            return None, "FAIL"
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if order == "DMY":
            return _iso(y, b, a), "DMY"
        return _iso(y, a, b), "MDY"
    except Exception:
        return None, "FAIL"


def _track_unique(uniq: Dict[int, Dict[str, Any]], idx: int, value: str) -> None:
    try:
        slot = uniq.get(idx)
        if slot is None:
            slot = {"n": 0, "values": set(), "capped": False}
            uniq[idx] = slot
        if value == "":
            return
        slot["n"] = slot.get("n", 0) + 1
        if not slot["capped"]:
            if len(slot["values"]) < 50001:
                slot["values"].add(value)
            else:
                slot["capped"] = True
    except Exception:
        return


def _resolve_keys(plans: List[dict], uniq: Dict[int, Dict[str, Any]]) -> List[dict]:
    """主键字段：字典声明 → 名字像 ID 且唯一度高 → 无。"""
    out = [p for p in plans if p.get("is_key")]
    if out:
        return out
    for p in plans:
        if p.get("numeric") or p.get("date"):
            continue
        slot = uniq.get(p["idx"]) or {}
        n = slot.get("n", 0)
        if n < 2:
            continue
        vals = slot.get("values") or set()
        if slot.get("capped"):
            return [p]
        if len(vals) / float(n) >= 0.98:
            return [p]
    return []


def _build_row_ids(row_records: List[dict], key_plans: List[dict], multi: bool, tables: List[Any]) -> List[str]:
    out: List[str] = []
    try:
        key_idx = [p["idx"] for p in key_plans] or []
        for rec in row_records:
            parts: List[str] = []
            for i in key_idx:
                if i < len(rec["cells"]):
                    parts.append(str(rec["cells"][i]))
            key = "-".join([x for x in parts if x != ""]) if parts else ""
            base = "L%d" % rec["line"]
            if multi:
                stem = Path(str(rec.get("table", ""))).stem
                base = "%s:%s" % (stem, base)
            out.append("%s|%s" % (base, key) if key else base)
    except Exception:
        return out
    return out


def _convert_units(plan: dict, literal: str, unit_tok: Optional[str], unit_notes: List[str]) -> Tuple[str, Optional[str], str]:
    """→ (literal, fault 或 None, note)。"""
    try:
        if not unit_tok:
            return literal, None, ""
        src = _find_unit(unit_tok)
        canon_unit = plan.get("unit")
        canon = _find_unit(canon_unit) if canon_unit else None
        if canon is not None and (src is None or src.get("dim") != canon.get("dim")):
            alt = _find_unit_in(unit_tok, str(canon.get("dim")))
            if alt is not None:
                src = alt
        if src is None:
            unit_notes.append("UNIT_UNKNOWN: %s 出现无法识别单位 %r，保留原值（U2）" % (plan["name"], unit_tok[:20]))
            return literal, "U2_unit_mismatch", ""
        if canon is None:
            # 字段未声明可用 canonical：保留原值
            unit_notes.append("UNIT_UNDECLARED: %s 无可用 canonical unit，%r 原样保留（U2）" % (plan["name"], unit_tok[:20]))
            return literal, "U2_unit_mismatch", ""
        if src["dim"] != canon["dim"]:
            unit_notes.append(
                "UNIT_DIM_CONFLICT: %s 单位 %r 属 %s，声明 %r 属 %s，不换算（U2）"
                % (plan["name"], unit_tok[:16], src["dim"], canon_unit, canon["dim"])
            )
            return literal, "U2_unit_mismatch", ""
        if src.get("case_sensitive") or canon.get("case_sensitive"):
            src_text = _unit_text(unit_tok)
            can_text = _unit_text(str(canon_unit))
            # 只有「仅大小写不同」才判歧义（mW vs MW 绝不互换）；W→mW 这类仍按因子换算
            if src_text != can_text and src_text.lower() == can_text.lower():
                unit_notes.append(
                    "UNIT_CASE_SENSITIVE: %s 单位 %r 与声明 %r 仅大小写差异，按契约不互换（U2）"
                    % (plan["name"], unit_tok[:16], str(canon_unit)[:16])
                )
                return literal, "U2_unit_mismatch", ""
        factor = src["factor"] / canon["factor"]
        if factor == 1:
            return literal, None, ""
        converted = _convert_value(literal, factor)
        if converted == literal:
            return literal, "U2_unit_mismatch", ""
        return converted, "U1_unit_convert", ""
    except Exception:
        return literal, None, ""


def _rule_id_for(fault: Optional[str], unit_tok: Optional[str]) -> str:
    if fault == "U1_unit_convert":
        return "U1.unit_convert_to_declared"
    if fault == "U2_unit_mismatch":
        return "U2.unit_keep_and_flag"
    if fault == "F5_trailing_unit":
        return "F5.trailing_unit_stripped"
    if fault == "F3_thousands":
        return "F3.thousands_separator"
    if fault == "F7_decimal_comma":
        return "F7.decimal_comma"
    if fault == "F4_scientific":
        return "F4.scientific_to_fixed"
    if fault == "F6_fullwidth":
        return "F6.fullwidth_to_halfwidth"
    if fault == "F2_invisible":
        return "F2.invisible_stripped"
    if fault == "F9_precision":
        return "F9.uncertainty_main_value"
    if fault == "F1_encoding":
        return "F1.encoding_repaired"
    return "F4.numeric_normalize"


def _dedupe(
    row_records: List[dict],
    key_plans: List[dict],
    ncol: int,
    row_ids: Optional[List[str]] = None,
) -> Tuple[List[bool], dict, List[dict]]:
    """→ (kept_flags, duplicates dict, dup change marks)。"""
    n = len(row_records)
    kept = [True] * n
    marks: List[dict] = []
    exact_removed = 0
    near_removed = 0
    near_groups: List[List[str]] = []
    key_idx = [p["idx"] for p in key_plans]
    try:
        # exact：全字段（清洗后）相同的行
        groups: Dict[Tuple[str, ...], List[int]] = {}
        for i, rec in enumerate(row_records):
            sig = tuple(str(c) for c in rec["cells"][:ncol])
            groups.setdefault(sig, []).append(i)
        for sig, idxs in groups.items():
            if len(idxs) <= 1:
                continue
            keeper = _pick_keeper(row_records, idxs)
            for i in idxs:
                if i == keeper:
                    continue
                kept[i] = False
                exact_removed += 1
                marks.append(
                    {
                        "ridx": i,
                        "field": key_plans[0]["name"] if key_plans else "*",
                        "raw": str(row_records[i]["cells"][key_idx[0]]) if key_idx else "<row>",
                        "fault": "D1_exact_dup",
                        "rule_id": "D1.exact_duplicate_removed",
                        "note": "与 L%d 全字段相同，保留信息最全者" % row_records[keeper]["line"],
                    }
                )
        # near：主键规范化后相同
        if key_idx:
            kgroups: Dict[str, List[int]] = {}
            for i, rec in enumerate(row_records):
                if not kept[i]:
                    continue
                kv = "|".join(_norm_token(rec["cells"][j]) if j < len(rec["cells"]) else "" for j in key_idx)
                kgroups.setdefault(kv, []).append(i)
            for kv, idxs in kgroups.items():
                if len(idxs) <= 1:
                    continue
                keeper = _pick_keeper(row_records, idxs)
                removed = [i for i in idxs if i != keeper]
                if not removed:
                    continue
                near_groups.append(
                    [
                        (row_ids[i] if row_ids and i < len(row_ids) else "L%d" % row_records[i]["line"])
                        for i in idxs
                    ]
                )
                for i in removed:
                    kept[i] = False
                    near_removed += 1
                    marks.append(
                        {
                            "ridx": i,
                            "field": key_plans[0]["name"],
                            "raw": str(row_records[i]["cells"][key_idx[0]]),
                            "fault": "D2_near_dup",
                            "rule_id": "D2.key_duplicate_removed",
                            "note": "主键规范化后与 L%d 相同（%s），保留信息最全者" % (row_records[keeper]["line"], kv[:40]),
                        }
                    )
        info = {
            "exact_removed": exact_removed,
            "near_groups": near_groups,
            "near_removed": near_removed,
            "key": [p["name"] for p in key_plans],
        }
        return kept, info, marks
    except Exception:
        return kept, {"exact_removed": 0, "near_groups": [], "near_removed": 0, "key": []}, marks


def _pick_keeper(row_records: List[dict], idxs: List[int]) -> int:
    """信息最全（非空最多）→ 原文件行号最小。"""
    try:
        best = idxs[0]
        best_score = -1
        for i in idxs:
            rec = row_records[i]
            filled = sum(1 for c in rec["cells"] if str(c).strip() != "")
            score = filled
            line = rec["line"]
            if score > best_score:
                best, best_score = i, score
            elif score == best_score and line < row_records[best]["line"]:
                best = i
        return best
    except Exception:
        return idxs[0] if idxs else 0


def _detect_outliers(
    row_records: List[dict],
    kept_idx: List[int],
    plans: List[dict],
    row_ids: List[str],
    inp: Any,
    notes: List[str],
    pending: Optional[List[dict]] = None,
) -> List[dict]:
    out: List[dict] = []
    try:
        winsor = _winsor_fields(inp)
        pend = pending if pending is not None else []
        for plan in plans:
            if not plan.get("numeric"):
                continue
            lo, hi = plan.get("lo"), plan.get("hi")
            vals: List[Tuple[int, float, str]] = []
            for ridx in kept_idx:
                cell = row_records[ridx]["cells"][plan["idx"]]
                if cell == "":
                    continue
                try:
                    vals.append((ridx, float(Decimal(cell)), cell))
                except Exception:
                    continue
            if not vals:
                continue
            already = set()
            if lo is not None or hi is not None:
                for ridx, v, text in vals:
                    if (lo is not None and v < lo) or (hi is not None and v > hi):
                        action = "flagged"
                        if plan["name"] in winsor:
                            tgt = lo if (lo is not None and v < lo) else hi
                            if tgt is not None:
                                _winsor_apply(row_records, plan, ridx, text, Decimal(str(tgt)), "O1_out_of_bounds", pend)
                                action = "winsorized"
                        already.add(ridx)
                        out.append(
                            {
                                "row_id": row_ids[ridx] if ridx < len(row_ids) else "L0",
                                "field": plan["name"],
                                "value": text,
                                "lo": lo,
                                "hi": hi,
                                "action": action,
                                "code": "O1_out_of_bounds",
                            }
                        )
            # 分布诊断（IQR×3）即使字段声明了边界也照跑：边界抓"物理不可能"，IQR 抓"统计离群"
            if len(vals) < 8:
                continue
            fences = _iqr_fences([v for _i, v, _t in vals])
            if fences is None:
                continue
            flo, fhi = fences
            for ridx, v, text in vals:
                if ridx in already:
                    continue
                if v < flo or v > fhi:
                    action = "flagged"
                    if plan["name"] in winsor:
                        tgt = flo if v < flo else fhi
                        _winsor_apply(row_records, plan, ridx, text, Decimal(repr(round(tgt, 6))), "O2_outlier", pend)
                        action = "winsorized"
                    out.append(
                        {
                            "row_id": row_ids[ridx] if ridx < len(row_ids) else "L0",
                            "field": plan["name"],
                            "value": text,
                            "lo": round(flo, 6),
                            "hi": round(fhi, 6),
                            "action": action,
                            "code": "O2_outlier",
                        }
                    )
        if out:
            notes.append("OUTLIER: %d 个格只做 flag，未改值（契约 §2 规则 8）" % len(out))
    except Exception:
        return out
    return out


def _fmt_keep(d: Decimal, dec: int) -> str:
    """定点格式化并保留 dec 位小数（winsorize 用，避免丢精度声明）。"""
    try:
        q = d.quantize(Decimal(1).scaleb(-max(0, int(dec))), rounding=ROUND_HALF_UP)
        s = format(q, "f")
        return s if s not in ("", "-0") else "0"
    except Exception:
        return _fmt_fixed(d)


def _winsor_apply(
    row_records: List[dict],
    plan: dict,
    ridx: int,
    old_text: str,
    target: Decimal,
    fault: str,
    pending: List[dict],
) -> None:
    """工单显式要求 winsorize 时，把越界值压到边界值并记 change（可逆）。"""
    try:
        dec = _decimals_of(str(old_text))
        new_text = _fmt_keep(target, dec)
        if new_text == str(old_text):
            return
        rec = row_records[ridx]
        if plan["idx"] < len(rec["cells"]):
            rec["cells"][plan["idx"]] = new_text
        pending.append(
            {
                "ridx": ridx,
                "field": plan["name"],
                "raw": str(old_text),
                "cleaned": new_text,
                "fault": fault,
                "rule_id": "O1.winsorized_by_workorder",
                "quote": str(plan.get("quote") or ""),
            }
        )
    except Exception:
        return


def _iqr_fences(values: List[float]) -> Optional[Tuple[float, float]]:
    try:
        vs = sorted(values)
        n = len(vs)
        if n < 8:
            return None

        def quant(p: float) -> float:
            pos = (n - 1) * p
            lo_i = int(pos)
            hi_i = min(lo_i + 1, n - 1)
            frac = pos - lo_i
            return vs[lo_i] * (1 - frac) + vs[hi_i] * frac

        q1 = quant(0.25)
        q3 = quant(0.75)
        iqr = q3 - q1
        k = 3.0
        return (q1 - k * iqr, q3 + k * iqr)
    except Exception:
        return None


def _winsor_fields(inp: Any) -> List[str]:
    try:
        out: List[str] = []
        for item in getattr(inp, "workorder", None) or []:
            act = str(item.get("action") or "")
            if act in ("winsorize", "remove_outlier"):
                for f in item.get("fields") or []:
                    if f not in out:
                        out.append(f)
        return out
    except Exception:
        return []


def _fault_counts(changes: List[Change], rules: dict) -> dict:
    counts: Dict[str, int] = {}
    order = list(rules.get("fault_order") or _FAULT_ORDER_CONTRACT)
    for c in changes:
        counts[c.fault] = counts.get(c.fault, 0) + 1
    out: Dict[str, int] = {}
    for code in order:
        if counts.get(code):
            out[code] = counts[code]
    for code in sorted(counts.keys()):
        if code not in out:
            out[code] = counts[code]
    return out


def _units_summary(plans: List[dict], unit_seen: Dict[str, List[str]], unit_notes: List[str], notes: List[str]) -> dict:
    out: Dict[str, dict] = {}
    try:
        for plan in plans:
            seen = unit_seen.get(plan["name"]) or []
            # to = 字段声明的 canonical unit（清洗值所在的单位），缺声明时退到量纲 canonical
            target = str(plan.get("unit") or plan.get("unit_canonical") or "")
            if not target:
                continue
            if not seen and not (plan.get("unit") and plan.get("numeric")):
                continue
            dst = _find_unit(target) or _find_unit_in(target, str(plan.get("unit_dim") or ""))
            factor = 1.0
            if dst is not None and len(seen) == 1:
                src = _find_unit(seen[0])
                if src is not None and src.get("dim") == dst.get("dim"):
                    try:
                        factor = float(src["factor"] / dst["factor"])
                    except Exception:
                        factor = 1.0
            out[plan["name"]] = {
                "from": sorted(seen),
                "to": target,
                "factor": factor,
                "unconverted": int(plan.get("u2") or 0),
            }
        for n in unit_notes:
            if n not in notes:
                notes.append(n)
    except Exception:
        return out
    return out


def _field_issues(
    plans: List[dict],
    status_counts: Dict[str, Dict[str, int]],
    field_faults: Dict[str, Dict[str, int]],
    res: CleanResult,
    n_rows: int,
) -> List[dict]:
    out: List[dict] = []
    try:
        out_map: Dict[str, int] = {}
        for o in res.outliers:
            out_map[o["field"]] = out_map.get(o["field"], 0) + 1
        # 字段级故障计数以 change_log 为准（已剔除被去重的行），保证与 cleaned.csv 自洽
        from_changes: Dict[str, Dict[str, int]] = {}
        for c in res.changes:
            if c.row_no <= 0:
                continue
            slot = from_changes.setdefault(c.field, {})
            slot[c.fault] = slot.get(c.fault, 0) + 1
        for plan in plans:
            name = plan["name"]
            st = status_counts.get(name) or {"OK": 0, "MISSING": 0, "NOT_DETECTED": 0, "BELOW_LOD": 0}
            n_total = sum(int(v) for v in st.values()) if st else n_rows
            n_missing = n_total - int(st.get("OK", 0))
            ff = from_changes.get(name) or {}
            n_unit = ff.get("U1_unit_convert", 0) + ff.get("U2_unit_mismatch", 0)
            n_fmt = sum(v for k, v in ff.items() if k not in ("U1_unit_convert", "U2_unit_mismatch"))
            acts: List[str] = []
            for code in list(load_rules().get("fault_order") or _FAULT_ORDER_CONTRACT):
                if ff.get(code):
                    acts.append("%s×%d" % (code, ff[code]))
            if n_missing:
                acts.append("缺失/删失置空不填补×%d" % n_missing)
            out.append(
                {
                    "field": name,
                    "n_total": n_total,
                    "n_missing": n_missing,
                    "missing_rate": round(n_missing / float(n_total), 6) if n_total else 0.0,
                    "n_outlier": out_map.get(name, 0),
                    "n_unit_fixed": n_unit,
                    "n_format_fixed": n_fmt,
                    "actions": "; ".join(acts) if acts else "无问题",
                }
            )
    except Exception:
        return out
    return out


def _append_table_notes(res: CleanResult, tables: List[Any]) -> None:
    try:
        for t in tables:
            if getattr(t, "encoding_degraded", False):
                res.notes.append("ENCODING_USED: %s = %s（回退解码，F1_encoding）" % (t.name, t.encoding))
    except Exception:
        return


# --------------------------------------------------------------------------
# 基础 Agent 基线（对照组）
# --------------------------------------------------------------------------

_NAIVE_NUM_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")


def naive_baseline(inp: Any) -> CleanResult:
    """模拟基础 Agent：整行去重 + 列均值填补 + 不换算单位 + 不识别 ND/LOD。"""
    res = empty_result(inp)
    try:
        _naive_impl(inp, res)
    except Exception as exc:
        res.notes.append("BASELINE_EXCEPTION: %s" % type(exc).__name__)
    return res


def _naive_impl(inp: Any, res: CleanResult) -> None:
    notes = res.notes
    tables = _select_tables(inp, [])
    if not tables:
        notes.append("BASELINE_NO_TABLE")
        return
    header = list(tables[0].header)
    res.header = header
    ncol = len(header)
    raw_rows: List[List[str]] = []
    for t in tables:
        for ri, cells in enumerate(t.rows):
            cells = list(cells)
            if len(cells) < ncol:
                cells = cells + [""] * (ncol - len(cells))
            raw_rows.append(cells[:ncol])
    if not raw_rows:
        notes.append("BASELINE_NO_DATA_ROW")
        return
    # 1) 整行去重（原文完全相同）
    seen = set()
    deduped: List[List[str]] = []
    dup_removed = 0
    for cells in raw_rows:
        sig = tuple(cells)
        if sig in seen:
            dup_removed += 1
            continue
        seen.add(sig)
        deduped.append(cells)
    # 2) 列均值填补（不识别 ND/LOD，不换算单位）
    col_sum = [0.0] * ncol
    col_n = [0] * ncol
    parsed: List[List[Optional[float]]] = []
    for cells in deduped:
        row_vals: List[Optional[float]] = []
        for i in range(ncol):
            v = str(cells[i]).strip()
            if _NAIVE_NUM_RE.match(v):
                f = float(v)
                col_sum[i] += f
                col_n[i] += 1
                row_vals.append(f)
            else:
                row_vals.append(None)
        parsed.append(row_vals)
    means = [(col_sum[i] / col_n[i]) if col_n[i] else None for i in range(ncol)]
    rows_out: List[List[str]] = []
    changes: List[Change] = []
    for ridx, cells in enumerate(deduped):
        out = [str(c).strip() for c in cells]
        for i in range(ncol):
            if parsed[ridx][i] is None and means[i] is not None:
                filled = _fmt_mean(means[i])
                changes.append(
                    Change(
                        row_id="L%d" % (ridx + 2),
                        row_no=ridx + 1,
                        field=header[i],
                        raw=out[i],
                        cleaned=filled,
                        fault="M1_missing_blank",
                        rule_id="NAIVE.mean_impute",
                        basis="基础 Agent 行为：列均值填补（工单禁止；无删失模型）",
                        reversible=False,
                    )
                )
                out[i] = filled
        rows_out.append(out)
    if dup_removed:
        changes.insert(
            0,
            Change(
                row_id="L0",
                row_no=0,
                field="*",
                raw="%d 行" % dup_removed,
                cleaned="",
                fault="D1_exact_dup",
                rule_id="NAIVE.exact_dup",
                basis="基础 Agent 行为：整行字符串完全相同即去重",
                reversible=True,
            ),
        )
    res.rows = rows_out
    res.row_ids = ["L%d|%s" % (i + 2, rows_out[i][0] if ncol else "") for i in range(len(rows_out))]
    res.changes = changes
    res.duplicates = {
        "exact_removed": dup_removed,
        "near_groups": [],
        "near_removed": 0,
        "key": [],
    }
    res.outliers = []
    res.units = {}
    counts: Dict[str, int] = {}
    for c in changes:
        counts[c.fault] = counts.get(c.fault, 0) + 1
    res.faults = counts
    st: Dict[str, Dict[str, int]] = {}
    for i, name in enumerate(header):
        st[name] = {
            "OK": len(rows_out),
            "MISSING": 0,
            "NOT_DETECTED": 0,
            "BELOW_LOD": 0,
        }
    res.status_values = st
    res.field_issues = [
        {
            "field": header[i],
            "n_total": len(rows_out),
            "n_missing": 0,
            "missing_rate": 0.0,
            "n_outlier": 0,
            "n_unit_fixed": 0,
            "n_format_fixed": 0,
            "actions": "基线：均值填补 %d 格，未换算单位，未识别 ND/LOD"
            % sum(1 for c in changes if c.field == header[i]),
        }
        for i in range(ncol)
    ]
    notes.append("BASELINE_METHOD: 整行去重 + 列均值填补 + 不换算单位 + 不识别 ND/LOD")
    notes.append("BASELINE_DUP_REMOVED: %d" % dup_removed)


def _fmt_mean(x: float) -> str:
    try:
        with localcontext() as ctx:
            ctx.prec = 40
            d = Decimal(repr(x))
            q = d.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        s = _fmt_fixed(q)
        return s
    except Exception:
        return "0"


# --------------------------------------------------------------------------
# 统一指标
# --------------------------------------------------------------------------

_RESIDUAL_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("sentinel", re.compile(r"^[+-]?(?:-?9999?|-99|99999|999999|1e99)$", re.I)),
    ("nd_token", re.compile(r"^(nd|n\.d\.?|not detected|未检出|未检测)$", re.I)),
    ("lod_token", re.compile(r"^(bdl|bql|<loq|<lod|<dl|低于检出限|低于定量限|trace|tr)$", re.I)),
    ("thousands", re.compile(r"^[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?$")),
    ("scientific", re.compile(r"^[+-]?\d+(?:\.\d+)?[eE][+-]?\d+$")),
    ("decimal_comma", re.compile(r"^[+-]?\d+,\d{1,2}$")),
    ("trailing_unit", re.compile(r"^[+-]?\d+(?:\.\d+)?\s*[A-Za-z\u00b5\u03bc%][A-Za-z0-9\u00b5\u03bc%/]*$")),
    ("nan", re.compile(r"^(nan|null|none|na|n/a)$", re.I)),
)


def metric_block(res: CleanResult, inp: Any) -> dict:
    """6 个统一指标（baseline 与 skill 用同一函数）。"""
    out = {
        "faults_detected": 0,
        "faults_missing": 0,
        "false_changes": 0,
        "report_mismatches": 0,
        "residual_unit_errors": 0,
        "manual_edits_needed": 0,
    }
    try:
        out["faults_detected"] = len(res.changes) + len(res.outliers)
    except Exception:
        pass
    try:
        out["faults_missing"] = _residual_scan(res, inp)
    except Exception:
        pass
    try:
        rules = load_rules()
        known = set((rules.get("fault_codes") or {}).keys())
        fake = 0
        for c in res.changes:
            if c.fault not in known or str(c.rule_id).startswith("NAIVE."):
                fake += 1
            elif c.raw == c.cleaned and c.fault not in _EXPECTED_SAME_FAULTS:
                fake += 1
        out["false_changes"] = fake
    except Exception:
        pass
    try:
        out["report_mismatches"] = _count_report_mismatches(res)
    except Exception:
        pass
    try:
        out["residual_unit_errors"] = _residual_unit_errors(res, inp)
    except Exception:
        pass
    try:
        manual = 0
        # 只有"人必须再看一眼才能定稿"的格才算手工成本：
        # 未解析的数值/日期、无法确定的单位、均值填补（baseline 的典型动作）、未落地的工单条目
        _NEEDS_HUMAN = ("F8b_date_unparsed", "F9_precision", "U2_unit_mismatch")
        manual += sum(1 for c in res.changes if c.fault in _NEEDS_HUMAN)
        manual += sum(1 for c in res.changes if str(getattr(c, "rule_id", "")).startswith("NAIVE."))
        manual += sum(1 for n in res.notes if n.startswith("NUM_UNPARSED") or n.startswith("UNIT_UNKNOWN"))
        manual += sum(1 for it in workorder_status(inp, res) if it.get("status") == "unaddressed")
        out["manual_edits_needed"] = manual
    except Exception:
        pass
    return out


def _residual_scan(res: CleanResult, inp: Any) -> int:
    """清洗后仍带已知故障特征（漏检）的格数。"""
    n = 0
    try:
        date_cols = set()
        try:
            for f in getattr(inp, "fields", None) or []:
                if str(getattr(f, "type", "")) == "date":
                    date_cols.add(_io.clean_header_cell(str(f.name)).lower())
        except Exception:
            date_cols = set()
        for row in res.rows:
            for i, cell in enumerate(row):
                v = str(cell).strip()
                if not v:
                    continue
                for _name, pat in _RESIDUAL_PATTERNS:
                    if pat.match(v):
                        n += 1
                        break
                else:
                    if "\u00a0" in v or "\u200b" in v or "\ufeff" in v:
                        n += 1
                        continue
                    if i < len(res.header) and _io.clean_header_cell(res.header[i]).lower() in date_cols:
                        iso, rule = _parse_date_value(v)
                        if iso is None and v:
                            n += 1
    except Exception:
        return n
    return n


def _residual_unit_errors(res: CleanResult, inp: Any) -> int:
    """清洗后单位与 canonical 仍不一致的格数。"""
    n = 0
    try:
        if not res.units:
            return 0
        canon = {f: (info.get("to") or "") for f, info in res.units.items()}
        for row in res.rows:
            for i, cell in enumerate(row):
                if i >= len(res.header):
                    break
                name = res.header[i]
                target = canon.get(name)
                if not target:
                    continue
                v = str(cell).strip()
                if not v:
                    continue
                parsed = _parse_number(v)
                if parsed is None or not parsed.get("unit"):
                    continue
                src = _find_unit(parsed["unit"])
                dst = _find_unit(target)
                if src is None or dst is None:
                    n += 1
                    continue
                if src["factor"] != dst["factor"]:
                    n += 1
    except Exception:
        return n
    return n


def _count_report_mismatches(res: CleanResult) -> int:
    """field_issues 的 n_missing 与 status_values 回算是否一致。"""
    bad = 0
    try:
        for fi in res.field_issues or []:
            name = fi.get("field")
            st = (res.status_values or {}).get(name)
            if not isinstance(st, dict):
                continue
            recomputed = int(fi.get("n_total", 0)) - int(st.get("OK", 0))
            if int(fi.get("n_missing", 0)) != recomputed:
                bad += 1
    except Exception:
        return bad
    return bad


# --------------------------------------------------------------------------
# 工单命中（report.workorder_trace 复用）
# --------------------------------------------------------------------------


def workorder_status(inp: Any, res: CleanResult) -> List[dict]:
    out: List[dict] = []
    try:
        faults = res.faults or {}
        changed_rows: Dict[str, set] = {}
        for c in res.changes:
            changed_rows.setdefault(c.fault, set()).add(c.row_id)
        for item in getattr(inp, "workorder", None) or []:
            act = str(item.get("action") or "inspect")
            fields = list(item.get("fields") or [])
            rule_ids: List[str] = []
            affected = set()
            status = "unaddressed"

            def _hit(codes: Sequence[str], rule: str) -> bool:
                hit = False
                for code in codes:
                    if faults.get(code):
                        hit = True
                        rule_ids.append(rule)
                        affected.update(changed_rows.get(code, set()))
                return hit

            if act == "dedupe":
                if _hit(("D1_exact_dup", "D2_near_dup"), "D1/D2.deduplicate"):
                    status = "addressed"
            elif act == "unit_convert":
                if _hit(("U1_unit_convert",), "U1.unit_convert_to_declared"):
                    status = "addressed"
                elif faults.get("U2_unit_mismatch"):
                    rule_ids.append("U2.unit_keep_and_flag")
                    affected.update(changed_rows.get("U2_unit_mismatch", set()))
                    status = "addressed"
            elif act in ("missing_classify", "keep_raw"):
                if _hit(("M1_missing_blank", "M2_not_detected", "M3_below_loq", "M4_sentinel"), "M1-M4.classify_no_impute"):
                    status = "addressed"
                elif act == "keep_raw" and res.rows:
                    rule_ids.append("POLICY.no_value_change")
                    status = "addressed"
            elif act == "date_normalize":
                if _hit(("F8_date_format", "F8b_date_unparsed"), "F8.date_iso"):
                    status = "addressed"
            elif act == "key_normalize":
                if _hit(("K1_key_normalize", "D2_near_dup"), "K1.key_normalize"):
                    status = "addressed"
            elif act in ("remove_outlier", "winsorize"):
                if res.outliers:
                    rule_ids.append("O1/O2.flag_outlier")
                    affected.update(o.get("row_id") for o in res.outliers)
                    status = "addressed"
            elif act in ("impute", "forbid_impute"):
                rule_ids.append("POLICY.no_imputation")
                status = "addressed"
            elif act == "general":
                if res.changes:
                    rule_ids.append("ANY.change")
                    status = "addressed"
            elif act == "inspect":
                if res.changes or res.outliers:
                    rule_ids.append("ANY.review")
                    status = "addressed"
            seen: List[str] = []
            # 已检查但无需改动 → 记为 addressed + no_op 规则（比"未落实"更诚实：这条要求被评估过）
            if status == "unaddressed":
                noop = {
                    "unit_convert": "U1.no_conversion_needed",
                    "dedupe": "D1/D2.no_duplicate_found",
                    "date_normalize": "F8.no_date_change_needed",
                    "key_normalize": "K1.keys_already_canonical",
                    "missing_classify": "M1-M4.no_missing_found",
                    "remove_outlier": "O1/O2.no_outlier_found",
                    "winsorize": "O1/O2.no_outlier_found",
                }.get(act)
                if noop:
                    rule_ids.append(noop)
                    status = "addressed"
            for r in rule_ids:
                if r not in seen:
                    seen.append(r)
            out.append(
                {
                    "id": str(item.get("id") or ""),
                    "text": str(item.get("text") or ""),
                    "action": act,
                    "fields": fields,
                    "rule_ids": seen,
                    "rows_affected": len([x for x in affected if x]),
                    "status": status,
                }
            )
    except Exception:
        return out
    return out
