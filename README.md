# sci-data-cleaning · 科研数据清洗与处理

一个**确定性**的科研表格清洗 Skill：读数据字典 + 单位/QC 规则 + 清洗工单，逐格修复
存储/编码故障，产出可复算的质量报告与**逐格改动账本**，并在同一次运行里跑
「朴素 baseline vs 本 Skill」的**同输入对照**（多数作品没有这一块）。

- 入口：`scripts/run_skill.py`（`src/reproduce.py` 为 ARM 兼容转发）
- 依赖：Python 3.9+ **仅标准库**，不联网
- 产物：`result.json`（契约反射）+ `cleaned.csv` + `change_log.csv` + `field_issues.csv`
  + `quality_report.md/.json` + `assertions.json` + `comparison.json`
  + `workorder_trace.csv` + `rules_effective.json` + `run.log`
- 约束：`case_id` 逐字复制、`output_contract` 全字段回填、任何异常 exit 0、先写 partial

## 快速开始

```bash
python3 scripts/run_skill.py --case case.json --input . --out out --work out/work
```

默认（评测环境）：`--case /input/case.json --input /input --out /app/output --work /app/work`。

## 目录

```
SKILL.md                 技能说明（给 Agent 读的操作手册）
references/INTERFACE.md  内部接口契约（数据结构和函数签名）
references/rules.json    23 类故障码：class / 动作 / 依据 / 可逆性
scripts/run_skill.py     唯一入口（契约反射 + 编排 + 兜底）
scripts/cleaning/io.py   解码回退、分隔符嗅探、字典/QC/工单解析
scripts/cleaning/engine.py  清洗引擎（缺失四分类 / 数值单位日期 / 去重 / 异常）
scripts/cleaning/report.py  断言 / 报告 / 对照 / 工单追溯
scripts/selftest.py      8 场景自测（含 10 万行规模与双跑字节一致）
src/reproduce.py         ARM entrypoint 转发
```

## 设计取舍

1. **只标记不填补**：缺失/删失四分类（MISSING / NOT_DETECTED / BELOW_LOD / 真值 0），
   不做统计填补、不推断总体参数 —— 这是本题的硬红线。
2. **单位换算走 decimal 定点**，只接受 10 的整数次幂因子；`mW`/`MW` 大小写敏感不互转，
   无法确定的单位一律降级为 `U2_unit_mismatch` 并保留原值。
3. **报告数字只有一个来源**：`collect_numbers()`；`assertions.json` 从清洗后的表重算，
   不过就不过。
4. **异常值只 flag**（声明边界 + IQR×3 双通道），工单显式要求才 winsorize。

## 限制

- `.xls`（旧二进制）、`.xlsb`、`.ods` 不解析，记 `UNSUPPORTED_FORMAT` 降级；`.xlsx/.xlsm` 用**纯标准库**（zipfile + ElementTree）
  读第一张工作表，支持共享字符串/内联字符串/布尔/公式缓存值/日期样式，20 万行读入约 12 秒。
- 非十次幂单位（mmHg/atm/°F）不换算。
- 中文二次乱码只还原 Latin-1 补区那一族（避免误伤正常中文）。

## 示例

包内 `examples/demo/` 是**合成样例**（10 行），仅用于演示接口，**不是**官方测评结果。
