#!/usr/bin/env python3
"""Ledger 仓库外锚（m5-backlog 第 3 项：CI 已见历史的回滚检测）。

本地 head 文件只防进程内异常——整套 {trials.jsonl, .head} 一起伪造时
本地校验照样通过。外部锚把「上一次 CI 见过的链尾」存到 CI 侧
（actions/cache，仓库文件之外），每次 main push 串行对账：

1. verify_chain()——链本身必须自洽（断链/截断/洗白在此暴露）
2. 有锚时：当前行数 ≥ 锚行数，且**锚位置那一行的 blake3 与锚一致**
   ——历史前缀 append-only；改写/回滚已被 CI 见过的记录必然暴露
3. 对账通过后把锚推进到当前链尾

cache 不是不可删除的信任根；因此锚缺失一律失败，只有带审计记录的显式
``--bootstrap`` 才能重建。它保证“不会静默失忆”，不声称能阻止管理员
主动删除 cache 并批准灾难恢复。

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
    from engine.pipeline.state import (IllegalTransition, check_transition,
                                       verdict_stage_for_transition)

    from engine.pipeline.state import STATUS_NEEDS_COMPLETED_RUN

    cur: dict[str, str] = {}
    completed_since_transition: dict[str, set[str]] = {}
    completed_rows_since_transition: dict[str, set[tuple[str, str, str]]] = {}
    verdicts_since_transition: dict[str, dict[str, dict]] = {}
    unlocked: set[str] = set()
    holdout_used: set[str] = set()
    evidence_seen: set[tuple[str, str, str, str]] = set()
    prereg_hashes: dict[str, str] = {}
    for i, e in enumerate(led.entries(), start=1):
        if e["status"] == "completed":
            completed_since_transition.setdefault(
                e["hypothesis_id"], set()).add(e["stage"])
            completed_rows_since_transition.setdefault(
                e["hypothesis_id"], set()).add(
                    (e["stage"], e["trial_id"], e.get("run_id", "")))
        elif e["status"] == "running" and e["stage"] == "S5":
            h = e["hypothesis_id"]
            if cur.get(h) != "s4" or h not in unlocked:
                raise LedgerError(
                    f"第 {i} 行：{h} 未在 s4 完成单次解锁就启动 S5")
            if h in holdout_used:
                raise LedgerError(
                    f"第 {i} 行：{h} 重复启动 S5——holdout 只能使用一次")
            holdout_used.add(h)
        elif e["status"] == "transition":
            h = e["hypothesis_id"]
            previous = cur.get(h, "backlog")
            try:
                check_transition(previous, e["stage"])
            except IllegalTransition as exc:
                raise LedgerError(f"第 {i} 行：{h} 非法状态迁移——{exc}") from exc
            prereg = e.get("prereg_hash")
            if e["stage"] == "s1":
                if not isinstance(prereg, str) or not prereg:
                    raise LedgerError(
                        f"第 {i} 行：{h} 的 S1 transition 缺 prereg_hash")
                prereg_hashes[h] = prereg
            elif prereg_hashes.get(h) != prereg:
                raise LedgerError(
                    f"第 {i} 行：{h} 的 prereg_hash 与 S1 冻结值不符")
            need = STATUS_NEEDS_COMPLETED_RUN.get(e["stage"])
            is_control_reset = previous == "s5" and e["stage"] == "s3"
            verdict_stage = verdict_stage_for_transition(previous, e["stage"])
            bindings = {}
            if verdict_stage is not None:
                bindings = verdicts_since_transition.get(h, {}).get(
                    verdict_stage) or {}
                if not bindings:
                    raise LedgerError(
                        f"第 {i} 行：{h} 迁移到 {e['stage']} 缺 "
                        f"{verdict_stage} typed verdict")
                if (bindings.get("current_status") != previous
                        or bindings.get("target_status") != e["stage"]
                        or bindings.get("prereg_hash") != prereg):
                    raise LedgerError(
                        f"第 {i} 行：{h} 的 {verdict_stage} verdict "
                        "与当前状态/目标/prereg 不匹配")
                if bindings.get("requires_completed_run") is True:
                    source = (verdict_stage,
                              bindings.get("source_trial_id"),
                              bindings.get("source_run_id"))
                    if source not in completed_rows_since_transition.get(h, set()):
                        raise LedgerError(
                            f"第 {i} 行：{h} 的 {verdict_stage} verdict "
                            "引用的 source completed run 不匹配")
            adversary_reject = (
                previous == "s4" and e["stage"] == "rejected_s5"
                and bindings.get("reason_code") == "adversary_fatal"
                and bindings.get("requires_completed_run") is False)
            if (need and not is_control_reset
                    and not adversary_reject
                    and need not in completed_since_transition.get(h, set())):
                raise LedgerError(
                    f"第 {i} 行：{h} 迁移到 {e['stage']} 缺少当前状态建立后"
                    f"的 {need} completed run")
            cur[h] = e["stage"]
            completed_since_transition[h] = set()
            completed_rows_since_transition[h] = set()
            verdicts_since_transition[h] = {}
        elif e["status"] == "holdout_unlocked":
            h = e["hypothesis_id"]
            if cur.get(h) != "s4":
                raise LedgerError(
                    f"第 {i} 行：{h} 在状态 {cur.get(h, 'backlog')!r}"
                    "解锁 holdout；必须先通过 S4")
            if h in unlocked:
                raise LedgerError(f"第 {i} 行：{h} 重复 holdout 解锁（§8.3）")
            unlocked.add(h)
        elif e["status"] == "evidence":
            # trial_id 形如 evidence:<kind>:<source trial>；完整字符串已包含
            # source trial，故与身份三元组组合即可识别重复证据尝试。
            key = (e["trial_id"], e["hypothesis_id"], e["stage"],
                   e.get("evidence_kind", ""))
            if key in evidence_seen:
                raise LedgerError(
                    f"第 {i} 行：同一 trial/stage/kind 重复登记证据")
            evidence_seen.add(key)
            if e.get("evidence_kind") == "verdict":
                h = e["hypothesis_id"]
                bindings = e.get("evidence_bindings") or {}
                required = {
                    "current_status", "target_status", "prereg_hash",
                    "outcome", "requires_completed_run",
                }
                if missing := required - set(bindings):
                    raise LedgerError(
                        f"第 {i} 行：verdict bindings 缺字段 {sorted(missing)}")
                if bindings.get("current_status") != cur.get(h):
                    raise LedgerError(
                        f"第 {i} 行：verdict current_status 与流水线状态不符")
                if bindings.get("prereg_hash") != prereg_hashes.get(h):
                    raise LedgerError(
                        f"第 {i} 行：verdict prereg_hash 与 S1 冻结值不符")
                if verdict_stage_for_transition(
                        cur.get(h, "backlog"),
                        bindings.get("target_status", "")) != e["stage"]:
                    raise LedgerError(
                        f"第 {i} 行：verdict stage/target_status 不匹配")
                expected = {
                    "pass": f"s{e['stage'][1:]}",
                    "reject": f"rejected_s{e['stage'][1:]}",
                    "inconclusive": "inconclusive",
                    "revise": "s3",
                }.get(bindings.get("outcome"))
                if expected != bindings.get("target_status"):
                    raise LedgerError(
                        f"第 {i} 行：verdict outcome/target_status 不匹配")
                if e["stage"] in ("S2", "S3", "S4", "S6"):
                    if bindings.get("requires_completed_run") is not True:
                        raise LedgerError(
                            f"第 {i} 行：{e['stage']} verdict 未绑定 completed run")
                if (e["stage"] == "S5"
                        and bindings.get("requires_completed_run") is False
                        and (bindings.get("outcome") != "reject"
                             or bindings.get("reason_code")
                             != "adversary_fatal")):
                    raise LedgerError(
                        f"第 {i} 行：S5 无 run verdict 不是 adversary_fatal")
                verdicts_since_transition.setdefault(h, {})[e["stage"]] = bindings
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
    ap.add_argument(
        "--bootstrap", action="store_true",
        help="仅首次初始化时允许锚缺失；常规 CI 禁用，锚缺失必须 fail-closed")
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
        if args.bootstrap:
            _emit("error", "--bootstrap 仅用于锚不存在的首次初始化",
                  args.github)
            return 2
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
        if not args.bootstrap:
            _emit(
                "error",
                "外部锚缺失——拒绝自动重建；cache 被删除/淘汰与首次初始化"
                "不可区分。仅经人工审计后用 --bootstrap 一次性建锚",
                args.github)
            return 1
        _emit("notice", "经显式 --bootstrap 首次建锚", args.github)

    anchor_path.parent.mkdir(parents=True, exist_ok=True)
    anchor_path.write_text(json.dumps({
        "n_entries": len(lines),
        "line_blake3": blake3(lines[-1]).hexdigest() if lines else None,
    }, ensure_ascii=False) + "\n")
    print(f"✓ 锚已推进到第 {len(lines)} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
