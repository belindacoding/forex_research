"""crucible CLI——run / replay --verify 的生产入口（PROJECT_SPEC.md §7.5/§12）。

用法（仓库根目录）：
    uv run python -m engine.cli run --config cfg.json --trial-id T-x \\
        --hypothesis-id H-001 --stage S3 --partitions curated/ticks/... [...]
    uv run python -m engine.cli replay <run_id> --verify

回测只应经此入口（或等价的 run_backtest 调用）发起：闸门（ledger 登记
消费、dirty-tree 拒绝）、由 config 构造引擎、manifest 绑定数据、产物
完备性与原子提交都在链路内，不可拆。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from engine.backtest.run import (
    RunConfig,
    RunRejected,
    _build_engine,
    _load_ticks_bound,
    _metrics_dict,
    canonical_json_bytes,
    replay_verify,
    resolve_factory,
    run_backtest,
)
from engine.ledger import TrialLedger

def _repo_root() -> Path:
    """CRUCIBLE_REPO_ROOT 仅供测试注入 tmp 仓库布局；生产不设置。"""
    return Path(os.environ.get("CRUCIBLE_REPO_ROOT",
                               Path(__file__).resolve().parents[1]))


def _cmd_run(args) -> int:
    cfg = RunConfig(**json.loads(Path(args.config).read_text()))
    ledger = TrialLedger(_repo_root() / "ledger" / "trials.jsonl")
    run_id = run_backtest(
        repo_root=_repo_root(), runs_dir=_repo_root() / "runs", ledger=ledger,
        trial_id=args.trial_id, hypothesis_id=args.hypothesis_id,
        stage=args.stage, config=cfg, partitions=args.partitions,
        seeds=json.loads(args.seeds))
    print(run_id)                     # 只输出 run_id（CLAUDE.md 报告纪律）
    return 0


def _cmd_replay(args) -> int:
    if not args.verify:
        print("目前只支持 --verify（§7.5 复现验证）", file=sys.stderr)
        return 2
    runs_dir = _repo_root() / "runs"
    run_dir = runs_dir / args.run_id
    meta = json.loads((run_dir / "meta.json").read_text())
    cfg = RunConfig(**json.loads((run_dir / "config.yaml").read_text()))

    def rerun(tmp: Path) -> None:
        import copy
        from engine.backtest.artifacts import write_artifacts
        from engine.backtest.run import apply_seeds
        # 重跑前按原 seeds 重新施种（施加时点早于策略构造）——否则
        # 构造期消耗随机数的策略必然 replay 失败（Codex 五审 2026-07-25）
        apply_seeds(meta["seeds"], meta["run_id"])
        engine = _build_engine(_repo_root(), cfg)
        ticks, _ = _load_ticks_bound(_repo_root(), meta["partitions_read"])
        strategy = resolve_factory(cfg.strategy_name, repo_root=_repo_root())(
            copy.deepcopy(cfg.strategy_params))
        result = engine.run(ticks, strategy)
        write_artifacts(result, tmp)
        (tmp / "config.yaml").write_bytes(
            canonical_json_bytes(cfg.canonical()) + b"\n")
        (tmp / "metrics.json").write_bytes(
            canonical_json_bytes(_metrics_dict(result)) + b"\n")

    ledger = TrialLedger(_repo_root() / "ledger" / "trials.jsonl")
    report = replay_verify(runs_dir, args.run_id, rerun, ledger=ledger)
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0 if report["identical"] else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="crucible")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="经全套闸门发起回测，输出 run_id")
    r.add_argument("--config", required=True, help="RunConfig JSON 文件")
    r.add_argument("--trial-id", required=True)
    r.add_argument("--hypothesis-id", required=True)
    r.add_argument("--stage", required=True)
    r.add_argument("--partitions", nargs="+", required=True,
                   help="manifest 登记的分区键（相对 data/）")
    r.add_argument("--seeds", default="{}")
    r.set_defaults(fn=_cmd_run)

    p = sub.add_parser("replay", help="复现验证：重跑并逐文件比对哈希")
    p.add_argument("run_id")
    p.add_argument("--verify", action="store_true")
    p.set_defaults(fn=_cmd_replay)

    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except RunRejected as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
