"""crucible CLI——假设流水线的生产入口（PROJECT_SPEC.md §7.5/§12/§10 M5）。

用法（仓库根目录）：
    uv run python -m engine.cli register --trial-id T-x --hypothesis-id H-001 \\
        --stage S3 --config cfg.json
    uv run python -m engine.cli run --config cfg.json --trial-id T-x \\
        --hypothesis-id H-001 --stage S3 --partitions curated/ticks/... [...]
    uv run python -m engine.cli screen --config scfg.json --trial-id T-x \\
        --hypothesis-id H-009 --partitions ...
    uv run python -m engine.cli vector-screen --config scfg.json ... （S3 前置证据）
    uv run python -m engine.cli paranoid --config cfg.json ...      （S4 前置证据）
    uv run python -m engine.cli stage H-001 --to s1                 （状态迁移）
    uv run python -m engine.cli unlock-holdout H-001                （§8.3，仅一次）
    uv run python -m engine.cli adversary --trial-id ... --source-run-id ...
    uv run python -m engine.cli evaluate --stage S2 --trial-id ... --source-run-id ...
    uv run python -m engine.cli stage-stats --trial-id ... --source-run-id ...
    uv run python -m engine.cli challenge --config ... --trial-id ...
    uv run python -m engine.cli hypothesis new|validate ...
    uv run python -m engine.cli ledger-report H-001
    uv run python -m engine.cli replay <run_id> --verify

回测只应经此入口（runner → run 协议）发起：状态机闸门、阶段前置证据、
ledger 登记消费、dirty-tree 拒绝、manifest 绑定数据、产物完备性与原子
提交都在链路内，不可拆。S4 自动前置 paranoid（子进程隔离）。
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
    _load_macro_bound,
    _load_ticks_bound,
    _metrics_dict,
    canonical_json_bytes,
    config_hash,
    replay_verify,
    resolve_factory,
)
from engine.ledger import LedgerError, TrialLedger

def _repo_root() -> Path:
    """CRUCIBLE_REPO_ROOT 仅供测试注入 tmp 仓库布局；生产不设置。"""
    return Path(os.environ.get("CRUCIBLE_REPO_ROOT",
                               Path(__file__).resolve().parents[1]))


def _ledger() -> TrialLedger:
    return TrialLedger(_repo_root() / "ledger" / "trials.jsonl")


def _cmd_register(args) -> int:
    """trial 登记（铁律 4：包括中途放弃的尝试）。config 用与 run 相同的
    JSON——config_hash 由引擎计算，不接受口头哈希。"""
    raw = json.loads(Path(args.config).read_text())
    if args.stage == "S2":
        cfg = _screen_cfg(raw)
    elif args.stage == "S6":
        cfg = _challenge_cfg(raw)
    else:
        cfg = RunConfig(**raw)
    entry = _ledger().append({
        "trial_id": args.trial_id, "hypothesis_id": args.hypothesis_id,
        "stage": args.stage, "config_hash": config_hash(cfg.canonical()),
        "status": "registered"})
    print(entry["config_hash"])
    return 0


def _screen_cfg(raw: dict):
    from engine.pipeline.screen import ScreenConfig
    return ScreenConfig(**raw)


def _challenge_cfg(raw: dict):
    """S6 用户配置可省略 source_artifact_hash；register/challenge 都从
    当前不可变 source run 推导，同一文件内容变化会令 config_hash 改变并
    在消费登记时 fail-closed。run artifact 快照仍包含派生后的完整哈希。"""
    from engine.pipeline.challenge import ChallengeRunConfig
    from engine.pipeline.verdict import run_artifact_hash
    normalized = dict(raw)
    if "source_artifact_hash" not in normalized:
        source = normalized.get("source_run_id")
        if not isinstance(source, str):
            raise ValueError(
                "S6 config 必须给 source_run_id 才能推导 source hash")
        normalized["source_artifact_hash"] = run_artifact_hash(
            _repo_root() / "runs" / source)
    return ChallengeRunConfig(**normalized)


def _cmd_run(args) -> int:
    from engine.pipeline.runner import run_stage
    cfg = RunConfig(**json.loads(Path(args.config).read_text()))
    run_id = run_stage(
        repo_root=_repo_root(), runs_dir=_repo_root() / "runs",
        ledger=_ledger(), trial_id=args.trial_id,
        hypothesis_id=args.hypothesis_id, stage=args.stage, config=cfg,
        partitions=args.partitions, seeds=json.loads(args.seeds))
    print(run_id)                     # 只输出 run_id（CLAUDE.md 报告纪律）
    return 0


def _cmd_screen(args) -> int:
    from engine.pipeline.screen import run_screen
    cfg = _screen_cfg(json.loads(Path(args.config).read_text()))
    run_id = run_screen(
        repo_root=_repo_root(), runs_dir=_repo_root() / "runs",
        ledger=_ledger(), trial_id=args.trial_id,
        hypothesis_id=args.hypothesis_id, config=cfg,
        partitions=args.partitions, seeds=json.loads(args.seeds))
    print(run_id)
    return 0


def _cmd_vector_screen(args) -> int:
    from engine.pipeline.screen import run_vector_screen
    cfg = _screen_cfg(json.loads(Path(args.config).read_text()))
    payload = run_vector_screen(
        repo_root=_repo_root(), runs_dir=_repo_root() / "runs",
        ledger=_ledger(), trial_id=args.trial_id,
        hypothesis_id=args.hypothesis_id, config=cfg,
        partitions=args.partitions,
        spread_ticks_pessimistic=args.spread_ticks,
        cost_ticks_roundturn=args.cost_ticks,
        holding_cost_ticks_per_bar=args.holding_cost_ticks,
        max_hold_bars=args.max_hold_bars)
    print(json.dumps({"n_signals": payload["n_signals"],
                      "net_expectation_positive":
                          payload["net_expectation_positive"]},
                     ensure_ascii=False))
    return 0


def _cmd_paranoid(args) -> int:
    from engine.pipeline.runner import run_paranoid_and_record
    cfg = RunConfig(**json.loads(Path(args.config).read_text()))
    report = run_paranoid_and_record(
        repo_root=_repo_root(), runs_dir=_repo_root() / "runs",
        ledger=_ledger(), trial_id=args.trial_id,
        hypothesis_id=args.hypothesis_id, cfg=cfg,
        partitions=args.partitions, seeds=json.loads(args.seeds))
    print(json.dumps({"passed": report["passed"],
                      "n_probes": report["n_probes"],
                      "deterministic": report["deterministic"]},
                     ensure_ascii=False))
    return 0 if report["passed"] else 1


def _cmd_stage(args) -> int:
    from engine.pipeline.transitions import sync_status_mirror, transition
    if args.sync:
        status = sync_status_mirror(repo_root=_repo_root(), ledger=_ledger(),
                                    hypothesis_id=args.hypothesis_id)
        print(status)
        return 0
    row = transition(repo_root=_repo_root(), ledger=_ledger(),
                     hypothesis_id=args.hypothesis_id, to_status=args.to)
    print(f"{args.hypothesis_id} → {row['stage']}")
    return 0


def _cmd_unlock_holdout(args) -> int:
    row = _ledger().unlock_holdout(args.hypothesis_id)
    print(f"{args.hypothesis_id} holdout 已解锁（仅此一次）: {row['ts']}")
    return 0


def _cmd_adversary(args) -> int:
    from engine.pipeline.verdict import record_adversary_report
    report = json.loads(Path(args.report).read_text())
    path = record_adversary_report(
        runs_dir=_repo_root() / "runs", ledger=_ledger(),
        hypothesis_id=args.hypothesis_id, trial_id=args.trial_id,
        source_run_id=args.source_run_id, report=report)
    print(str(path))
    return 0


def _cmd_evaluate(args) -> int:
    from engine.pipeline.verdict import evaluate_stage
    verdict = evaluate_stage(
        repo_root=_repo_root(), runs_dir=_repo_root() / "runs",
        ledger=_ledger(), hypothesis_id=args.hypothesis_id,
        stage=args.stage, trial_id=args.trial_id,
        source_run_id=args.source_run_id)
    print(json.dumps({
        "evidence_path": verdict["evidence_path"],
        "target_status": verdict["target_status"],
    }, ensure_ascii=False))
    return 0


def _cmd_stage_stats(args) -> int:
    from engine.pipeline.statistics import compute_s4_statistics
    report = compute_s4_statistics(
        repo_root=_repo_root(), runs_dir=_repo_root() / "runs",
        ledger=_ledger(), hypothesis_id=args.hypothesis_id,
        trial_id=args.trial_id, source_run_id=args.source_run_id)
    print(report["evidence_path"])
    return 0


def _cmd_challenge(args) -> int:
    from engine.pipeline.challenge import run_challenge
    cfg = _challenge_cfg(json.loads(Path(args.config).read_text()))
    run_id = run_challenge(
        repo_root=_repo_root(), runs_dir=_repo_root() / "runs",
        ledger=_ledger(), hypothesis_id=args.hypothesis_id,
        trial_id=args.trial_id, config=cfg)
    print(run_id)
    return 0


def _cmd_hypothesis(args) -> int:
    from engine.pipeline.hypothesis import render_template, validate_hypothesis
    if args.action == "new":
        if not args.kind or not args.id or not args.symbol:
            print("hypothesis new 需要 --kind --id --symbol", file=sys.stderr)
            return 2
        out = _repo_root() / "hypotheses" / f"{args.id}.md"
        if out.exists():
            print(f"✗ {out} 已存在", file=sys.stderr)
            return 1
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(render_template(args.kind, args.id, args.symbol),
                       encoding="utf-8")
        print(str(out))
        return 0
    # validate
    path = (Path(args.path) if args.path
            else _repo_root() / "hypotheses" / f"{args.id}.md")
    validate_hypothesis(path, repo_root=_repo_root())
    print(f"✓ {path} 通过 schema 校验")
    return 0


def _cmd_ledger_report(args) -> int:
    """family 试验总数（DSR 的 N，§7.6）与状态概览。"""
    led = _ledger()
    led.verify_chain()
    n = led.count_family(args.hypothesis_id)
    status = led.pipeline_status(args.hypothesis_id)
    runs = [e for e in led.entries()
            if e["hypothesis_id"] == args.hypothesis_id
            and e["status"] == "completed"]
    print(json.dumps({
        "hypothesis_id": args.hypothesis_id,
        "n_trials_family": n,                     # DSR 的 N（含失败/放弃）
        "pipeline_status": status or "backlog",
        "holdout_unlocked": led.has_holdout_unlock(args.hypothesis_id),
        "completed_runs": [{"stage": e["stage"], "run_id": e.get("run_id")}
                           for e in runs]}, ensure_ascii=False, indent=1))
    return 0


def _cmd_replay(args) -> int:
    if not args.verify:
        print("目前只支持 --verify（§7.5 复现验证）", file=sys.stderr)
        return 2
    runs_dir = _repo_root() / "runs"
    run_dir = runs_dir / args.run_id
    meta = json.loads((run_dir / "meta.json").read_text())
    raw_cfg = json.loads((run_dir / "config.yaml").read_text())

    def rerun_backtest(tmp: Path) -> None:
        import copy
        from engine.backtest.artifacts import write_artifacts
        from engine.backtest.run import apply_seeds
        cfg = RunConfig(**raw_cfg)
        # 重跑前按原 seeds 重新施种（施加时点早于策略构造）——否则
        # 构造期消耗随机数的策略必然 replay 失败（Codex 五审 2026-07-25）
        apply_seeds(meta["seeds"], meta["run_id"])
        engine = _build_engine(_repo_root(), cfg)
        # partitions_read 含宏观分区（cfg.features 的值）；tick 分区 =
        # 差集（宏观由 _build_engine 按 cfg.features 自行绑定加载）
        tick_parts = [p for p in meta["partitions_read"]
                      if p not in set(cfg.features.values())]
        ticks, _ = _load_ticks_bound(_repo_root(), tick_parts)
        strategy = resolve_factory(cfg.strategy_name, repo_root=_repo_root())(
            copy.deepcopy(cfg.strategy_params))
        result = engine.run(ticks, strategy)
        write_artifacts(result, tmp)
        (tmp / "config.yaml").write_bytes(
            canonical_json_bytes(cfg.canonical()) + b"\n")
        (tmp / "metrics.json").write_bytes(
            canonical_json_bytes(_metrics_dict(result)) + b"\n")

    def rerun_screen(tmp: Path) -> None:
        import copy
        from engine.backtest.run import apply_seeds
        from engine.data.store import write_parquet_deterministic
        from engine.pipeline.screen import SCREEN_VERSION, ScreenContext
        cfg = _screen_cfg(raw_cfg)
        apply_seeds(meta["seeds"], meta["run_id"])
        macro_frames, _ = _load_macro_bound(_repo_root(), cfg.features)
        tick_parts = [p for p in meta["partitions_read"]
                      if p not in set(cfg.features.values())]
        fn = resolve_factory(cfg.screen_name, repo_root=_repo_root())
        sctx = ScreenContext(symbol=cfg.symbol, timeframe_ms=cfg.timeframe_ms,
                             partitions=tick_parts, _repo_root=_repo_root(),
                             macro=macro_frames)
        table, metrics = fn(sctx, copy.deepcopy(cfg.screen_params))
        write_parquet_deterministic(table, tmp / "screen.parquet")
        (tmp / "config.yaml").write_bytes(
            canonical_json_bytes(cfg.canonical()) + b"\n")
        (tmp / "metrics.json").write_bytes(canonical_json_bytes(
            {**metrics, "n_rows": table.height,
             "screen_version": SCREEN_VERSION}) + b"\n")

    def rerun_challenge(tmp: Path) -> None:
        from engine.pipeline.challenge import (ChallengeRunConfig,
                                               write_challenge_artifacts)
        cfg = ChallengeRunConfig(**raw_cfg)
        write_challenge_artifacts(
            repo_root=_repo_root(), runs_dir=runs_dir,
            config=cfg, out_dir=tmp)

    rerun = (rerun_screen if meta["stage"] == "S2"
             else rerun_challenge if meta["stage"] == "S6"
             else rerun_backtest)
    ledger = TrialLedger(_repo_root() / "ledger" / "trials.jsonl")
    report = replay_verify(runs_dir, args.run_id, rerun, ledger=ledger)
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0 if report["identical"] else 1


def _add_trial_args(p, with_stage: bool = False) -> None:
    p.add_argument("--config", required=True, help="config JSON 文件")
    p.add_argument("--trial-id", required=True)
    p.add_argument("--hypothesis-id", required=True)
    if with_stage:
        p.add_argument("--stage", required=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="crucible")
    sub = ap.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("register", help="trial 登记（铁律 4）")
    _add_trial_args(g, with_stage=True)
    g.set_defaults(fn=_cmd_register)

    r = sub.add_parser("run", help="统一 runner：闸门 + S4 自动 paranoid，输出 run_id")
    _add_trial_args(r, with_stage=True)
    r.add_argument("--partitions", nargs="+", required=True,
                   help="manifest 登记的分区键（相对 data/）")
    r.add_argument("--seeds", default="{}")
    r.set_defaults(fn=_cmd_run)

    s = sub.add_parser("screen", help="S2 条件分布分析 run（三件套产物）")
    _add_trial_args(s)
    s.add_argument("--partitions", nargs="+", required=True)
    s.add_argument("--seeds", default="{}")
    s.set_defaults(fn=_cmd_screen)

    v = sub.add_parser("vector-screen", help="S3 前置：向量化悲观筛选证据")
    _add_trial_args(v)
    v.add_argument("--partitions", nargs="+", required=True)
    v.add_argument("--spread-ticks", type=int, required=True,
                   help="点差悲观上界（tick）")
    v.add_argument("--cost-ticks", type=int, required=True,
                   help="往返成本上界（tick，可用 roundturn_cost_ticks 换算）")
    v.add_argument("--holding-cost-ticks", type=float, required=True,
                   help="每 bar 持有成本上界（tick）")
    v.add_argument("--max-hold-bars", type=int, required=True)
    v.set_defaults(fn=_cmd_vector_screen)

    q = sub.add_parser("paranoid", help="S4 前置：子进程隔离 paranoid 证据")
    _add_trial_args(q)
    q.add_argument("--partitions", nargs="+", required=True)
    q.add_argument("--seeds", default="{}")
    q.set_defaults(fn=_cmd_paranoid)

    t = sub.add_parser("stage", help="状态迁移（权威在 ledger，文件是镜像）")
    t.add_argument("hypothesis_id")
    t.add_argument("--to", help="目标状态（s1/s2/…/rejected_s2/…）")
    t.add_argument("--sync", action="store_true",
                   help="把文件镜像同步到 ledger 权威状态")
    t.set_defaults(fn=_cmd_stage)

    u = sub.add_parser("unlock-holdout", help="§8.3 holdout 解锁（每假设仅一次）")
    u.add_argument("hypothesis_id")
    u.set_defaults(fn=_cmd_unlock_holdout)

    a = sub.add_parser(
        "adversary", help="登记绑定当前 S4 run 的结构化 adversary 报告")
    a.add_argument("--hypothesis-id", required=True)
    a.add_argument("--trial-id", required=True,
                   help="已登记、待执行的 S5 trial")
    a.add_argument("--source-run-id", required=True,
                   help="当前 s4 状态的支撑 run")
    a.add_argument("--report", required=True,
                   help="JSON：fatal_objection(bool), findings(list[str])")
    a.set_defaults(fn=_cmd_adversary)

    ev = sub.add_parser(
        "evaluate", help="从已完成产物计算并登记 typed verdict")
    ev.add_argument("--hypothesis-id", required=True)
    ev.add_argument("--stage", required=True,
                    choices=["S2", "S3", "S4", "S5", "S6"])
    ev.add_argument("--trial-id", required=True)
    ev.add_argument("--source-run-id",
                    help="S2-S5 source run；S6 从 challenge 证据读取")
    ev.set_defaults(fn=_cmd_evaluate)

    st = sub.add_parser(
        "stage-stats", help="从 S4 run artifact 重算并登记 DSR/WFE")
    st.add_argument("--hypothesis-id", required=True)
    st.add_argument("--trial-id", required=True)
    st.add_argument("--source-run-id", required=True)
    st.set_defaults(fn=_cmd_stage_stats)

    ch = sub.add_parser(
        "challenge", help="S6：对当前 S5 source run 执行路径级 FTMO MC")
    _add_trial_args(ch)
    ch.set_defaults(fn=_cmd_challenge)

    h = sub.add_parser("hypothesis", help="hypothesis 模板/校验")
    h.add_argument("action", choices=["new", "validate"])
    h.add_argument("--kind")
    h.add_argument("--id")
    h.add_argument("--symbol")
    h.add_argument("--path")
    h.set_defaults(fn=_cmd_hypothesis)

    lr = sub.add_parser("ledger-report", help="family 试验总数与状态概览")
    lr.add_argument("hypothesis_id")
    lr.set_defaults(fn=_cmd_ledger_report)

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
    except LedgerError as e:
        print(f"✗ ledger: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        from engine.pipeline.evidence import EvidenceError
        from engine.pipeline.hypothesis import HypothesisError
        from engine.pipeline.state import IllegalTransition
        from engine.pipeline.statistics import StageStatisticsError
        from engine.pipeline.transitions import TransitionError
        from engine.pipeline.verdict import VerdictError
        if isinstance(e, (EvidenceError, HypothesisError, IllegalTransition,
                          StageStatisticsError, TransitionError, VerdictError)):
            print(f"✗ {e}", file=sys.stderr)
            return 1
        raise


if __name__ == "__main__":
    raise SystemExit(main())
