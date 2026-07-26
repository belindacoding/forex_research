"""S4 run artifact → DSR / walk-forward 统计证据。

统计量不由 strategy 代码上报，也不接受 evaluator 手填。生产器从不可变
run artifact 重建日收益与逐笔 PnL，使用 S1 冻结的 walk-forward 方案，
并把 family 的试验数从 ledger 读取后生成 ``stage_stats`` 证据。
"""

from __future__ import annotations

import json
from pathlib import Path

import polars as pl

from engine.ledger import TrialLedger
from engine.pipeline.evidence import write_evidence
from engine.pipeline.hypothesis import (preregistration_hash,
                                        preregistered_criteria,
                                        validate_hypothesis)
from engine.pipeline.verdict import (_load_run, run_artifact_hash)
from engine.stats.dsr import (StatsError, deflated_sharpe_ratio,
                              n_trials_from_ledger, sharpe_moments,
                              trials_sr_variance)
from engine.stats.walkforward import (WalkForwardError, assign, make_folds,
                                      walk_forward_efficiency)

STAGE_STATS_VERSION = "stage-stats-1.0.0"
_DAY_MS = 86_400_000


class StageStatisticsError(Exception):
    pass


def _daily_returns(run_dir: Path) -> list[float]:
    try:
        equity = pl.read_parquet(
            Path(run_dir) / "equity.parquet",
            columns=["ts_utc_ms", "balance_micro_usd"])
    except Exception as e:
        raise StageStatisticsError(f"equity.parquet 不可读: {e}") from e
    if equity.height < 2:
        raise StageStatisticsError("equity 行数不足，无法构造日收益")
    ts = equity["ts_utc_ms"]
    if ts.null_count() or not ts.is_sorted():
        raise StageStatisticsError("equity ts 必须非空且单调")
    daily = (equity.with_columns(
                (pl.col("ts_utc_ms") // _DAY_MS).alias("_utc_day"))
             .group_by("_utc_day", maintain_order=True)
             .agg(pl.col("balance_micro_usd").last().alias("balance")))
    balances = [int(x) for x in daily["balance"]]
    out = []
    for before, after in zip(balances, balances[1:]):
        if before <= 0:
            raise StageStatisticsError("日收益分母 balance 必须为正")
        out.append((after - before) / before)
    return out


def _family_srs(*, runs_dir: Path, ledger: TrialLedger,
                hypothesis_id: str) -> tuple[list[float], list[dict]]:
    srs: list[float] = []
    skipped: list[dict] = []
    seen: set[str] = set()
    for row in ledger.entries():
        run_id = row.get("run_id")
        if (row.get("status") != "completed"
                or row.get("hypothesis_id") != hypothesis_id
                or row.get("stage") != "S4"
                or not isinstance(run_id, str) or run_id in seen):
            continue
        seen.add(run_id)
        try:
            run_dir, _, _ = _load_run(
                runs_dir=runs_dir, ledger=ledger,
                hypothesis_id=hypothesis_id, stage="S4",
                trial_id=row["trial_id"], run_id=run_id,
                require_since_state=False)
            srs.append(sharpe_moments(_daily_returns(run_dir))["sr"])
        except Exception as e:
            # 失败/零方差 trial 仍计入 DSR 的 N；只是没有可估 SR，原因进入
            # 证据并使 V[SR] 在样本不足时 fail-closed 为 inconclusive。
            skipped.append({"trial_id": row["trial_id"], "run_id": run_id,
                            "reason": f"{type(e).__name__}: {e}"})
    return srs, skipped


def _walk_forward(*, run_dir: Path, symbol: str, plan: dict) -> dict:
    from engine.clock import load_symbol_clock

    try:
        equity = pl.read_parquet(
            Path(run_dir) / "equity.parquet", columns=["ts_utc_ms"])
        trades = pl.read_parquet(
            Path(run_dir) / "trades.parquet",
            columns=["open_ts_utc_ms", "pnl_micro_usd"])
    except Exception as e:
        raise StageStatisticsError(f"WFE source parquet 不可读: {e}") from e
    if equity.height < 2:
        raise StageStatisticsError("equity 时间范围不足，无法切 walk-forward")
    if trades.height == 0:
        raise StageStatisticsError("S4 无成交，WFE 无法估计")
    start_ms = int(equity["ts_utc_ms"].min())
    end_ms = int(equity["ts_utc_ms"].max()) + 1
    folds = make_folds(
        start_ms=start_ms, end_ms=end_ms, n_folds=plan["folds"],
        scheme=plan["scheme"], max_holding_ms=plan["purge_ms"],
        embargo_trading_days=plan["embargo_trading_days"],
        market_hours=load_symbol_clock(symbol).market_hours)
    is_values: list[float] = []
    oos_values: list[float] = []
    for opened, pnl in trades.iter_rows():
        for fold in folds:
            bucket = assign(fold, int(opened))
            if bucket == "is":
                is_values.append(float(pnl))
            elif bucket == "oos":
                oos_values.append(float(pnl))
    result = walk_forward_efficiency(is_values, oos_values)
    result["folds"] = [
        {"idx": f.idx, "is_start_ms": f.is_start_ms,
         "is_end_ms": f.is_end_ms, "oos_start_ms": f.oos_start_ms,
         "oos_end_ms": f.oos_end_ms, "purge_ms": f.purge_ms}
        for f in folds]
    result["scheme"] = plan["scheme"]
    result["embargo_trading_days"] = plan["embargo_trading_days"]
    return result


def compute_s4_statistics(
        *, repo_root: Path, runs_dir: Path, ledger: TrialLedger,
        hypothesis_id: str, trial_id: str, source_run_id: str) -> dict:
    """重算 S4 统计并登记 ``stage_stats``；不可重复覆盖。"""
    if ledger.pipeline_status(hypothesis_id) != "s3":
        raise StageStatisticsError(
            "S4 statistics 只能在待评估状态 s3 生成")
    hyp_path = Path(repo_root) / "hypotheses" / f"{hypothesis_id}.md"
    hyp = validate_hypothesis(hyp_path, repo_root=repo_root)
    frozen = ledger.preregistration_hash(hypothesis_id)
    if not frozen or preregistration_hash(hyp_path) != frozen:
        raise StageStatisticsError("hypothesis 与 S1 冻结 prereg_hash 不一致")
    criteria = preregistered_criteria(hyp)
    run_dir, _, _ = _load_run(
        runs_dir=runs_dir, ledger=ledger, hypothesis_id=hypothesis_id,
        stage="S4", trial_id=trial_id, run_id=source_run_id)
    try:
        cfg = json.loads((run_dir / "config.yaml").read_text())
        symbol = cfg["symbol"]
    except (OSError, json.JSONDecodeError, KeyError) as e:
        raise StageStatisticsError(f"S4 config 缺 symbol: {e}") from e

    returns = _daily_returns(run_dir)
    family_srs, skipped = _family_srs(
        runs_dir=runs_dir, ledger=ledger, hypothesis_id=hypothesis_id)
    n_trials = n_trials_from_ledger(ledger, hypothesis_id)
    dsr_report = None
    dsr_error = None
    try:
        variance = trials_sr_variance(family_srs)
        dsr_report = deflated_sharpe_ratio(
            returns, n_trials=n_trials, var_trials_sr=variance)
    except StatsError as e:
        dsr_error = str(e)

    wfe_report = None
    wfe_error = None
    try:
        wfe_report = _walk_forward(
            run_dir=run_dir, symbol=symbol,
            plan=criteria["walk_forward"])
    except (StageStatisticsError, WalkForwardError) as e:
        wfe_error = str(e)

    payload = {
        "stage_stats_version": STAGE_STATS_VERSION,
        "source_run_id": source_run_id,
        "source_artifact_hash": run_artifact_hash(run_dir),
        "prereg_hash": frozen,
        "n_trials_family": n_trials,
        "family_srs": family_srs,
        "family_sr_skipped": skipped,
        "dsr": None if dsr_report is None else dsr_report["dsr"],
        "dsr_report": dsr_report,
        "dsr_error": dsr_error,
        "walk_forward_efficiency": (
            None if wfe_report is None else wfe_report["wfe"]),
        "walk_forward_report": wfe_report,
        "walk_forward_error": wfe_error,
    }
    path = write_evidence(
        runs_dir=runs_dir, ledger=ledger, trial_id=trial_id,
        hypothesis_id=hypothesis_id, stage="S4", kind="stage_stats",
        payload=payload)
    return {**payload, "evidence_path": str(path)}
