"""cleaning/multitable.py --- 多表能力：主表之外的表各自清洗，能按主键对齐的左连接进主表。

契约见 references/INTERFACE.md（§2 的增量能力，engine.clean 现有行为一字不改）。
唯一入口：

    extend(inp, res, out_dir, report_numbers) -> dict
    {"tables": [...], "artifacts": {name: path}, "join_report": {...}, "notes": [...]}

设计要点
--------
* **主表** = ``inp.tables`` 里表头与 ``res.header`` 相同（lower 比较，与
  ``engine._select_tables`` 的合并判据一致）且已被 ``engine.clean`` 合并的那些（可能多张）；
  其余表 = 待处理表。
* 每张待处理表：浅拷贝 Inputs（``dataclasses.replace``，失败退 ``copy.copy``）把
  ``.tables`` 换成 ``[t]`` → ``engine.clean`` → 落盘 ``cleaned_<stem>.csv``。
* **主键对齐**：主键名依次取 ``res.duplicates["key"]`` → ``inp.fields`` 里 ``is_key=True``
  → ``res.row_ids`` 兜底推断；规范化复用 ``engine._normalize_key``（拿不到就
  strip+lower+折叠空格），比较键再 lower。左连接**绝不增行**，未匹配留空串，
  列名与主表冲突时加 ``<stem>__`` 前缀；合并后覆盖 ``cleaned.csv`` 并就地把新表头/行
  写回 ``res.header`` / ``res.rows``。
* 无法对齐的表只做独立清洗 + 落盘，``join_report.status = "no_key"``。
* 保护：待处理表 > 4 张只处理前 4 张；单表 > 20 万行跳过；两者都写 notes。
* 纯标准库、确定性（文件名/列序/报告键序全部固定，排序只用 sorted，不迭代 set）、
  **绝不抛异常**（内部 try/except，失败写 notes 并返回已产出部分）。
"""

from __future__ import annotations

import copy
import csv
import dataclasses
import io as _sio
import json
import re
import types
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import engine as _engine
from . import io as _io

try:  # CSV 渲染复用 report，与主表 cleaned.csv 同一方言（UTF-8 无 BOM、\n 换行）
    from . import report as _report
except Exception:  # pragma: no cover - report 缺失时退内置写法
    _report = None  # type: ignore[assignment]

__all__ = ["extend"]

MAX_TABLES = 4            # 待处理表上限（超出只处理前 N 张）
MAX_ROWS = 200000         # 单表行数上限（超出跳过）
_NOTE_CAP = 64            # notes 上界（确定性，避免病态输入把 notes 撑爆）
_STEM_RE = re.compile(r"[^A-Za-z0-9_]+")
_SQUASH_RE = re.compile(r"[\s_\-]+")


# --------------------------------------------------------------------------
# 小工具（全部不抛异常）
# --------------------------------------------------------------------------


def _note(notes: List[str], text: str) -> None:
    """notes 有界写入。"""
    try:
        if len(notes) < _NOTE_CAP:
            notes.append(str(text)[:300])
    except Exception:
        return


def _clean_cell(value: Any) -> str:
    """表头单元格清洗（复用 io.clean_header_cell，缺失时退 strip）。"""
    try:
        if _io is not None and hasattr(_io, "clean_header_cell"):
            return str(_io.clean_header_cell(value))
    except Exception:
        pass
    try:
        return str(value).strip()
    except Exception:
        return ""


def _squash(text: str) -> str:
    """比较用的紧致形式：去空白/下划线/连字符并 lower。"""
    try:
        return _SQUASH_RE.sub("", str(text)).lower()
    except Exception:
        return ""


def _sig(header: Sequence[Any]) -> Tuple[str, ...]:
    """表头签名（与 engine._select_tables 一致：只 lower，不 strip）。"""
    try:
        return tuple(str(h).lower() for h in (header or []))
    except Exception:
        return ()


def _find_col(header: Sequence[Any], name: str) -> Optional[int]:
    """按列名找列号：先精确（清洗后 lower），再忽略空白/下划线/连字符。"""
    try:
        target = _clean_cell(name)
        if not target:
            return None
        pool = [(_i, _clean_cell(h)) for _i, h in enumerate(header or [])]
        low = target.lower()
        for i, h in pool:
            if h.lower() == low:
                return i
        sq = _squash(target)
        for i, h in pool:
            if _squash(h) == sq:
                return i
    except Exception:
        return None
    return None


