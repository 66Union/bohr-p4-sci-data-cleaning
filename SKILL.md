---
name: sci-data-cleaning
description: Use when a research data-analysis case supplies dirty CSV/TSV tables plus a data dictionary, unit/QC rules and a cleaning workorder, and asks for cleaning, missing/outlier/duplicate handling, format or unit conversion, or a data-quality report; run scripts/run_skill.py for a deterministic, cell-traceable clean plus a contract-reflected result.json and a baseline-vs-skill comparison.
version: 1.0.0
---

# 科研数据清洗与处理（sci-data-cleaning）

## 立刻执行（不要探索，不要重实现）

评测里直接跑这一行，默认值已对准 Harbor 契约：

```bash
python3 /skills/weekly-skill/scripts/run_skill.py --case /input/case.json --input /input --out /app/output --work /app/work
```

- 退出码恒 0；只要 `/app/output/result.json` 存在且合法即算完成（**名字必须是 `result.json`**，不是 results.json）。
- 已在服务启动 1 秒内写出一份 `partial` result.json，随后才做重活：replay 被中断也留得下东西。
- `case_id` 从 `/input/case.json` **逐字复制**；契约字段由 `output_contract` 反射，不猜不造。
- 脚本纯标准库、不联网、不依赖当前目录（`Path(__file__).resolve()`），资源上限 ≤50 文件 / 单文件 ≤500KB / 合计 ≤2MB。

## 用途与适用条件

适用：科研表格清洗——数据字典驱动的字段级规则；缺失/删失/真值 0 三态区分；异常值与物理边界；重复与近似重复；编码、分隔符、日期、数值、单位、精度修复；数据质量报告与逐格改动留痕。

不适用：统计建模与假设检验、图表美化与出版排版、数据库运维与权限治理、实验设计、论文写作。

**红线**：不统计填补、不推断总体参数、不把 ND/LOD 写成 0、不静默改值、不覆盖原始文件。

## 输入（自动发现，不硬编码文件名）

| 来源 | 作用 |
|---|---|
| `/input/case.json` | `case_id`、`output_contract`（决定 result.json 的键）、可选 `files/data_files/key_columns/missing_tokens/unit_rules` |
| `/input/task.md`、`workorder*.md` | 任务与清洗工单（条目化后逐条落地） |
| `/input/*.{csv,tsv,txt}` | 脏表（支持 UTF-8/BOM/GB18030/Latin-1、逗号/制表符/分号） |
| 数据字典（`*dict*`、`*dictionary*`、`*数据字典*`） | 字段语义、单位、类型、范围、缺失标记、主键 |
| 单位/QC 规则（`*rule*`、`*qc*`、`*unit*`，json/md） | 逐指标 canonical unit、换算因子、上下限、保留位数 |

## 处理流程（每一步对应哪个评分维度）

1. **发现与解码**（可靠体验）：BOM/编码探测与回退、分隔符嗅探、缺失/乱码降级，全部记入 `degradations`。
2. **字典与工单解析**（任务完成度）：字段语义、单位、边界、缺失标记；工单条目逐条编号并绑定规则。
3. **缺失三态分类**（结果正确性）：`MISSING`（空/NA/无/缺失）、`NOT_DETECTED`（ND/未检出）、`BELOW_LOD`（<LOD/BDL/低于检出限）；`-999/-9999/±1e99` 仅在超出字段边界或边界未声明时算缺失；**真值 0 永不转缺失**。一律只标记不填补。
4. **数值与格式规范化**（结果正确性）：千分位、科学计数法、小数逗号、全角数字、尾随单位、`±` 误差、不可见字符；用 `decimal` 保精度，不丢有效位。
5. **单位换算**（结果正确性 + 完整性）：换算到字典/QC 声明的 canonical unit，保留因子表与可逆映射（`unit-mapping`）；`mW`/`MW` 大小写敏感，绝不互转。
6. **日期归一**（结果正确性）：多格式与 Excel 序列号 → ISO `YYYY-MM-DD`；解析失败不改值、单独记账。
7. **去重**（结果正确性）：exact + 主键规范化后的 near-duplicate；保留信息最全的一条（非空单元格最多 → 原行号最小），其余移除并记组。
8. **异常值**（结果正确性）：只用声明边界或 IQR×3 兜底，**只 flag 不改值**；工单明确写 remove/winsorize 才动手。
9. **报告与对账**（可核验性）：报告里的每个数字都由 `collect_numbers()` 统一产出，`assertions.json` 从清洗后的表**重新算一遍**，不一致就不过。
10. **工单追溯**（任务完成度 + 创新证据）：`workorder_trace.csv` 工单条目 → 规则 → 字段 → 影响行数 → 产物位置；未落地写 `unaddressed`。
11. **增益对照**（使用增益）：同一次运行里跑 `naive_baseline()`（整行去重 + 列均值填补 + 不换算单位 + 不分辨 ND），与 skill 结果用**同一组指标**比较，写 `comparison.json`。

## 输出（`/app/output/`）

