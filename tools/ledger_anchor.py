#!/usr/bin/env python3
"""Ledger 外部锚（m5-backlog 第 3 项：掉电级/管理员级防篡改）。

本地 head 文件只防进程内异常——整套 {trials.jsonl, .head} 一起伪造时
本地校验照样通过。外部锚把「上一次 CI 见过的链尾」存到 CI 侧
（actions/cache，仓库文件之外），每次 push 对账：

1. verify_chain()——链本身必须自洽（断链/截断/洗白在此暴露）
2. 有锚时：当前行数 ≥ 锚行数，且**锚位置那一行的 blake3 与锚一致**
   ——历史前缀 append-only；改写/回滚已被 CI 见过的记录必然暴露
3. 对账通过后把锚推进到当前链尾

用法：
    ledger_anchor.py --verify-only            # make check：只验链
    ledger_anchor.py --anchor <file> [--github]   # CI：对账 + 推进锚
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from blake3 import blake3                                    # noqa: E402

from engine.ledger import LedgerError, TrialLedger           # noqa: E402


def _emit(kind: str, msg: str, github: bool) -> None:
    print(f"::{kind}::{msg}" if github else f"[{kind}] {msg}")


def _verify_pipeline_rows(led: TrialLedger) -> None:
    """M5 流水线行的整链一致性（record_transition/unlock_holdout 的锁内
    检查只约束正规 API——绕过 API 直接 append 的非法行在这里被 CI 兜底）：
    transition 序列必须逐条合法（不可跳级）；holdout_unlocked 每
    hypothesis 至多一条。"""
    from engine.pipeline.state import IllegalTransition, check_transition

    cur: dict[str, str] = {}
    unlocked: set[str] = set()
    for i, e in enumerate(led.entries(), start=1):
        if e["status"] == "transition":
            h = e["hypothesis_id"]
            try:
                check_transition(cur.get(h, "backlog"), e["stage"])
            except IllegalTransition as exc:
                raise LedgerError(f"第 {i} 行：{h} 非法状态迁移——{exc}") from exc
            cur[h] = e["stage"]
        elif e["status"] == "holdout_unlocked":
            h = e["hypothesis_id"]
            if h in unlocked:
                raise LedgerError(f"第 {i} 行：{h} 重复 holdout 解锁（§8.3）")
            unlocked.add(h)
    if cur or unlocked:
        print(f"✓ 流水线行一致（{len(cur)} 个 hypothesis，"
              f"{len(unlocked)} 次 holdout 解锁）")


def _lines(path: Path) -> list[bytes]:
    if not path.exists():
        return []
    return [ln for ln in path.read_bytes().splitlines() if ln.strip()]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ledger", default=str(REPO / "ledger" / "trials.jsonl"))
    ap.add_argument("--anchor", help="锚文件路径（CI cache 内）")
    ap.add_argument("--verify-only", action="store_true")
    ap.add_argument("--github", action="store_true")
    args = ap.parse_args()

    led = TrialLedger(Path(args.ledger))
    try:
        n = led.verify_chain()
    except LedgerError as e:
        _emit("error", f"ledger 哈希链校验失败: {e}", args.github)
        return 1
    print(f"✓ ledger 哈希链自洽（{n} 条）")
    try:
        _verify_pipeline_rows(led)
    except LedgerError as e:
        _emit("error", f"ledger 流水线行校验失败: {e}", args.github)
        return 1
    if args.verify_only:
        return 0
    if not args.anchor:
        _emit("error", "非 --verify-only 模式必须给 --anchor", args.github)
        return 2

    lines = _lines(Path(args.ledger))
    anchor_path = Path(args.anchor)
    if anchor_path.exists():
        anchor = json.loads(anchor_path.read_text())
        a_n, a_hash = anchor["n_entries"], anchor["line_blake3"]
        if len(lines) < a_n:
            _emit("error",
                  f"ledger 行数 {len(lines)} < 外部锚 {a_n}——链被截断/回滚"
                  "（本地与 CI 锚不一致，铁律 4）", args.github)
            return 1
        if a_n > 0 and blake3(lines[a_n - 1]).hexdigest() != a_hash:
            _emit("error",
                  f"ledger 第 {a_n} 行与外部锚不一致——已被 CI 见证的历史"
                  "被改写（本地与 CI 锚不一致，铁律 4）", args.github)
            return 1
        print(f"✓ 外部锚对账通过（锚于第 {a_n} 行，现 {len(lines)} 行）")
    else:
        _emit("notice", "外部锚不存在——首次建锚", args.github)

    anchor_path.parent.mkdir(parents=True, exist_ok=True)
    anchor_path.write_text(json.dumps({
        "n_entries": len(lines),
        "line_blake3": blake3(lines[-1]).hexdigest() if lines else None,
    }, ensure_ascii=False) + "\n")
    print(f"✓ 锚已推进到第 {len(lines)} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
