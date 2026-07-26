"""S4 stage_stats 必须从 run artifacts/ledger 重算，不接受手填 DSR/WFE。"""

import subprocess
from pathlib import Path

import polars as pl

from engine.backtest.artifacts import (_ACCT_SCHEMA, _DEC_SCHEMA, _EQ_SCHEMA,
                                       _TRD_SCHEMA)
from engine.backtest.run import (canonical_json_bytes, config_hash, start_run)
from engine.data.store import write_parquet_deterministic
from engine.ledger import TrialLedger
from engine.pipeline.statistics import compute_s4_statistics
from engine.pipeline.transitions import transition
from helpers_m5 import (expected_run_id, git_repo, head_sha,
                        seed_paranoid_evidence)
from test_pipeline_verdict import _filled_hypothesis

REPO = Path(__file__).resolve().parents[1]
DAY = 86_400_000


def _commit(repo: Path, *paths: str) -> None:
    subprocess.run(["git", "add", *paths], cwd=repo, check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-qm", "stats-fixture"], cwd=repo,
                   check=True, capture_output=True)


def _write_s4_artifacts(ctx, variant: int) -> None:
    start = 1_700_000_000_000 // DAY * DAY
    timestamps = [start + i * DAY for i in range(181)]
    changes = [
        (120 + variant * 20) if i % 5 in (0, 1, 2) else (-60 - variant * 5)
        for i in range(180)]
    balances = [100_000_000_000]
    for change in changes:
        balances.append(balances[-1] + change * 1_000_000)
    equity = pl.DataFrame(
        {"ts_utc_ms": timestamps,
         "balance_micro_usd": balances,
         "equity_micro_usd": balances},
        schema=_EQ_SCHEMA)
    account = pl.DataFrame(
        {"ts_utc_ms": timestamps,
         "balance_micro_usd": balances,
         "equity_micro_usd": balances,
         "open_fill_count": [0] * len(timestamps),
         "open_position_count": [0] * len(timestamps)},
        schema=_ACCT_SCHEMA)
    trades = []
    for i in range(6, 176, 6):
        pnl = (150 + variant * 15) * 1_000_000 if i % 4 else 40 * 1_000_000
        trades.append({
            "open_ts_utc_ms": timestamps[i],
            "close_ts_utc_ms": timestamps[i] + 3_600_000,
            "tag": "stats", "direction": 1, "volume_steps": 1,
            "open_price_ticks": 200_000, "close_price_ticks": 200_100,
            "sl_price_ticks": 199_900, "tp_price_ticks": 200_200,
            "commission_micro_usd": 0, "swap_micro_usd": 0,
            "pnl_micro_usd": pnl,
        })
    decisions = pl.DataFrame(schema=_DEC_SCHEMA)
    trade_df = pl.DataFrame(trades, schema=_TRD_SCHEMA)
    for name, frame in (
            ("decisions.parquet", decisions),
            ("trades.parquet", trade_df),
            ("equity.parquet", equity),
            ("account_events.parquet", account)):
        write_parquet_deterministic(frame, ctx.path(name))
    ctx.path("metrics.json").write_bytes(canonical_json_bytes({
        "n_bars": 180, "n_decisions": 0, "n_trades": len(trades),
    }) + b"\n")


def _complete_s4(repo: Path, led: TrialLedger, trial: str,
                 variant: int) -> str:
    cfg = {"symbol": "XAUUSD", "variant": variant}
    led.append({"trial_id": trial, "hypothesis_id": "H-902", "stage": "S4",
                "config_hash": config_hash(cfg), "status": "registered"})
    seed_paranoid_evidence(
        led, repo / "runs", trial, "H-902", head_sha(repo),
        config_hash(cfg), data_manifest_hash="dm",
        partitions_read=["p1"],
        run_seed_key=expected_run_id(repo, cfg, "dm", ["p1"], "S4"))
    ctx = start_run(
        repo_root=repo, runs_dir=repo / "runs", ledger=led,
        trial_id=trial, hypothesis_id="H-902", stage="S4", config=cfg,
        data_manifest_hash="dm", partitions_read=["p1"], seeds={})
    with ctx:
        _write_s4_artifacts(ctx, variant)
    return ctx.run_id


def test_stage_stats_recomputed_and_bound_to_source(tmp_path):
    repo = git_repo(tmp_path)
    (repo / "symbols").mkdir()
    (repo / "symbols" / "XAUUSD.yaml").write_bytes(
        (REPO / "symbols" / "XAUUSD.yaml").read_bytes())
    (repo / "hypotheses").mkdir()
    (repo / "hypotheses" / "H-902.md").write_text(
        _filled_hypothesis("H-902"))
    _commit(repo, "symbols", "hypotheses")
    led = TrialLedger(repo / "ledger" / "trials.jsonl")
    transition(repo_root=repo, ledger=led,
               hypothesis_id="H-902", to_status="s1")
    _commit(repo, "hypotheses/H-902.md")
    # 前序 S2/S3 在本测试不是对象；播种当前合法运行面，同时保留 S1
    # prereg_hash 供 statistics 绑定。
    led.append({"trial_id": "pipeline:H-902", "hypothesis_id": "H-902",
                "stage": "s3", "config_hash": "-", "status": "transition",
                "prereg_hash": led.preregistration_hash("H-902")})

    _complete_s4(repo, led, "T-S4-a", 0)
    source = _complete_s4(repo, led, "T-S4-b", 1)
    report = compute_s4_statistics(
        repo_root=repo, runs_dir=repo / "runs", ledger=led,
        hypothesis_id="H-902", trial_id="T-S4-b",
        source_run_id=source)
    assert report["source_run_id"] == source
    assert report["n_trials_family"] == 2
    assert report["dsr"] is not None
    assert report["walk_forward_efficiency"] is not None
    assert report["source_artifact_hash"]
