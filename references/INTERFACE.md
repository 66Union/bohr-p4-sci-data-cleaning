# 内部接口契约（构建用，随包发布为 references/INTERFACE.md）

所有模块：**Python 3 标准库 only**，无网络，无第三方依赖，Python 3.9+ 语法。
所有公开函数：**不抛异常**（内部 try/except，失败返回带 `warnings` 的空结构）。
所有输出：确定性（同输入 → 逐字节相同），不依赖当前工作目录（用 `Path(__file__).resolve()`）。

目录：

```
c2/skill/
├── SKILL.md
├── scripts/
│   ├── run_skill.py          # 唯一入口（lead 写）
│   ├── cleaning/
│   │   ├── __init__.py
│   │   ├── io.py             # 输入发现/解码/解析（subagent A）
│   │   ├── engine.py         # 清洗引擎（subagent A）
│   │   └── report.py         # 断言/报告/对照（subagent A）
│   └── selftest.py           # 内置自测（subagent A）
└── references/
    ├── rules.json            # 22 类故障码 + 动作 + 依据模板（subagent A）
    └── INTERFACE.md          # 本文件
```

## 1. io.py

```python
@dataclass
class FieldSpec:
    name: str                 # 原表头，逐字
    raw_header: str
    unit: str | None          # "mg/L"
    type: str                 # "number"|"date"|"text"|"unknown"
    lo: float | None
    hi: float | None
    missing_tokens: list[str] # 该字段额外声明的缺失标记
    is_key: bool
    description: str
    quote: str                # 字典原文一行（做 basis）

@dataclass
class Table:
    path: Path
    name: str                 # 文件名
    encoding: str             # 实际解码用的编码
    encoding_degraded: bool
    delimiter: str
    header: list[str]
    rows: list[list[str]]     # 原样字符串，行数与 header 对齐（短行补 ""）
    line_offsets: list[int]   # 每行在原文件中的行号（1-based），用于 locator

@dataclass
class Inputs:
    root: Path
    case: dict                # case.json（坏 JSON → {}）
    case_id: str              # 逐字复制，缺失则 "unknown"
    task_md: str
    tables: list[Table]
    fields: list[FieldSpec]   # 来自数据字典；无字典 → 从表头推断
    qc: dict                  # {"per_field": {name: {...}}, "global": {...}}
    workorder: list[dict]     # [{"id","text","fields":[...],"action":str}]
    dictionary_path: Path | None
    qc_paths: list[Path]
    workorder_path: Path | None
    warnings: list[str]

def discover(input_dir: Path, case_path: Path | None = None) -> Inputs: ...

def read_text_any(path: Path) -> tuple[str, str, bool]:
    """返回 (text, encoding_used, degraded)。尝试顺序 utf-8-sig → utf-8 → gb18030 → latin-1。"""

def sniff_delimiter(sample: str) -> str: ...

def parse_dictionary(text: str) -> list[FieldSpec]: ...
def parse_qc_rules(paths: list[Path], fields: list[FieldSpec]) -> dict: ...
def parse_workorder(text: str) -> list[dict]: ...
def infer_fields(header: list[str]) -> list[FieldSpec]: ...
```

解析要宽容：字典可能是 markdown 表格、`key: value` 行、JSON、YAML-ish；QC 规则可能是 JSON（`{"metric": {...}}`、`{"fields":[...]}`）、markdown 表格。解析不出来就返回 `[]`/`{}` 并 append warning，**不抛**。

## 2. engine.py

```python
@dataclass
class Change:
    row_id: str          # 稳定行标识：原文件行号 + 主键值（如 "L12|S-07"）
    row_no: int          # 清洗后行号（1-based，不含表头）
    field: str
    raw: str
    cleaned: str
    fault: str           # 见 rules.json 的 fault code
    rule_id: str         # 如 "M4.sentinel.out_of_range"
    basis: str           # 字典/工单原文 quote（≤120 字符）
    reversible: bool

@dataclass
class CleanResult:
    header: list[str]
    rows: list[list[str]]
    row_ids: list[str]           # 与 rows 对齐
    changes: list[Change]
    field_issues: list[dict]     # {field, n_total, n_missing, missing_rate, n_outlier, n_unit_fixed, n_format_fixed, actions}
    duplicates: dict             # {"exact_removed":int,"near_groups":[[row_ids]],"near_removed":int,"key":[...]}
    outliers: list[dict]         # {row_id, field, value, lo, hi, action:"flagged"}
    units: dict                  # {field: {"from":[...],"to":"mg/L","factor":0.001}}
    faults: dict                 # {fault_code: count}
    status_values: dict          # {field: {"OK":n,"MISSING":n,"NOT_DETECTED":n,"BELOW_LOD":n}}
    notes: list[str]

def clean(inp: Inputs) -> CleanResult: ...
def naive_baseline(inp: Inputs) -> CleanResult:
    """模拟"基础 Agent"：整行去重 + 列均值填补数值缺失 + 不做单位换算 + 不识别 ND/LOD。
       同样的返回结构，用于 comparison.json。"""

def metric_block(res: CleanResult, inp: Inputs) -> dict:
    """统一 6 个指标，baseline 与 skill 用同一函数计算：
    faults_detected / faults_missing / false_changes / report_mismatches /
    residual_unit_errors / manual_edits_needed"""
```

