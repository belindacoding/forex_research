"""S6 challenge artifact：source/hash/ruleset/config 全绑定且可复算。"""

import json
import subprocess
from pathlib import Path

import polars as pl
import pytest
from pydantic import ValidationError

from engine.ftmo import MonteCarloConfig
from engine.backtest.artifacts import (_DEC_SCHEMA, _EQ_SCHEMA, _TRD_SCHEMA)
from engine.backtest.run import (canonical_json_bytes, config_hash,
                                 replay_verify, start_run)
from engine.data.store import write_parquet_deterministic
from engine.ledger import TrialLedger
from engine.pipeline.challenge import (ChallengeRunConfig,
                                       run_challenge,
                                       write_challenge_artifacts)
from engine.pipeline.transitions import transition
from engine.pipeline.verdict import evaluate_stage, run_artifact_hash
from helpers_m5 import git_repo, seed_adversary_evidence, seed_status
from test_pipeline_verdict import _filled_hypothesis
from test_ftmo_montecarlo import WIN_DAY, _hist_path

REPO = Path(__file__).resolve().parents[1]


def _source(tmp_path: Path) -> tuple[Path, str]:
    source = tmp_path / "runs" / "s5-source"
    source.mkdir(parents=True)
    account = _hist_path([WIN_DAY] * 10)
    account.write_parquet(source / "account_events.parquet")
    pl.DataFrame({
        "open_ts_utc_ms": account["ts_utc_ms"][1:11],
        "pnl_micro_usd": [3_000_000_000] * 10,
    }).write_parquet(source / "trades.parquet")
    (source / "meta.json").write_text(json.dumps({
        "run_id": "s5-source", "stage": "S5",
    }))
    (source / "config.yaml").write_text(json.dumps({
        "symbol": "XAUUSD", "usd_per_r": 500.0, "balance_usd": 100_000.0,
    }))
    return source, run_artifact_hash(source)


def _config(source_hash: str) -> ChallengeRunConfig:
    return ChallengeRunConfig(
        source_run_id="s5-source",
        source_artifact_hash=source_hash,
        ruleset_path="rulesets/ftmo_challenge_2026_two_step_standard.yaml",
        monte_carlo=MonteCarloConfig(
            n_paths=10, horizon_days=6, block_len_mean_days=2.0, seed=7))


def test_challenge_artifacts_bind_source_and_emit_risk_frequency(tmp_path):
    _, source_hash = _source(tmp_path)
    out = tmp_path / "out"
    result = write_challenge_artifacts(
        repo_root=REPO, runs_dir=tmp_path / "runs",
        config=_config(source_hash), out_dir=out)
    assert result["metrics"]["source_artifact_hash"] == source_hash
    assert result["metrics"]["joint_pass_rate"] == 1.0
    risk = result["metrics"]["risk_frequency_config"]
    assert risk["risk_fraction_of_initial_balance"] == 0.005
    assert (out / "challenge.json").is_file()
    assert (out / "metrics.json").is_file()


def test_challenge_rejects_source_tamper_and_path_escape(tmp_path):
    source, source_hash = _source(tmp_path)
    (source / "meta.json").write_text('{"run_id":"changed","stage":"S5"}')
    with pytest.raises(Exception, match="source_artifact_hash"):
        write_challenge_artifacts(
            repo_root=REPO, runs_dir=tmp_path / "runs",
            config=_config(source_hash), out_dir=tmp_path / "out")
    with pytest.raises(ValidationError, match="ruleset_path"):
        ChallengeRunConfig(
            source_run_id="s5-source", source_artifact_hash=source_hash,
            ruleset_path="../outside.yaml",
            monte_carlo=MonteCarloConfig(
                n_paths=1, horizon_days=1,
                block_len_mean_days=1.0, seed=1))


