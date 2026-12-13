"""cleaning —— 科研汇总表清洗核心库（纯标准库，确定性，不抛异常）。

模块职责
--------
io      : 输入发现 / 编码解码 / 字典·QC·工单解析（INTERFACE.md §1）
engine  : 清洗引擎，clean() 按契约 §2 规则 1..9 固定顺序执行；naive_baseline() 为对照组
report  : 断言 / quality_report.md / 工单追踪 / 对照 / CSV 渲染（§3）

典型用法
--------
>>> from cleaning import io, engine, report
>>> inp = io.discover(Path("/input"))
>>> res = engine.clean(inp)
>>> open("cleaned.csv", "w", encoding="utf-8", newline="").write(report.cleaned_csv(res))

约束
----
* 只用 Python 3.9+ 标准库，不联网，无第三方依赖；
* 所有公开函数内部 try/except，失败写 warnings/notes 并返回空结构；
* 同一输入两次运行，产物逐字节相同（无 time/random/hash 顺序依赖）。
"""

from __future__ import annotations

__version__ = "1.0.0"
__all__ = ["io", "engine", "report", "__version__"]

try:  # 子模块导入失败不应让整个包不可用
    from . import io  # noqa: F401
except Exception:  # pragma: no cover
    io = None  # type: ignore[assignment]

try:
    from . import engine  # noqa: F401
except Exception:  # pragma: no cover
    engine = None  # type: ignore[assignment]

try:
    from . import report  # noqa: F401
except Exception:  # pragma: no cover
    report = None  # type: ignore[assignment]
