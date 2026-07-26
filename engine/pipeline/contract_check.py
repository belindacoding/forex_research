"""策略编写契约的静态检查（m5-backlog 4；契约全文见
docs/strategy-authoring-contract.md）。

强制点（AST 级，import 之前执行——resolve_factory 的前置步骤）：

1. **随机性只允许来自施种源**：`random` 模块全局函数与 `np.random.*`
   传统全局接口（apply_seeds 已施种）。禁用绕过全局种子的构造：
   `default_rng` / `Generator` / `PCG64` 等 BitGenerator / `SeedSequence` /
   `SystemRandom` / `random.Random` 实例 / `os.urandom` / `secrets` /
   `uuid`。
2. **无时钟**：`time` / `datetime.now` / `date.today`——时间只有
   ctx.ts_utc_ms（CLAUDE.md 禁令 7 的静态面）。
3. **无数据入口**：内建 `open`、`pathlib` 读写、polars/pandas 的
   `read_*`/`scan_*`——特征只能来自 runner 重建的 ctx（m5-backlog 2）。
4. **无网络/子进程**：socket / httpx / urllib / subprocess。

静态检查是纵深防御的一层（走私常量防不了——那是 paranoid 子进程与
S5 adversary 的责任面），但把最常见的非确定性来源在 import 前拦死。
"""

from __future__ import annotations

import ast
from pathlib import Path

CONTRACT_VERSION = "contract-1.0.0"

# 禁用的属性/名字（无论从哪个模块取到）
_BANNED_NAMES = {
    "default_rng", "SeedSequence", "SystemRandom", "getstate", "setstate",
    "PCG64", "PCG64DXSM", "MT19937", "Philox", "SFC64", "BitGenerator",
    "urandom", "token_bytes", "token_hex", "uuid1", "uuid4",
}
# 禁用的 import 顶层模块
_BANNED_MODULES = {"secrets", "socket", "subprocess", "httpx", "urllib",
                   "requests", "time", "uuid"}
# (链末二元组) 禁用：单独的名字太常见，不宜全局禁。比对属性链的最后
# 两段，如 np.random.Generator → ("random", "Generator")
_BANNED_TAIL_PAIRS = {
    ("random", "Random"),        # 实例私有状态绕开全局种子
    ("random", "Generator"),
    ("datetime", "now"), ("datetime", "today"), ("date", "today"),
}
_BANNED_CALLS = {"open", "exec", "eval", "__import__", "input"}


class ContractViolation(Exception):
    pass


def _attr_chain(node: ast.Attribute) -> str:
    parts = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    return ".".join(reversed(parts))


def check_strategy_source(path: Path) -> None:
    """对策略模块源文件做契约静态检查；违规抛 ContractViolation
    （列出全部违规点，含行号）。"""
    src = Path(path).read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(path))
    problems: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.split(".")[0]
                if top in _BANNED_MODULES:
                    problems.append(f"L{node.lineno}: import {a.name}"
                                    f"（{top} 在策略中禁用）")
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            if top in _BANNED_MODULES:
                problems.append(f"L{node.lineno}: from {node.module} import …"
                                f"（{top} 在策略中禁用）")
            for a in node.names:
                if a.name in _BANNED_NAMES:
                    problems.append(f"L{node.lineno}: from {node.module} "
                                    f"import {a.name}（禁用名）")
        elif isinstance(node, ast.Attribute):
            if node.attr in _BANNED_NAMES:
                problems.append(
                    f"L{node.lineno}: {_attr_chain(node)}（{node.attr} 禁用："
                    "随机性只允许来自施种的 random/np.random 全局接口）")
            else:
                chain = _attr_chain(node)
                parts = chain.split(".")
                if len(parts) >= 2 and (parts[-2], parts[-1]) in _BANNED_TAIL_PAIRS:
                    problems.append(f"L{node.lineno}: {chain}（禁用组合）")
                elif node.attr.split("_")[0] in ("read", "scan") and "_" in node.attr:
                    # polars/pandas 的 read_parquet/scan_csv 等数据入口
                    problems.append(
                        f"L{node.lineno}: {chain}（策略无数据入口——"
                        "特征只能来自 runner 重建的 ctx）")
        elif isinstance(node, ast.Name) and isinstance(getattr(node, "ctx", None),
                                                       ast.Load):
            if node.id in _BANNED_NAMES:
                problems.append(f"L{node.lineno}: {node.id}（禁用名）")
        elif isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name) and f.id in _BANNED_CALLS:
                problems.append(f"L{node.lineno}: {f.id}(...)（策略禁止"
                                "文件/动态代码入口）")

    if problems:
        raise ContractViolation(
            f"{path}: 策略编写契约违规（{len(problems)} 处，"
            "见 docs/strategy-authoring-contract.md）:\n  - "
            + "\n  - ".join(problems))