def _norm_value(value: Any) -> str:
    """主键规范化（复用 engine 的 key 规范化逻辑），比较键再 lower。"""
    text = ""
    try:
        fn = getattr(_engine, "_normalize_key", None)
        if callable(fn):
            text = str(fn(str(value)))
        else:
            text = str(value)
    except Exception:
        try:
            text = str(value)
        except Exception:
            text = ""
    try:
        text = _io.fullwidth_to_halfwidth(_io.strip_invisible(text))
        text = _io.normalize_spaces(text).strip()
        text = re.sub(r"\s+", " ", text)
    except Exception:
        text = text.strip()
    return text.lower()


def _stem_of(file_name: str) -> str:
    """文件名去扩展名，只保留 [A-Za-z0-9_]（其余字符折叠成下划线）。"""
    try:
        stem = Path(str(file_name)).stem
        clean = _STEM_RE.sub("_", stem).strip("_")
        return clean or "table"
    except Exception:
        return "table"


def _unique_stem(used: Any, base: str) -> str:
    """同名 stem 加序号（_2/_3…），保证文件名确定且不撞。"""
    name = base
    idx = 2
    while name in used:
        name = "%s_%d" % (base, idx)
        idx += 1
    used.add(name)
    return name


def _atomic_write(path: Path, text: str) -> bool:
    """原子写文本（UTF-8 无 BOM、换行 \n）；失败清理临时文件并返回 False。"""
    target = Path(path)
    tmp = target.with_name(target.name + ".tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        tmp.replace(target)
        return True
    except Exception:
        try:
            tmp.unlink()
        except Exception:
            pass
        return False


def _csv_text(header: Sequence[Any], rows: Sequence[Sequence[Any]]) -> str:
    """表头 + 行 → CSV 文本（复用 report.cleaned_csv 的渲染，缺 report 时内置）。"""
    try:
        if _report is not None and hasattr(_report, "cleaned_csv"):
            shim = _engine.CleanResult(
                header=[str(h) for h in (header or [])],
                rows=[list(r) for r in (rows or [])],
                row_ids=[],
                changes=[],
                field_issues=[],
                duplicates={},
                outliers=[],
                units={},
                faults={},
                status_values={},
                notes=[],
            )
            return _report.cleaned_csv(shim)
    except Exception:
        pass
    try:
        buf = _sio.StringIO(newline="")
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow([str(h) for h in (header or [])])
        for row in rows or []:
            writer.writerow(["" if v is None else str(v) for v in row])
        return buf.getvalue()
    except Exception:
        return ""


def _json_text(obj: Any) -> str:
    try:
        return json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    except Exception:
        return "{}\n"


# --------------------------------------------------------------------------
# 主键推断
# --------------------------------------------------------------------------


def _keys_from_row_ids(res: Any) -> List[str]:
    """从 ``row_ids``（形如 ``L12|S-07`` / ``stem:L12|S-07``）反推主键列名。"""
    try:
        rows = list(getattr(res, "rows", None) or [])
        ids = list(getattr(res, "row_ids", None) or [])
        header = list(getattr(res, "header", None) or [])
        if not rows or not ids or not header:
            return []
        suffix = ""
        for rid in ids:
            text = str(rid)
            if "|" in text:
                suffix = text.split("|", 1)[1]
                break
        if not suffix:
            return []
        for idx, cell in enumerate(rows[0]):
            if str(cell) == suffix and idx < len(header):
                return [str(header[idx])]
    except Exception:
        return []
    return []


def _key_names(res: Any, inp: Any) -> List[str]:
    """主表主键字段名（有序去重）：duplicates.key → fields[is_key] → row_ids 兜底。"""
    out: List[str] = []
    seen: List[str] = []
    header = list(getattr(res, "header", None) or [])
    if not header:
        return out
    cands: List[str] = []
    try:
        dups = getattr(res, "duplicates", None) or {}
        for name in list(dups.get("key") or []):
            cands.append(str(name))
    except Exception:
        pass
    try:
        for spec in getattr(inp, "fields", None) or []:
            if spec is None or not bool(getattr(spec, "is_key", False)):
                continue
            name = str(getattr(spec, "name", "") or "")
            if name:
                cands.append(name)
    except Exception:
        pass
    if not cands:
        cands.extend(_keys_from_row_ids(res))
    for cand in cands:
        idx = _find_col(header, cand)
        if idx is None:
            continue
        name = str(header[idx])
        if name in seen:
            continue
        seen.append(name)
        out.append(name)
    return out


# --------------------------------------------------------------------------
# 子表清洗
# --------------------------------------------------------------------------


def _sub_inputs(inp: Any, table: Any) -> Optional[Any]:
    """浅拷贝 Inputs，只把 .tables 换成 [table]（字段/QC/工单共用）。"""
    try:
        return dataclasses.replace(inp, tables=[table])
    except Exception:
        pass
    try:
        clone = copy.copy(inp)
        clone.tables = [table]
        return clone
    except Exception:
        pass
    try:  # 最后一层：手搭最小命名空间（绝不回落到"整包表"去洗）
        ns = types.SimpleNamespace()
        for attr in (
            "root", "case", "case_id", "task_md", "fields", "qc", "workorder",
            "dictionary_path", "qc_paths", "workorder_path", "warnings",
        ):
            try:
                setattr(ns, attr, getattr(inp, attr))
            except Exception:
                continue
        ns.tables = [table]
        if not hasattr(ns, "warnings"):
            ns.warnings = []
        return ns
    except Exception:
        return None


# --------------------------------------------------------------------------
# 左连接
# --------------------------------------------------------------------------


def _added_columns(
    head: Sequence[Any], sub_header: Sequence[Any], exclude: Any, stem: str
) -> Tuple[List[int], List[str]]:
    """子表非主键列 → (列号, 列名)；与主表重名时加 ``<stem>__`` 前缀。"""
    cols: List[int] = []
    names: List[str] = []
    used = []
    try:
        used = [str(h).lower() for h in (head or [])]
    except Exception:
        used = []
    prefix = "%s__" % stem
    try:
        for idx, raw in enumerate(sub_header or []):
            if idx in exclude:
                continue
            base = str(raw)
            name = base if base.lower() not in used else prefix + base
            seq = 2
            while name.lower() in used:
                name = "%s%s_%d" % (prefix, base, seq)
                seq += 1
            used.append(name.lower())
            cols.append(idx)
            names.append(name)
    except Exception:
        return cols, names
    return cols, names


def _try_join(
    head: List[str],
    rows: List[List[str]],
    sub_res: Any,
    table: Any,
    stem: str,
    key_names: Sequence[str],
) -> Tuple[dict, Optional[List[str]], Optional[List[List[str]]]]:
    """尝试一次左连接。返回 (join 条目, 新表头或 None, 新行或 None)。"""
    file_name = str(getattr(table, "name", "") or "")
    entry: Dict[str, Any] = {
        "secondary": file_name,
        "key": "",
        "matched": 0,
        "unmatched_right": 0,
        "rows_left": len(rows),
        "added_columns": [],
        "status": "no_key",
    }
    try:
        sub_header = list(getattr(sub_res, "header", None) or [])
        sub_rows = list(getattr(sub_res, "rows", None) or [])
        if not key_names or not sub_header or not sub_rows:
            return entry, None, None
        for kname in key_names:
            mi = _find_col(head, kname)
            si = _find_col(sub_header, kname)
            if mi is None or si is None:
                continue
            exclude = set()
            for other in key_names:
                j = _find_col(sub_header, other)
                if j is not None:
                    exclude.add(j)
            exclude.add(si)
            cols, names = _added_columns(head, sub_header, exclude, stem)
            entry["key"] = str(head[mi])
            if not cols:
                entry["status"] = "no_new_columns"
                return entry, None, None
            # 右表主键索引：同键取首行（顺序确定）
            index: Dict[str, List[str]] = {}
            dup_keys = 0
            right_keys: List[str] = []
            for row in sub_rows:
                key = _norm_value(row[si] if si < len(row) else "")
                right_keys.append(key)
                if not key:
                    continue
                if key in index:
                    dup_keys += 1
                    continue
                index[key] = list(row)
            new_rows: List[List[str]] = []
            left_keys: List[str] = []
            matched = 0
            for row in rows:
                base = list(row)
                if len(base) < len(head):
                    base += [""] * (len(head) - len(base))
                key = _norm_value(base[mi] if mi < len(base) else "")
                left_keys.append(key)
                hit = index.get(key) if key else None
                if hit is not None:
                    matched += 1
                for j in cols:
                    base.append(str(hit[j]) if (hit is not None and j < len(hit)) else "")
                new_rows.append(base)
            left_set = [k for k in left_keys if k]
            unmatched_right = 0
            for key in right_keys:
                if not key or key not in left_set:
                    unmatched_right += 1
            entry.update(
                {
                    "matched": matched,
                    "unmatched_right": unmatched_right,
                    "rows_left": len(rows),
                    "added_columns": list(names),
                    "status": "joined",
                    "right_rows": len(sub_rows),
                    "unmatched_left": len(rows) - matched,
                    "duplicate_keys": dup_keys,
                }
            )
            return entry, list(head) + list(names), new_rows
    except Exception as exc:
        entry["status"] = "join_exception"
        entry["error"] = type(exc).__name__
        return entry, None, None
    return entry, None, None


def _register_columns(res: Any, old_cols: int, header: Sequence[Any], rows: Sequence[Sequence[Any]]) -> None:
    """把左连接新增列登记进 status_values / field_issues。

    否则 ``report.assertions`` 的 A04（状态计数合计 = 行×列）会拿旧列数回算而对不上：
    新列同样有缺失（未匹配留空串），必须在报告结构里露出来。
    """
    try:
        ncol = len(header)
        if ncol <= old_cols:
            return
        n_rows = len(rows)
        st = getattr(res, "status_values", None)
        if not isinstance(st, dict):
            st = {}
            res.status_values = st
        issues = getattr(res, "field_issues", None)
        if not isinstance(issues, list):
            issues = []
            res.field_issues = issues
        for idx in range(old_cols, ncol):
            name = str(header[idx])
            missing = 0
            for row in rows:
                if idx >= len(row) or str(row[idx]).strip() == "":
                    missing += 1
            ok = n_rows - missing
            st[name] = {"OK": ok, "MISSING": missing, "NOT_DETECTED": 0, "BELOW_LOD": 0}
            issues.append(
                {
                    "field": name,
                    "n_total": n_rows,
                    "n_missing": missing,
                    "missing_rate": round(missing / float(n_rows), 6) if n_rows else 0.0,
                    "n_outlier": 0,
                    "n_unit_fixed": 0,
                    "n_format_fixed": 0,
                    "actions": "多表左连接新增列（未匹配留空串；未换算单位、未填补）",
                }
            )
    except Exception:
        return


def _report_payload(joins: List[dict], header_after: Sequence[Any], rows_left: int) -> dict:
    """join_report：顶层放第一条已连接（否则第一条）的结果，joins 列全部。"""
    joined = [j for j in joins if str(j.get("status")) == "joined"]
    first = dict(joined[0]) if joined else (dict(joins[0]) if joins else {})
    payload: Dict[str, Any] = {
        "secondary": str(first.get("secondary", "")),
        "key": str(first.get("key", "")),
        "matched": int(first.get("matched", 0) or 0),
        "unmatched_right": int(first.get("unmatched_right", 0) or 0),
        "rows_left": int(first.get("rows_left", rows_left) or 0),
        "added_columns": list(first.get("added_columns") or []),
        "status": str(first.get("status") or ("no_secondary" if not joins else "no_key")),
        "tables_joined": len(joined),
        "columns_after": len(list(header_after or [])),
        "joins": joins,
    }
    return payload


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------


def extend(inp: Any, res: Any, out_dir: Any, report_numbers: Any = None) -> dict:
    """处理主表之外的表：各自清洗 + 能按主键对齐的就左连接进主表。

    返回 ``{"tables":[...], "artifacts":{name: path}, "join_report": {...}, "notes":[...]}``。
    纯标准库、确定性、绝不抛异常（内部 try/except，失败写 notes）。
    """
    out: Dict[str, Any] = {"tables": [], "artifacts": {}, "join_report": {}, "notes": []}
    try:
        _extend_impl(inp, res, out_dir, report_numbers, out)
    except Exception as exc:  # 兜底：保留已产出的部分结果
        _note(out["notes"], "MULTITABLE_EXCEPTION: %s（返回已产出部分）" % type(exc).__name__)
    return out


def _extend_impl(inp: Any, res: Any, out_dir: Any, report_numbers: Any, out: dict) -> None:
    notes: List[str] = out["notes"]
    header = list(getattr(res, "header", None) or [])
    tables = [t for t in (getattr(inp, "tables", None) or []) if t is not None and (getattr(t, "header", None) or [])]
    if not header or not tables:
        return  # 无主表可扩展：静默（不是故障）
    base_sig = _sig(header)
    rest = [t for t in tables if _sig(t.header) != base_sig]
    if not rest:
        return  # 全部同表头，已由 engine 合并：静默
    ordered = sorted(rest, key=lambda t: (str(getattr(t, "name", "")).lower(), str(getattr(t, "name", ""))))
    if len(ordered) > MAX_TABLES:
        _note(
            notes,
            "TABLE_CAP: 待处理表 %d 张，只处理前 %d 张（%s）"
            % (len(ordered), MAX_TABLES, ", ".join(str(getattr(t, "name", "")) for t in ordered[:MAX_TABLES])),
        )
        ordered = ordered[:MAX_TABLES]

    # report_numbers 只作交叉核对（数字以 res 为准），不做任何推断
    try:
        given_rows = int((report_numbers or {}).get("rows_out", len(res.rows or [])))
    except Exception:
        given_rows = len(res.rows or [])
    if given_rows != len(res.rows or []):
        _note(
            notes,
            "ROWCOUNT_MISMATCH: report_numbers.rows_out=%s 与 res.rows=%d 不一致（以 res 为准）"
            % (given_rows, len(res.rows or [])),
        )

    out_path = Path(out_dir) if out_dir is not None else Path(".")
    key_names = _key_names(res, inp)
    used_stems: Any = set()
    cur_header = list(header)
    cur_rows = [list(r) for r in (res.rows or [])]
    joins: List[dict] = []
    joined_any = False

    for table in ordered:
        name = str(getattr(table, "name", "") or "")
        try:
            rows_in = len(getattr(table, "rows", None) or [])
            if rows_in > MAX_ROWS:
                _note(
                    notes,
                    "TABLE_SKIPPED_LARGE: %s 有 %d 行（上限 %d），只记录不处理" % (name, rows_in, MAX_ROWS),
                )
                continue
            stem = _unique_stem(used_stems, _stem_of(name))
            sub_inp = _sub_inputs(inp, table)
            if sub_inp is None:
                _note(notes, "TABLE_SKIPPED_INPUTS: %s 无法构造单表 Inputs，已跳过" % name)
                continue
            sub_res = _engine.clean(sub_inp)
            artifact = "cleaned_%s.csv" % stem
            if _atomic_write(out_path / artifact, _csv_text(getattr(sub_res, "header", []) or [], getattr(sub_res, "rows", []) or [])):
                out["artifacts"]["cleaned_%s" % stem] = artifact
            else:
                _note(notes, "TABLE_WRITE_FAILED: %s 未能落盘 %s" % (name, artifact))
            sub_key_names = [k for k in key_names if _find_col(getattr(sub_res, "header", None) or [], k) is not None]
            out["tables"].append(
                {
                    "file": name,
                    "rows_in": rows_in,
                    "rows_out": len(getattr(sub_res, "rows", None) or []),
                    "columns": len(getattr(sub_res, "header", None) or []),
                    "faults": dict(getattr(sub_res, "faults", None) or {}),
                    "changes": len(getattr(sub_res, "changes", None) or []),
                    "key_fields": list(sub_key_names),
                }
            )
            entry, new_header, new_rows = _try_join(cur_header, cur_rows, sub_res, table, stem, key_names)
            joins.append(entry)
            if new_header is not None and new_rows is not None:
                cur_header, cur_rows = new_header, new_rows
                joined_any = True
        except Exception as exc:
            _note(notes, "TABLE_EXCEPTION: %s（%s），已跳过该表" % (name, type(exc).__name__))

    applied = False
    if joined_any:
        # 先落盘再就地更新 res：写失败则 res 保持原样（主流程不受影响）
        if _atomic_write(out_path / "cleaned.csv", _csv_text(cur_header, cur_rows)):
            try:
                res.header[:] = cur_header
                res.rows[:] = cur_rows
            except Exception:
                res.header = cur_header
                res.rows = cur_rows
            _register_columns(res, len(header), cur_header, cur_rows)
            applied = True
            _note(
                notes,
                "JOIN_APPLIED: %d 张表已左连接进主表，cleaned.csv 列数 %d → %d"
                % (len([j for j in joins if str(j.get("status")) == "joined"]), len(header), len(cur_header)),
            )
        else:
            for entry in joins:
                if str(entry.get("status")) == "joined":
                    entry["status"] = "join_write_failed"
            _note(notes, "JOIN_WRITE_FAILED: cleaned.csv 覆盖失败，主表未改动")

    if joins:
        out["join_report"] = _report_payload(joins, cur_header if applied else header, len(res.rows or []))
        if _atomic_write(out_path / "join_report.json", _json_text(out["join_report"])):
            out["artifacts"]["join_report"] = "join_report.json"
        else:
            _note(notes, "JOIN_REPORT_WRITE_FAILED: join_report.json 未能落盘")