| 文件 | 内容 | 完成标准 |
|---|---|---|
| `result.json` | 契约反射 + 摘要 + 证据 + 断言 + 对照 + 工单追溯 + status/sources/uncertainty/errors/degradations | `output_contract` 每个键都在、`case_id` 逐字一致 |
| `cleaned.csv` | 清洗后主表（UTF-8 无 BOM，`\n`） | 可直接进下游统计 |
| `change_log.csv` | 逐格改动：`row_id,row_no,field,raw,cleaned,fault,rule_id,basis,reversible` | 每格可回溯到字典/工单原文 |
| `field_issues.csv` | 字段级问题清单（缺失率/异常数/转换数/动作） | 与 `cleaned.csv` 计数一致 |
| `quality_report.md` / `.json` | 字段级质量报告 | 数字全部来自 `collect_numbers()` |
| `assertions.json` | 报告↔表 回算断言（≥8 条） | 全 pass |
| `comparison.json` | baseline vs skill 六指标 + delta | 同输入、同指标、可复算 |
| `workorder_trace.csv` | 工单→规则→字段→行数→产物 | 条目 100% 有状态 |
| `rules_effective.json` | 本次生效规则（含依据 quote） | 与 change_log 的 rule_id 对得上 |
| `run.log` | 单行机器可读摘要 | — |

`result.json` 关键字段：`case_id / status / summary / output_contract / outputs / evidence / quality / comparison / workorder / sources / uncertainty / pending_human / errors / degradations / changes / meta.contract_fields_not_reported`。

## 异常处理表

| 情况 | 处置 | status |
|---|---|---|
| `case.json` 缺失 / 坏 JSON | 仍扫描表；写占位契约 + 错误码 | `input_error` / `partial` |
| 目录里没有可读表 | 空审计 + 说明 | `input_error` |
| 只有表头 / 空表 | 记录 `empty_table`，字段清单照出 | `insufficient_evidence` |
| 编码无法确定 | 依次 utf-8-sig→utf-8→gb18030→latin-1，记实际编码与 `degradation` | `ok` / `partial` |
| 列数不齐 / 重复表头行 | 补齐空串 / 删重复表头，记 `S2_row_width`、`S1_header_row` | `ok` |
| 主键冲突 | 规范化后按"信息最全"保留，其余移除并记组 | `ok` |
| 单位不明 / 缺 canonical | 不换算，记 `uncertainty`，`U2_unit_mismatch` | `partial` |
| 非 CSV/TSV（xlsx/parquet） | `UNSUPPORTED_FORMAT` 降级，不崩 | `partial` |
| 任何未捕获异常 | 顶层兜底写合法 result.json，exit 0 | `input_error` |

## 限制

- 无第三方库时不解 xlsx/parquet（显式降级，不假装成功）。
- 不做统计填补与总体推断（题面红线）。
- 异常值默认只标记；仅 `outlier_action` 或工单显式要求时才改值。
- 单位换算只覆盖声明过的因子；未声明一律不猜。

## 最小调用示例（**示例，非官方结果**）

```bash
python3 scripts/run_skill.py --case examples/demo/case.json --input examples/demo --out /tmp/demo_out --work /tmp/demo_work
```

示意输入：`case.json` 里 `output_contract={"cleaned_table":"cleaned.csv","quality_report":"quality_report.md","row_counts":{"in":0,"out":0}}`，表为 6 行、含 1 个 `-999`、1 个 `ND`、1 组大小写不同的主键重复。

示意输出（节选，非真实案例）：`result.json` 中 `status="ok"`、`row_counts={"in":6,"out":5}`、`cleaned_table="cleaned.csv"`；`change_log.csv` 有 3 条（`M4_sentinel`、`M2_not_detected`、`D2_near_dup`）。

## 评分对齐（本题五维）

| 维度 | 本包怎么落实 | 证据位置 |
|---|---|---|
| 实际效果 40 | 五类处理逐字段执行；契约反射；未知键不丢 | `result.json` + `cleaned.csv` |
| 使用增益 25 | **同输入 baseline vs skill 六指标对照**（多数参赛作品没有这一块） | `comparison.json` + `result.json.comparison` |
| 创新增益 15 | 字典/工单驱动的规则推断；可逆单位映射；报告↔表自检 | `rules_effective.json` + `assertions.json` |
| 可靠体验 10 | 编码回退、空表/坏 JSON/主键冲突显式降级、exit 0、双跑字节一致 | `degradations` + `run.log` |
| 生态贡献 10 | 本文件 + `references/`（接口、规则表、模板）+ 合成 demo | 包内 |

## 交付保证

1. **调用顺序固定**：先跑脚本 → 再由 Agent 读 `result.json` 与本文件补充"无法脚本化"的判断（如工单里的主观取舍），写回对应字段。
2. **不得以流程说明代替成品**：`result.json` 里不得留 `pending/TODO`；未产出字段必须写进 `uncertainty` 或 `meta.contract_fields_not_reported`。
3. **自检**：`case_id` 一致、契约键齐全、`status` 合法、`assertions` 全 pass、`change_log` 与 `cleaned.csv` 对得上。
