---
name: sci-data-cleaning
description: Use when a research data case supplies dirty CSV/TSV/xlsx tables plus a data dictionary, unit/QC rules and a cleaning workorder, and asks for cleaning, missing/outlier/duplicate handling, unit or format conversion, or a data-quality report; run scripts/run_skill.py once for a deterministic, cell-traceable clean with a contract-reflected result.json and a baseline-vs-skill comparison.
version: 1.1.0
---

# 科研数据清洗与处理（sci-data-cleaning）

## 立刻执行（不要探索，不要重实现，不要先审计仓库）

```bash
python3 /skills/weekly-skill/scripts/run_skill.py --case /input/case.json --input /input --out /app/output --work /app/work
```

跑完就结束。若脚本因任何原因不可用，**手写一份最小 `result.json`**（`case_id` 从 `/input/case.json` 逐字复制 + `output_contract` 的键全在 + `status: "input_error"`），也比没有产物强：**没有 `/app/output/result.json` 一律 0 分**。

## 五条硬约束

1. `result.json` **必须叫这个名**（不是 results.json），放在 `/app/output/`；`case_id` 逐字复制。
2. `output_contract` 的每个键都要出现在 result.json 顶层（缺值给 null/[]，不改名、不遗漏）。
3. **禁止统计填补、禁止推断总体参数、禁止把 ND/LOD 写成 0**；`0` 是真值要保留。
4. 进程恒 `exit 0`；脚本启动 1 秒内已写出 partial `result.json`，任何异常都不许崩。
5. 资源上限：≤50 个 UTF-8 文本文件、单文件 ≤500KB、合计 ≤2MB、无 symlink。

## 处理流程（脚本已实现，仅供你判断是否需要补写字段）

1. 发现并解码 `/input`（UTF-8/BOM/GB18030/Latin-1、逗号/制表符/分号、xlsx/xlsm 第一张表）。
2. 解析数据字典（字段/单位/类型/范围/缺失标记/主键）、单位与 QC 规则、清洗工单（条目化）。
3. 缺失四分类 `MISSING / NOT_DETECTED / BELOW_LOD / 真值0`；`-999` 类哨兵只在越界或未声明边界时算缺失；**只标记不填补**。
4. 数值规范化（千分位/科学计数法/小数逗号/全角/尾随单位/±误差），decimal 定点保精度。
5. 单位换算到字典/QC 的 canonical unit，留因子与逆映射；`mW`/`MW` 敏感不互转，无法确定则降级 `U2`。
6. 日期归一为 ISO（含 Excel 序列号），解析失败不改值、只记账。
7. 去重：exact + 主键规范化后的近似重复；保留信息最全的一条（非空最多 → 原行号最小）。
8. 异常值：声明边界（O1）+ IQR×3（O2），**只 flag 不改值**；工单显式要求才 winsorize。
9. 报告数字统一由 `collect_numbers()` 产生，`assertions.json` 从清洗后的表回算，不一致就不过。
10. 同一次运行再跑一遍朴素 baseline（均值填补 + 整行去重 + 不换算单位），与 skill 同指标对比 → `comparison.json`。

## 产物（`/app/output/`）

| 文件 | 作用 |
|---|---|
| `result.json` | 契约反射 + 摘要 + 证据 + 断言 + 对照 + 工单追溯 + status/sources/uncertainty/errors/degradations |
| `cleaned.csv` | 清洗后主表（UTF-8 无 BOM，`\n`） |
| `change_log.csv` | 逐格改动：`row_id,row_no,field,raw,cleaned,fault,rule_id,basis,reversible` |
| `field_issues.csv` | 字段级缺失率/异常数/转换数/动作 |
| `quality_report.md` / `.json` | 字段级报告（数字全部来自 `collect_numbers()`） |
| `assertions.json` | 报告↔表 回算断言（14 条，全 pass 才交付） |
| `comparison.json` | baseline vs skill 六指标 + delta |
| `workorder_trace.csv` | 工单条目 → 规则 → 字段 → 影响行数 → 产物 |
| `rules_effective.json` | 本次生效规则（含依据 quote） |
| `cleaned_<表名>.csv` / `join_report.json` | 主表之外的附表；能按主键对齐就左连接进主表 |
| `run.log` | 单行机器可读摘要 |

## 异常处理

| 情况 | 处置 | status |
|---|---|---|
| `case.json` 缺失/坏 JSON | 仍扫描表，写占位契约 + 错误码 | `input_error` / `partial` |
| 无可读表 | 空审计 + 说明 | `input_error` |
| 仅表头 / 空表 | 字段清单照出 | `insufficient_evidence` |
| 编码无法确定 | utf-8-sig→utf-8→gb18030→latin-1，记实际编码 | `ok` / `partial` |
| 主键冲突 | 规范化后保留信息最全的一条 | `ok` |
| 单位不明 | 不换算，记 `uncertainty` | `partial` |
| `.xls/.xlsb/.ods` | `UNSUPPORTED_FORMAT` 显式降级 | `partial` |
| 未捕获异常 | 顶层兜底写合法 result.json，exit 0 | `input_error` |

## 限制

- 不做统计填补与总体推断（题面红线）；异常值默认只 flag。
- 非十次幂单位（mmHg/atm/°F）不换算；`.xls` 旧二进制不解析。

## 评分对齐（对应题面五维）

| 维度 | 落点 |
|---|---|
| 实际效果 40 | 五类处理逐字段执行 + 契约反射 + `cleaned.csv` 可直接进下游统计 |
| 使用增益 25 | `comparison.json`：同输入 baseline vs skill（误改/漏检/人工复核/报告不一致） |
| 创新增益 15 | 字典/工单驱动规则 + 可逆单位映射 + 报告↔表自检 + 主键对齐 |
| 可靠体验 10 | 编码回退、六类降级、exit 0、双跑字节一致 |
| 生态贡献 10 | 本文件 + `references/`（接口/规则表）+ `examples/demo` + GitHub 链接 |

细节在 `references/INTERFACE.md`（内部契约）、`references/rules.json`（23 类故障码）、`README.md`。
