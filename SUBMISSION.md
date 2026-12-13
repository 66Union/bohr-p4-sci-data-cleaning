# SUBMISSION · 科研数据清洗与处理（challenge-a0e888fa）

作品：`sci-data-cleaning` v1.0.0 —— 一个确定性、逐格可追溯、自带 baseline 对照的科研表格清洗 Skill。

## 好任务：解决什么真实问题

科研数据在进入分析前必须过一遍"很脏的路"：仪器导出表的列名是缩写，缺失值有的写成空格、有的写成 `-999`，
同一批样品分散在多张转录表里，单位一处 `mg/L` 一处 `µg/mL`，质量报告最后一页的数字和清洗后的表对不上。
现有 Agent 的典型失败是：不读数据字典、按列均值填补、把"未检出"和"真值 0"混为一谈、只删完全重复、
格式转换丢精度、报告靠自然语言描述而与结果表不一致。

本题的隐藏案例就是**已发表汇总表的转录版 + 人为注入的存储/编码故障 + 数据字典 + 逐指标单位/QC 规则 + 清洗工单**，
判分依据是隐藏的 fault provenance。因此"把每个字段的处理写成规则、并让每一步可复算"比"支持更多格式"更有价值。

## 好作品：怎么用，关键流程，输入输出，适用条件

一条命令（评测环境默认值已对准 Harbor 契约）：

```bash
python3 /skills/weekly-skill/scripts/run_skill.py --case /input/case.json --input /input --out /app/output --work /app/work
```

流程（`prepare → judgement → finalize`，前两步全确定性，Agent 只在必要时补主观判断）：

1. **发现与解码**：UTF-8/BOM/GB18030/Latin-1 回退、分隔符嗅探、乱码还原；一切降级进 `degradations`。
2. **字典/QC/工单解析**：字段语义、单位、声明边界、缺失标记、主键；工单条目逐条编号并绑定规则。
3. **缺失四分类**：`MISSING / NOT_DETECTED / BELOW_LOD / 真值 0`；`-999` 类哨兵只在越界或未声明边界时算缺失；**只标记不填补**。
4. **数值与格式**：千分位、科学计数法、小数逗号、全角数字、尾随单位、不可见字符；decimal 定点保精度。
5. **单位换算**：换算到字典/QC 的 canonical unit，保留因子与可逆映射；`mW`/`MW` 大小写敏感不互转，无法确定的降级 `U2`。
6. **日期归一**：多格式 + Excel 序列号 → ISO；解析失败不改值、单独记账。
7. **去重**：exact + 主键规范化后的 near-duplicate，保留信息最全的一条，其余移除并记组。
8. **异常值**：声明边界（O1）+ IQR×3（O2）双通道，**只 flag 不改值**，工单显式要求才 winsorize。
9. **对账与追溯**：报告数字统一由 `collect_numbers()` 产出，`assertions.json` 从清洗后表重算；`workorder_trace.csv` 工单→规则→字段→行数→产物。
10. **增益对照**：同一次运行跑朴素 baseline（均值填补 + 整行去重 + 不换算单位），与 skill 用同一组指标比较。

输出：`result.json`（`output_contract` 全字段反射 + `case_id` 逐字复制）、`cleaned.csv`、`change_log.csv`、
`field_issues.csv`、`quality_report.md/.json`、`assertions.json`、`comparison.json`、`workorder_trace.csv`、
`rules_effective.json`、`run.log`。

适用：CSV/TSV 汇总表 + 字典 + 单位/QC 规则 + 工单的清洗任务。不适用：统计建模、图表排版、数据库运维、实验设计、论文写作。

## 好效果：有无对比，效果如何

**内部基线对照（同一输入、同一指标、确定性双跑）**：仓库内三套合成夹具（21–22 类注入故障，UTF-8/BOM/GB18030 三种编码）上，
`comparison.json` 的 `delta` 稳定为：

| 指标 | baseline（朴素） | skill | delta |
|---|---|---|---|
| 误改（false_changes） | 12 | 0 | **−12** |
| 漏检（faults_missing） | 2 | 1 | **−1** |
| 需人工复核（manual_edits_needed） | 15 | 2 | **−13** |
| 报告-表不一致（report_mismatches） | 0 | 0 | 0 |

**可复现**：三套夹具各跑两遍，11 个产物逐字节相同；10 万行规模单跑 < 120 s（预算 900 s）。
**降级**：空目录 / 坏 JSON / 仅表头 / GB18030 乱码 / 主键冲突 / 单位缺失 六类输入全部 exit 0 并留下合法 `result.json`。

> 以上数字来自**仓库内合成夹具**，不是官方测评结果；平台会用自己的 3 个隐藏案例重新运行。

## 目录

```
SKILL.md  README.md  SUBMISSION.md  GITHUB_URL.txt
references/{INTERFACE.md,rules.json}
scripts/{run_skill.py,selftest.py,cleaning/{io,engine,report}.py}
src/reproduce.py        # ARM entrypoint 转发
examples/demo/          # 合成示例（10 行，非官方结果）
```
