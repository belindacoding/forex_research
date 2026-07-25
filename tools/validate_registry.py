#!/usr/bin/env python3
"""Symbol Registry 校验器（M0 交付物）。

用法:
    python tools/validate_registry.py symbols/            # 报告模式（M0 验收）
    python tools/validate_registry.py symbols/ --strict   # 待核实项非空即失败（研究期 CI 用）
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pydantic import ValidationError

from engine.registry import load_symbol


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    strict = "--strict" in sys.argv
    root = Path(args[0]) if args else Path("symbols")

    yamls = sorted(root.glob("*.yaml"))
    if not yamls:
        print(f"✗ {root} 下没有 registry YAML", file=sys.stderr)
        return 1

    errors = 0
    unverified_total = 0
    for path in yamls:
        try:
            spec = load_symbol(path)
        except (ValidationError, Exception) as e:  # noqa: BLE001 — CLI 边界，报告后退出
            print(f"✗ {path}: schema 校验失败\n{e}", file=sys.stderr)
            errors += 1
            continue

        fields = spec.unverified_fields()
        events = spec.unverified_events()
        unverified_total += len(fields) + len(events)
        print(f"✓ {path} — schema 有效（{spec.symbol}）")
        if fields:
            print(f"  ⚠ 待核实字段（{len(fields)}）：使用前必须从 MT5 specification 填入")
            for f in fields:
                print(f"    - {f}")
        if events:
            print(f"  ⚠ 未核实事件（{len(events)}）：核实前不得被策略/引擎使用")
            for e in events:
                print(f"    - structural_events.{e}")

    if errors:
        return 1
    if strict and unverified_total:
        print(f"✗ --strict：存在 {unverified_total} 个待核实项", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