def test_run_challenge_uses_common_atomic_run_protocol(tmp_path):
    repo = git_repo(tmp_path)
    (repo / "rulesets").mkdir()
    rule_name = "ftmo_challenge_2026_two_step_standard.yaml"
    (repo / "rulesets" / rule_name).write_bytes(
        (REPO / "rulesets" / rule_name).read_bytes())
    (repo / "symbols").mkdir()
    (repo / "symbols" / "XAUUSD.yaml").write_bytes(
        (REPO / "symbols" / "XAUUSD.yaml").read_bytes())
    (repo / "hypotheses").mkdir()
    (repo / "hypotheses" / "H-990.md").write_text(
        _filled_hypothesis("H-990"))
    subprocess.run(["git", "add", "rulesets", "symbols", "hypotheses"],
                   cwd=repo, check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-qm", "ruleset"], cwd=repo, check=True,
                   capture_output=True)

    led = TrialLedger(repo / "ledger" / "trials.jsonl")
    transition(repo_root=repo, ledger=led,
               hypothesis_id="H-990", to_status="s1")
    subprocess.run(["git", "add", "hypotheses/H-990.md"],
                   cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "s1"], cwd=repo, check=True,
                   capture_output=True)
    source_trial = "T-S5-source"
    source_cfg = {
        "symbol": "XAUUSD", "usd_per_r": 500.0, "balance_usd": 100_000.0,
    }
    seed_status(
        led, "H-990", "s4",
        support_config_hash=config_hash(source_cfg))
    led.append({"trial_id": source_trial, "hypothesis_id": "H-990",
                "stage": "S5", "config_hash": config_hash(source_cfg),
                "status": "registered"})
    seed_adversary_evidence(
        led, repo / "runs", source_trial, "H-990")
    led.unlock_holdout("H-990")
    source_ctx = start_run(
        repo_root=repo, runs_dir=repo / "runs", ledger=led,
        trial_id=source_trial, hypothesis_id="H-990", stage="S5",
        config=source_cfg, data_manifest_hash="dm",
        partitions_read=["holdout-fixture"], seeds={})
    account = _hist_path([WIN_DAY] * 10)
    with source_ctx:
        write_parquet_deterministic(
            pl.DataFrame(schema=_DEC_SCHEMA),
            source_ctx.path("decisions.parquet"))
        write_parquet_deterministic(
            pl.DataFrame([{
                "open_ts_utc_ms": int(account["ts_utc_ms"][1]),
                "close_ts_utc_ms": int(account["ts_utc_ms"][2]),
                "tag": "source", "direction": 1, "volume_steps": 1,
                "open_price_ticks": 200_000, "close_price_ticks": 200_100,
                "sl_price_ticks": 199_900, "tp_price_ticks": 200_200,
                "commission_micro_usd": 0, "swap_micro_usd": 0,
                "pnl_micro_usd": 3_000_000_000,
            }], schema=_TRD_SCHEMA),
            source_ctx.path("trades.parquet"))
        write_parquet_deterministic(
            account.select(["ts_utc_ms", "balance_micro_usd",
                            "equity_micro_usd"]).cast(_EQ_SCHEMA),
            source_ctx.path("equity.parquet"))
        write_parquet_deterministic(
            account, source_ctx.path("account_events.parquet"))
        source_ctx.path("metrics.json").write_bytes(canonical_json_bytes({
            "n_bars": 10, "n_decisions": 0, "n_trades": 1,
        }) + b"\n")
    # 正规 transition 另由 verdict 测试覆盖；这里直接播种已通过 s5，
    # 只隔离验证 challenge runner 的 source/run 协议。
    led.append({"trial_id": "pipeline:H-990", "hypothesis_id": "H-990",
                "stage": "s5", "config_hash": "-", "status": "transition",
                "prereg_hash": led.preregistration_hash("H-990")})

    challenge_cfg = ChallengeRunConfig(
        source_run_id=source_ctx.run_id,
        source_artifact_hash=run_artifact_hash(
            repo / "runs" / source_ctx.run_id),
        ruleset_path=f"rulesets/{rule_name}",
        monte_carlo=MonteCarloConfig(
            n_paths=10, horizon_days=6,
            block_len_mean_days=2.0, seed=9))
    led.append({"trial_id": "T-S6", "hypothesis_id": "H-990",
                "stage": "S6",
                "config_hash": config_hash(challenge_cfg.canonical()),
                "status": "registered"})
    run_id = run_challenge(
        repo_root=repo, runs_dir=repo / "runs", ledger=led,
        hypothesis_id="H-990", trial_id="T-S6", config=challenge_cfg)
    final = repo / "runs" / run_id
    assert (final / "challenge.json").is_file()
    assert (final / "metrics.json").is_file()
    assert led.latest("T-S6")["status"] == "completed"
    replay = replay_verify(
        repo / "runs", run_id,
        lambda out: write_challenge_artifacts(
            repo_root=repo, runs_dir=repo / "runs",
            config=challenge_cfg, out_dir=out),
        ledger=led)
    assert replay["identical"] is True
    verdict = evaluate_stage(
        repo_root=repo, runs_dir=repo / "runs", ledger=led,
        hypothesis_id="H-990", stage="S6", trial_id="T-S6",
        source_run_id=run_id)
    assert verdict["target_status"] == "s6"
    transition(repo_root=repo, ledger=led,
               hypothesis_id="H-990", to_status="s6")
