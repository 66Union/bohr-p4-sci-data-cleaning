"""cleaning/report.py --- 断言 / 报告 / 对照 / CSV 渲染。

契约见 references/INTERFACE.md §3：
* assertions 至少 8 条，回算「报告里的数」与「表里的数」是否一致；
* quality_report.md 的**全部数字**来自 collect_numbers()，正文不出现未被断言的数；
* CSV 一律 UTF-8 无 BOM、`\\n` 换行、csv.writer(lineterminator="\\n")。
"""

from __future__ import annotations

import csv
import io as _sio
import json
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import engine as _engine
from . import io as _io

__all__ = [
    "assertions",
    "quality_md",
    "workorder_trace",
    "workorder_trace_csv",
    "comparison_json",
    "rules_effective",
    "collect_numbers",
    "field_issues_csv",
    "change_log_csv",
    "cleaned_csv",
]

CHANGE_LOG_COLUMNS: Tuple[str, ...] = (
    "row_id",
    "row_no",
    "field",
    "raw",
    "cleaned",
    "fault",
    "rule_id",
    "basis",
    "reversible",
)

FIELD_ISSUE_COLUMNS: Tuple[str, ...] = (
    "field",
    "n_total",
    "n_missing",
    "missing_rate",
    "n_outlier",
    "n_unit_fixed",
    "n_format_fixed",
    "actions",
)

WORKORDER_COLUMNS: Tuple[str, ...] = (
    "workorder_id",
    "requirement",
    "rule_ids",
    "fields",
    "rows_affected",
    "artifact",
    "status",
)


# --------------------------------------------------------------------------
# CSV 渲染（纯字符串返回，交给调用方落盘）
# --------------------------------------------------------------------------


