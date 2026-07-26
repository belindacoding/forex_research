#!/usr/bin/env python3
"""FTMO ruleset 校验器 + verified_on 时效告警（M4 交付，接入 make check）。

用法:
    python tools/check_rulesets.py rulesets/            # schema 校验 + 时效告警
    python tools/check_rulesets.py rulesets/ --strict   # 告警也算失败（CI 硬门用）
    python tools/check_rulesets.py rulesets/ --github   # 额外输出 GitHub
                                                        # ::warning/::error annotation

退出码：schema 失败 / verified_on 在未来 → 1；仅时效告警 → 0
（--strict 时 → 1）。
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine.ftmo.ruleset import age_warnings, load_ruleset


def _annot(kind: str, path: Path, msg: str) -> str:
    # GitHub annotation 消息不允许换行
    return f"::{kind} file={path}::{' | '.join(str(msg).splitlines())}"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = [a for a in argv if not a.startswith("-")]
    strict = "--strict" in argv
    github = "--github" in argv
    root = Path(args[0]) if args else Path("rulesets")

    yamls = sorted(root.glob("*.yaml"))
    if not yamls:
        print(f"✗ {root} 下没有 ruleset YAML", file=sys.stderr)
        return 1

    today = datetime.now(UTC).date()
    errors = warnings = 0
    for path in yamls:
        try:
            rs = load_ruleset(path)
        except Exception as e:  # noqa: BLE001 — CLI 边界，报告后退出
            print(f"✗ {path}: schema 校验失败\n{e}", file=sys.stderr)
            if github:
                print(_annot("error", path, f"schema 校验失败: {e}"))
            errors += 1
            continue
        print(f"✓ {path} — schema 有效（{rs.ruleset_id}，"
              f"verified_on={rs.verified_on}）")
        for w in age_warnings(rs, today):
            if "在未来" in w:
                print(f"  ✗ {w}", file=sys.stderr)
                if github:
                    print(_annot("error", path, w))
                errors += 1
            else:
                print(f"  ⚠ {w}")
                if github:
                    print(_annot("warning", path, w))
                warnings += 1

    if errors:
        return 1
    if strict and warnings:
        print(f"✗ --strict：存在 {warnings} 条时效告警", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
