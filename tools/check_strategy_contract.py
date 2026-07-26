#!/usr/bin/env python3
"""strategies/ 全量策略编写契约静态检查（make check 接入，m5-backlog 4）。

契约全文：docs/strategy-authoring-contract.md。runner 在每次 run 前
（resolve_factory）也做同一检查——这里是 CI 面的整仓扫描。
空目录 = 通过。
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from engine.pipeline.contract_check import (ContractViolation,   # noqa: E402
                                            check_strategy_source)


def main() -> int:
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO / "strategies"
    files = sorted(p for p in root.rglob("*.py") if p.name != "__init__.py")
    if not files:
        print(f"✓ {root} 无策略文件")
        return 0
    problems = 0
    for f in files:
        try:
            check_strategy_source(f)
            print(f"✓ {f.relative_to(REPO)}")
        except ContractViolation as e:
            print(f"✗ {e}")
            problems += 1
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