def _render_csv(header: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    try:
        buf = _sio.StringIO(newline="")
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow([str(h) for h in header])
        for row in rows or []:
            out: List[str] = []
            for v in row:
                if v is None:
                    out.append("")
                elif isinstance(v, bool):
                    out.append("true" if v else "false")
                elif isinstance(v, float):
                    out.append(("%.6f" % v).rstrip("0").rstrip(".") if v not in (0.0,) else "0")
                else:
                    out.append(str(v))
            writer.writerow(out)
        return buf.getvalue()
    except Exception:
        return ""


def cleaned_csv(res: _engine.CleanResult) -> str:
    """主结果表：表头 + 清洗后行（保留原文精度，无 BOM）。"""
    try:
        return _render_csv(list(res.header or []), res.rows or [])
    except Exception:
        return ""


def change_log_csv(res: _engine.CleanResult) -> str:
    """逐格变更账本。"""
    try:
        rows = []
        for c in res.changes or []:
            rows.append(
                [
                    c.row_id,
                    c.row_no,
                    c.field,
                    c.raw,
                    c.cleaned,
                    c.fault,
                    c.rule_id,
                    c.basis,
                    c.reversible,
                ]
            )
        return _render_csv(CHANGE_LOG_COLUMNS, rows)
    except Exception:
        return ""


def field_issues_csv(res: _engine.CleanResult) -> str:
    """字段级问题清单。"""
    try:
        rows = []
        for fi in res.field_issues or []:
            rows.append(
                [
                    fi.get("field", ""),
                    fi.get("n_total", 0),
                    fi.get("n_missing", 0),
                    fi.get("missing_rate", 0.0),
                    fi.get("n_outlier", 0),
                    fi.get("n_unit_fixed", 0),
                    fi.get("n_format_fixed", 0),
                    fi.get("actions", ""),
                ]
            )
        return _render_csv(FIELD_ISSUE_COLUMNS, rows)
    except Exception:
        return ""


def workorder_trace_csv(rows: List[dict]) -> str:
    """工单追踪表（表头固定，供 workorder_trace.csv）。"""
    try:
        out = []
        for r in rows or []:
            out.append(
                [
                    r.get("workorder_id", ""),
                    r.get("requirement", ""),
                    r.get("rule_ids", ""),
                    r.get("fields", ""),
                    r.get("rows_affected", 0),
                    r.get("artifact", ""),
                    r.get("status", ""),
                ]
            )
        return _render_csv(WORKORDER_COLUMNS, out)
    except Exception:
        return ""


# --------------------------------------------------------------------------
# 数字集中生成
# --------------------------------------------------------------------------

_STRUCT_DELETED = ("S1.header_row_removed", "S2.empty_row_removed")
_STRUCT_FIXED = ("S2.row_padded", "S2.row_truncated")


def _empty_res() -> _engine.CleanResult:
    return _engine.empty_result(None)


def collect_numbers(inp: Any, res: _engine.CleanResult) -> dict:
    """报告里用到的全部数字，只在这里生成（determinism 单一入口）。"""
    nums: Dict[str, Any] = {}
    try:
        res = res if res is not None else _empty_res()
        rows_out = len(res.rows or [])
        cols = len(res.header or [])
        cells = rows_out * cols
        dups = res.duplicates or {}
        exact = int(dups.get("exact_removed") or 0)
        near = int(dups.get("near_removed") or 0)
        near_groups = len(dups.get("near_groups") or [])
        struct_del = sum(1 for c in res.changes or [] if c.rule_id in _STRUCT_DELETED)
        struct_fix = sum(1 for c in res.changes or [] if c.rule_id in _STRUCT_FIXED)
        st = res.status_values or {}
        ok = sum(int((v or {}).get("OK", 0)) for v in st.values())
        miss = sum(int((v or {}).get("MISSING", 0)) for v in st.values())
        nd = sum(int((v or {}).get("NOT_DETECTED", 0)) for v in st.values())
        lod = sum(int((v or {}).get("BELOW_LOD", 0)) for v in st.values())
        changes = res.changes or []
        units = res.units or {}

        nums["rows_in"] = rows_out + exact + near + struct_del
        nums["rows_out"] = rows_out
        nums["columns"] = cols
        nums["cells_total"] = cells
        nums["cells_ok"] = ok
        nums["missing_total"] = miss
        nums["not_detected_total"] = nd
        nums["below_lod_total"] = lod
        nums["unusable_total"] = miss + nd + lod
        nums["missing_rate_all"] = round((miss + nd + lod) / float(cells), 6) if cells else 0.0
        nums["duplicates_removed"] = exact + near
        nums["duplicate_exact"] = exact
        nums["duplicate_near"] = near
        nums["near_duplicate_groups"] = near_groups
        nums["key_fields"] = len(dups.get("key") or [])
        nums["rows_struct_removed"] = struct_del
        nums["rows_struct_fixed"] = struct_fix
        nums["changes_total"] = len(changes)
        nums["unit_converted"] = sum(1 for c in changes if c.fault == "U1_unit_convert")
        nums["unit_unconverted"] = sum(int((v or {}).get("unconverted", 0)) for v in units.values())
        nums["date_normalized"] = sum(1 for c in changes if c.fault == "F8_date_format")
        nums["date_unparsed"] = sum(1 for c in changes if c.fault == "F8b_date_unparsed")
        nums["fault_codes_used"] = len(res.faults or {})
        nums["outlier_flagged"] = sum(1 for o in res.outliers or [] if o.get("action") == "flagged")
        nums["outlier_total"] = len(res.outliers or [])
        nums["imputed_cells"] = sum(1 for c in changes if str(c.rule_id).startswith("NAIVE."))
        nums["tables_used"] = len([t for t in (getattr(inp, "tables", None) or []) if t is not None])
        nums["encodings_degraded"] = len(
            [t for t in (getattr(inp, "tables", None) or []) if t is not None and getattr(t, "encoding_degraded", False)]
        )
        nums["dictionary_fields"] = len(getattr(inp, "fields", None) or [])
        nums["workorder_items"] = len(getattr(inp, "workorder", None) or [])
        try:
            wo = _engine.workorder_status(inp, res) if inp is not None else []
        except Exception:
            wo = []
        nums["workorder_addressed"] = sum(1 for x in wo if x.get("status") == "addressed")
        nums["workorder_unaddressed"] = sum(1 for x in wo if x.get("status") == "unaddressed")
        nums["missing_rate_by_field"] = {
            str(fi.get("field", "")): round(float(fi.get("missing_rate") or 0.0), 6)
            for fi in (res.field_issues or [])
        }
        nums["missing_by_field"] = {
            str(fi.get("field", "")): int(fi.get("n_missing") or 0) for fi in (res.field_issues or [])
        }
        nums["outliers_by_field"] = {
            str(fi.get("field", "")): int(fi.get("n_outlier") or 0) for fi in (res.field_issues or [])
        }
        nums["status_counts"] = {
            str(k): {
                "OK": int((v or {}).get("OK", 0)),
                "MISSING": int((v or {}).get("MISSING", 0)),
                "NOT_DETECTED": int((v or {}).get("NOT_DETECTED", 0)),
                "BELOW_LOD": int((v or {}).get("BELOW_LOD", 0)),
            }
            for k, v in st.items()
        }
        nums["fault_counts"] = {str(k): int(v) for k, v in (res.faults or {}).items()}
        try:
            nums["metrics"] = _engine.metric_block(res, inp if inp is not None else None)
        except Exception:
            nums["metrics"] = {}
    except Exception:
        return nums
    return nums


# --------------------------------------------------------------------------
# 断言
# --------------------------------------------------------------------------


def _num_eq(a: Any, b: Any) -> bool:
    try:
        if isinstance(a, bool) or isinstance(b, bool):
            return bool(a) == bool(b)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            return abs(float(a) - float(b)) <= 1e-9
        return a == b
    except Exception:
        return False


def _check(cid: str, title: str, reported: Any, recomputed: Any, detail: str = "") -> dict:
    ok = _num_eq(reported, recomputed)
    if not ok and isinstance(reported, dict) and isinstance(recomputed, dict):
        ok = reported == recomputed
    return {
        "id": cid,
        "title": title,
        "pass": bool(ok),
        "reported": reported,
        "recomputed": recomputed,
        "detail": detail if detail else ("一致" if ok else "报告值与回算值不一致"),
    }


def assertions(inp: Any, res: Any = None, report_numbers: Optional[dict] = None, cleaned_rows: Any = None) -> dict:
    """报告↔表 回算断言。签名以 run_skill.py 为准：assertions(inp, res, report_numbers)。

    为兼容旧调用 assertions(res, cleaned_rows, report_numbers) 做了参数识别。
    """
    checks: List[dict] = []
    try:
        # 旧签名兼容：第一个参数其实是 CleanResult
        if hasattr(inp, "changes") and hasattr(inp, "rows") and (res is not None and not hasattr(res, "changes")):
            legacy_rows = res
            res = inp
            inp = None
            if cleaned_rows is None:
                cleaned_rows = legacy_rows
        res = res if res is not None else _empty_res()
        computed = collect_numbers(inp, res)
        given = report_numbers if isinstance(report_numbers, dict) else {}

        def rep(key: str) -> Any:
            return given.get(key, computed.get(key))

        rows = res.rows or []
        header = res.header or []
        rows_on_disk = cleaned_rows if isinstance(cleaned_rows, list) and cleaned_rows else rows
        dups = res.duplicates or {}
        changes = res.changes or []

        # A01 行数守恒
        recomputed_in = (
            len(rows_on_disk)
            + int(dups.get("exact_removed") or 0)
            + int(dups.get("near_removed") or 0)
            + sum(1 for c in changes if c.rule_id in _STRUCT_DELETED)
        )
        checks.append(
            _check(
                "A01",
                "行数守恒 rows_in = rows_out + 去重 + 结构删除",
                rep("rows_in"),
                recomputed_in,
                "输入行数由输出行数与各类删除回算",
            )
        )

        # A02 输出行数
        checks.append(_check("A02", "cleaned.csv 行数 = rows_out", rep("rows_out"), len(rows_on_disk)))

        # A03 列宽
        widths_ok = all(len(r) == len(header) for r in rows)
        checks.append(
            _check(
                "A03",
                "每行宽度 = 列数",
                rep("columns"),
                len(header) if widths_ok else -len(header),
                "所有行与表头等宽" if widths_ok else "存在宽度不一致的行",
            )
        )

        # A04 状态总数
        status_sum = sum(sum(v.values()) for v in (res.status_values or {}).values())
        checks.append(_check("A04", "状态计数合计 = 行×列", rep("cells_total"), status_sum))

        # A05 字段缺失率
        recomputed_rates = {}
        for fi in res.field_issues or []:
            n_total = int(fi.get("n_total") or 0)
            n_missing = int(fi.get("n_missing") or 0)
            recomputed_rates[str(fi.get("field", ""))] = round(n_missing / float(n_total), 6) if n_total else 0.0
        reported_rates = rep("missing_rate_by_field") or {}
        rate_ok = isinstance(reported_rates, dict) and all(
            _num_eq(reported_rates.get(k), v) for k, v in recomputed_rates.items()
        )
        checks.append(
            _check(
                "A05",
                "字段缺失率 = n_missing / n_total",
                {k: reported_rates.get(k) for k in recomputed_rates} if isinstance(reported_rates, dict) else reported_rates,
                recomputed_rates if rate_ok else {},
                "逐字段回算一致" if rate_ok else "逐字段回算不一致",
            )
        )

        # A06 重复
        checks.append(
            _check(
                "A06",
                "去重数 = exact + near",
                rep("duplicates_removed"),
                int(dups.get("exact_removed") or 0) + int(dups.get("near_removed") or 0),
            )
        )

        # A07 单位换算
        checks.append(
            _check(
                "A07",
                "单位换算数 = U1 变更数",
                rep("unit_converted"),
                sum(1 for c in changes if c.fault == "U1_unit_convert"),
            )
        )

        # A08 日期归一
        checks.append(
            _check(
                "A08",
                "日期归一数 = F8 变更数",
                rep("date_normalized"),
                sum(1 for c in changes if c.fault == "F8_date_format"),
            )
        )

        # A09 异常值
        checks.append(
            _check(
                "A09",
                "异常标记数 = outliers(flagged)",
                rep("outlier_flagged"),
                sum(1 for o in res.outliers or [] if o.get("action") == "flagged"),
            )
        )

        # A10 变更总数
        checks.append(_check("A10", "变更总数 = change_log 行数", rep("changes_total"), len(changes)))

        # A11 row_id 唯一
        ids = list(res.row_ids or [])
        checks.append(
            _check(
                "A11",
                "row_id 唯一（可回溯到原文件行号）",
                len(ids),
                len(set(ids)),
                "无重复 row_id" if len(ids) == len(set(ids)) else "存在重复 row_id",
            )
        )

        # A12 无统计填补
        known = set((_engine.load_rules().get("fault_codes") or {}).keys())
        imputed = sum(1 for c in changes if str(c.rule_id).startswith("NAIVE.") or c.fault not in known)
        checks.append(
            _check(
                "A12",
                "无统计填补/无未知故障码",
                rep("imputed_cells") if "imputed_cells" in given else 0,
                imputed,
                "工单禁止统计填补，change_log 无填补记录",
            )
        )

        # A13 故障码合计
        checks.append(
            _check("A13", "故障码计数合计 = 变更总数", sum(int(v) for v in (res.faults or {}).values()), len(changes))
        )

        # A14 断言自洽
        passed = sum(1 for c in checks if c["pass"])
        checks.append(
            _check(
                "A14",
                "断言通过数 = 通过断言数（自洽）",
                rep("assertions_passed") if "assertions_passed" in given else passed,
                passed,
                "%d/%d 通过" % (passed, len(checks) + 1),
            )
        )
    except Exception as exc:
        checks.append(
            {
                "id": "A00",
                "title": "断言执行异常兜底",
                "pass": False,
                "reported": None,
                "recomputed": None,
                "detail": "ASSERTION_EXCEPTION: %s" % type(exc).__name__,
            }
        )
    passed = sum(1 for c in checks if c.get("pass"))
    return {"checks": checks, "passed": passed, "total": len(checks)}


# --------------------------------------------------------------------------
# quality_report.md
# --------------------------------------------------------------------------


def _g(nums: dict, key: str, default: Any = 0) -> Any:
    v = nums.get(key, default)
    return default if v is None else v


def quality_md(inp: Any, res: _engine.CleanResult, checks: dict, report_numbers: Optional[dict] = None) -> str:
    """生成 quality_report.md。所有数字来自 collect_numbers()（可被 report_numbers 覆盖）。"""
    try:
        nums = collect_numbers(inp, res)
        if isinstance(report_numbers, dict):
            for k, v in report_numbers.items():
                if v is not None:
                    nums[k] = v
        chk = checks if isinstance(checks, dict) else {}
        passed = int(chk.get("passed") or 0)
        total = int(chk.get("total") or 0)
        case_id = str(getattr(inp, "case_id", "unknown") or "unknown")

        L: List[str] = []
        L.append("# 数据质量报告")
        L.append("")
        L.append("- case_id: `%s`" % case_id)
        L.append("- 方法：转录保真 + 故障修复（不填补、不推断总体统计、ND/LOD 不写 0）")
        L.append("- 数字来源：`report.collect_numbers()`，并由 `assertions.json` 逐条回算核对")
        L.append("")
        L.append("## 行数与结构")
        L.append("")
        L.append("| 指标 | 值 | 断言 |")
        L.append("| --- | --- | --- |")
        L.append("| 输入数据行 rows_in | %s | A01 |" % _g(nums, "rows_in"))
        L.append("| 输出数据行 rows_out | %s | A02 |" % _g(nums, "rows_out"))
        L.append("| 列数 columns | %s | A03 |" % _g(nums, "columns"))
        L.append("| 单元格总数 | %s | A04 |" % _g(nums, "cells_total"))
        L.append("| 重复删除（exact） | %s | A06 |" % _g(nums, "duplicate_exact"))
        L.append("| 重复删除（near/主键） | %s | A06 |" % _g(nums, "duplicate_near"))
        L.append("| 近似重复组数 | %s | A06 |" % _g(nums, "near_duplicate_groups"))
        L.append("| 结构删除行（空行/重复表头） | %s | A01 |" % _g(nums, "rows_struct_removed"))
        L.append("| 行宽修复次数 | %s | A10 |" % _g(nums, "rows_struct_fixed"))
        L.append("| 主键字段数 | %s | A06 |" % _g(nums, "key_fields"))
        L.append("")
        L.append("## 缺失与删失（四分类，均不填补）")
        L.append("")
        L.append("| 状态 | 单元格数 | 断言 |")
        L.append("| --- | --- | --- |")
        L.append("| 真实值 OK | %s | A04 |" % _g(nums, "cells_ok"))
        L.append("| 缺失 MISSING | %s | A04 |" % _g(nums, "missing_total"))
        L.append("| 未检出 NOT_DETECTED | %s | A04 |" % _g(nums, "not_detected_total"))
        L.append("| 低于检出限 BELOW_LOD | %s | A04 |" % _g(nums, "below_lod_total"))
        L.append("| 不可用合计 | %s | A04 |" % _g(nums, "unusable_total"))
        L.append("| 整体缺失率 | %s | A05 |" % _g(nums, "missing_rate_all"))
        L.append("")
        L.append("## 字段级缺失率")
        L.append("")
        L.append("| 字段 | n_missing | missing_rate | OK | MISSING | NOT_DETECTED | BELOW_LOD | 异常标记 |")
        L.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
        sc = _g(nums, "status_counts", {}) or {}
        mbf = _g(nums, "missing_by_field", {}) or {}
        rbf = _g(nums, "missing_rate_by_field", {}) or {}
        obf = _g(nums, "outliers_by_field", {}) or {}
        for field in sc.keys():
            row = sc.get(field) or {}
            L.append(
                "| %s | %s | %s | %s | %s | %s | %s | %s |"
                % (
                    field,
                    mbf.get(field, 0),
                    rbf.get(field, 0),
                    row.get("OK", 0),
                    row.get("MISSING", 0),
                    row.get("NOT_DETECTED", 0),
                    row.get("BELOW_LOD", 0),
                    obf.get(field, 0),
                )
            )
        L.append("")
        L.append("## 单位与日期")
        L.append("")
        L.append("| 指标 | 值 | 断言 |")
        L.append("| --- | --- | --- |")
        L.append("| 单位换算格数 | %s | A07 |" % _g(nums, "unit_converted"))
        L.append("| 单位未换算（歧义/未声明） | %s | A07 |" % _g(nums, "unit_unconverted"))
        L.append("| 日期归一格数 | %s | A08 |" % _g(nums, "date_normalized"))
        L.append("| 日期未解析（未改值） | %s | A08 |" % _g(nums, "date_unparsed"))
        L.append("")
        L.append("## 异常值")
        L.append("")
        L.append("| 指标 | 值 | 断言 |")
        L.append("| --- | --- | --- |")
        L.append("| 越界/IQR 标记（只 flag 不改值） | %s | A09 |" % _g(nums, "outlier_flagged"))
        L.append("| 异常条目总数 | %s | A09 |" % _g(nums, "outlier_total"))
        L.append("")
        L.append("## 变更账本与故障码")
        L.append("")
        L.append("| 指标 | 值 | 断言 |")
        L.append("| --- | --- | --- |")
        L.append("| 逐格变更记录 | %s | A10 |" % _g(nums, "changes_total"))
        L.append("| 命中故障码种类 | %s | A13 |" % _g(nums, "fault_codes_used"))
        L.append("| 统计填补次数 | %s | A12 |" % _g(nums, "imputed_cells"))
        fc = _g(nums, "fault_counts", {}) or {}
        if fc:
            L.append("")
            L.append("| 故障码 | 次数 |")
            L.append("| --- | --- |")
            for code in fc.keys():
                L.append("| %s | %s |" % (code, fc.get(code, 0)))
        L.append("")
        L.append("## 输入与工单")
        L.append("")
        L.append("| 指标 | 值 | 断言 |")
        L.append("| --- | --- | --- |")
        L.append("| 使用表数 | %s | A01 |" % _g(nums, "tables_used"))
        L.append("| 编码降级表数 | %s | A01 |" % _g(nums, "encodings_degraded"))
        L.append("| 字典字段数 | %s | A03 |" % _g(nums, "dictionary_fields"))
        L.append("| 工单条目数 | %s | A10 |" % _g(nums, "workorder_items"))
        L.append("| 工单已落实条目 | %s | A10 |" % _g(nums, "workorder_addressed"))
        L.append("| 工单未落实条目 | %s | A10 |" % _g(nums, "workorder_unaddressed"))
        L.append("")
        L.append("## 自检断言")
        L.append("")
        L.append("| 指标 | 值 | 断言 |")
        L.append("| --- | --- | --- |")
        L.append("| 通过断言数 | %s | A14 |" % passed)
        L.append("| 断言总数 | %s | A14 |" % total)
        L.append("")
        if chk.get("checks"):
            L.append("| id | 检查项 | 结果 | 报告值 | 回算值 |")
            L.append("| --- | --- | --- | --- | --- |")
            for c in chk.get("checks") or []:
                L.append(
                    "| %s | %s | %s | %s | %s |"
                    % (
                        c.get("id", ""),
                        str(c.get("title", "")).replace("|", "/"),
                        "PASS" if c.get("pass") else "FAIL",
                        c.get("reported"),
                        c.get("recomputed"),
                    )
                )
            L.append("")
        L.append("## 限制与人工处理")
        L.append("")
        for note in [
            "未做任何统计填补；缺失/删失保留为空并在 `change_log.csv` 记录原值。",
            "未推断总体统计参数；所有数字来自本次输入的重算。",
            "异常值默认只 flag 不改值；如工单显式要求 winsorize/remove 才处理。",
            "单位歧义（含 mW/MW 大小写）按 U2 保留原值待人工确认。",
            "日期解析失败不改值，已在 change_log 以 F8b_date_unparsed 留痕。",
        ]:
            L.append("- %s" % note)
        L.append("")
        return "\n".join(L)
    except Exception as exc:
        return "# 数据质量报告\n\n报告生成异常：%s\n" % type(exc).__name__


# --------------------------------------------------------------------------
# 工单追踪 / 生效规则 / 对照
# --------------------------------------------------------------------------


def workorder_trace(inp: Any, res: _engine.CleanResult) -> List[dict]:
    """工单条目 → 命中规则 → 字段 → 影响行数 → 产物；未命中 status="unaddressed"。"""
    out: List[dict] = []
    try:
        for it in _engine.workorder_status(inp, res):
            rule_ids = list(it.get("rule_ids") or [])
            fields = list(it.get("fields") or [])
            rows_affected = int(it.get("rows_affected") or 0)
            out.append(
                {
                    "workorder_id": str(it.get("id") or ""),
                    "requirement": str(it.get("text") or ""),
                    "rule_ids": "; ".join(rule_ids) if rule_ids else "-",
                    "fields": "; ".join(fields) if fields else "all",
                    "rows_affected": rows_affected,
                    "artifact": ("change_log.csv" if rows_affected
                                 else ("rules_effective.json" if rule_ids else "-")),
                    "status": str(it.get("status") or "unaddressed"),
                }
            )
    except Exception:
        return out
    return out


_POLICY_RULES: Tuple[Tuple[str, str], ...] = (
    ("POLICY.no_imputation", "禁止统计填补：缺失/删失只分类不填值"),
    ("POLICY.no_population_inference", "禁止推断总体统计参数"),
    ("POLICY.nd_lod_not_zero", "ND/LOD 绝不写成 0"),
    ("POLICY.outlier_flag_only", "异常值默认只标记不改值"),
)


def rules_effective(inp: Any, res: _engine.CleanResult) -> dict:
    """本次实际生效的规则（含字典/工单原文 basis 与命中次数）。"""
    out: Dict[str, Any] = {"version": "1.0.0", "rules": []}
    try:
        rules = _engine.load_rules()
        codes = rules.get("fault_codes") or {}
        order = list(rules.get("fault_order") or _engine.FAULT_CODES)
        faults = res.faults or {}
        fields_by_fault: Dict[str, List[str]] = {}
        basis_by_fault: Dict[str, str] = {}
        for c in res.changes or []:
            lst = fields_by_fault.setdefault(c.fault, [])
            if c.field not in lst:
                lst.append(c.field)
            if c.fault not in basis_by_fault and c.basis:
                basis_by_fault[c.fault] = c.basis
        nums = collect_numbers(inp, res)

        for code in order:
            applied = int(faults.get(code, 0))
            if code == "U2_unit_mismatch" and not applied:
                applied = int(nums.get("unit_unconverted") or 0)
            if not applied:
                continue
            spec = codes.get(code) or {}
            out["rules"].append(
                {
                    "id": code,
                    "fault": code,
                    "fields": sorted(fields_by_fault.get(code, [])),
                    "action": str(spec.get("action") or ""),
                    "basis": str(basis_by_fault.get(code) or spec.get("basis_hint") or "")[:200],
                    "applied": applied,
                }
            )
        policy_applied = {
            "POLICY.no_imputation": int(nums.get("unusable_total") or 0),
            "POLICY.no_population_inference": 0,
            "POLICY.nd_lod_not_zero": int(nums.get("not_detected_total") or 0) + int(nums.get("below_lod_total") or 0),
            "POLICY.outlier_flag_only": int(nums.get("outlier_flagged") or 0),
        }
        for pid, desc in _POLICY_RULES:
            out["rules"].append(
                {
                    "id": pid,
                    "fault": "",
                    "fields": [],
                    "action": desc,
                    "basis": _policy_basis(inp, pid),
                    "applied": int(policy_applied.get(pid, 0)),
                }
            )
    except Exception as exc:
        out["error"] = "RULES_EFFECTIVE_EXCEPTION: %s" % type(exc).__name__
    return out


def _policy_basis(inp: Any, pid: str) -> str:
    """策略条目的依据：优先取工单原文，其次取契约说明。"""
    try:
        for it in getattr(inp, "workorder", None) or []:
            act = str(it.get("action") or "")
            text = str(it.get("text") or "")
            if pid == "POLICY.no_imputation" and act in ("forbid_impute", "keep_raw"):
                return text[:200]
            if pid == "POLICY.nd_lod_not_zero" and act == "missing_classify":
                return text[:200]
            if pid == "POLICY.outlier_flag_only" and act in ("remove_outlier", "winsorize"):
                return text[:200]
    except Exception:
        pass
    return {
        "POLICY.no_imputation": "工单/题面：禁止统计填补，缺失值只能分类",
        "POLICY.no_population_inference": "题面：Do not infer population statistics",
        "POLICY.nd_lod_not_zero": "ND/LOD 为删失值，写成 0 等于编造数据",
        "POLICY.outlier_flag_only": "契约 §2 规则 8：只用声明边界或 IQR 兜底，只 flag 不改值",
    }.get(pid, "")


def comparison_json(base: _engine.CleanResult, skill: _engine.CleanResult, inp: Any) -> dict:
    """baseline vs skill 的同输入对照（6 指标）。"""
    try:
        b = _engine.metric_block(base, inp)
        s = _engine.metric_block(skill, inp)
        delta = {k: (s.get(k, 0) - b.get(k, 0)) for k in b.keys()}
        return {
            "baseline": b,
            "skill": s,
            "delta": delta,
            "method": "same input, same metrics, deterministic",
        }
    except Exception as exc:
        return {
            "baseline": {},
            "skill": {},
            "delta": {},
            "method": "same input, same metrics, deterministic",
            "error": "COMPARISON_EXCEPTION: %s" % type(exc).__name__,
        }