### 清洗规则（必须实现，顺序固定）

1. **编码/结构修复**（表级）：BOM、全角空格→半角、NBSP/ZWSP 去除、列数不齐补齐、重复表头行删除、空行删除。
2. **主键规范化**：strip、内部连续空格折叠、全角→半角、大小写保留原值但用 lower 做比较键。
3. **缺失/删失分类**（按字段）：
   - `MISSING`：空、na/n/a/nan/null/none/-/--/./?/缺/缺失/未填/无/空白（大小写不敏感）
   - `NOT_DETECTED`：nd/n.d./not detected/未检出/未检测
   - `BELOW_LOD`：<lod/<loq/<dl/bdl/bql/低于检出限/低于定量限/trace/tr
   - `SENTINEL`：-999/-9999/-99/9999/99999/±1e99 —— **仅当超出字段 [lo,hi] 或字段未声明边界**才视为缺失
   - `0`/`0.0`/`nd(0)` → **真值 0，保留**（绝不转缺失）
   - 清洗值列置空，状态写入 `status_values`；`change_log` 记 `reversible=True`
4. **数值规范化**：千分位逗号、科学计数法、小数逗号（`,`` 且无点 → 点）、全角数字、尾随单位（`12.5 mg/L`）、`%`、`±` 误差（取主值并把误差记 notes）、正负号残留。
5. **单位换算**：以字段声明的 canonical unit 为目标，按因子表换算（mg/L↔µg/mL 1:1、µg/L↔mg/L ×0.001、ppm≈mg/L、mM↔µM ×1000、`MW`/`mW` 大小写敏感不换算）。换算后**保留原始有效位**（用 decimal 定点，不用 float 格式化）。
6. **日期**：`%Y-%m-%d`、`%Y/%m/%d`、`%Y.%m.%d`、`%d-%b-%y`、`DD/MM/YYYY`（当 DD>12 才判定）、Excel 序列号（40000–60000）。统一 ISO `YYYY-MM-DD`；解析失败 **不改值**，记 `F8_date_unparsed`。
7. **重复**：exact（全字段相同）与 near（主键规范化后相同；或主键相同且数值差 <1e-9）。保留**信息最全**的一条（非空单元格最多 → 其次原文件行号最小），其余移除；每组写 `near_groups`。
8. **异常值**：只用**声明边界**（字段 lo/hi 或 QC 规则）或 IQR×3.0 兜底；**只 flag 不改值**（`outliers[]`），除非 workorder 明确写 remove/winsorize。
9. **禁止**：统计填补、推断总体参数、把 ND/LOD 写成 0、删除无法解释的行。

### 规则码（写进 `rules.json`，change.fault 用它）

`M1_missing_blank, M2_not_detected, M3_below_loq, M4_sentinel, F1_encoding, F2_invisible, F3_thousands, F4_scientific, F5_trailing_unit, F6_fullwidth, F7_decimal_comma, F8_date_format, F8b_date_unparsed, F9_precision, U1_unit_convert, U2_unit_mismatch, D1_exact_dup, D2_near_dup, O1_out_of_bounds, O2_outlier, S1_header_row, S2_row_width, K1_key_normalize`

## 3. report.py

```python
def assertions(res, cleaned_rows, report_numbers: dict) -> dict:
    """返回 {"checks":[{"id","title","pass","reported","recomputed","detail"}],"passed":n,"total":n}
    至少 8 条：行数、各状态计数、缺失率、重复数、单位换算数、异常数、报告数字合计。"""

def quality_md(inp, res, checks, report_numbers: dict) -> str:
    """生成 quality_report.md。**所有数字来自 report_numbers**，正文不得出现未进断言的数。"""

def workorder_trace(inp, res) -> list[dict]:
    """每个工单条目 → 命中规则 → 影响字段 → 影响行数 → 产物位置；未命中写 status="unaddressed"。"""

def comparison_json(base: CleanResult, skill: CleanResult, inp) -> dict:
    """{"baseline":{...6指标},"skill":{...},"delta":{...},"method":"same input, same metrics, deterministic"}"""

def field_issues_csv(res) -> str
def change_log_csv(res) -> str
def cleaned_csv(res) -> str
```

CSV 一律 UTF-8 无 BOM、`\n` 换行、`csv.writer(lineterminator="\n")`、字段内引号标准转义。

## 4. 验收（子代理自测必须跑过）

```bash
python -B c2/skill/scripts/selftest.py
```
必须覆盖：空目录、坏 JSON、空表（仅表头）、GB18030 乱码、主键冲突、单位缺失、10 万行不 OOM（可 `--rows` 限制）、两次运行输出字节一致。
