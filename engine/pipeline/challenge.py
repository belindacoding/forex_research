"""S6 FTMO Monte Carlo run artifact。

输入只能是当前 s5 状态的支撑 run；配置、source artifact hash、ruleset 与
Monte Carlo 参数全部进入 run identity。产物经通用 RunContext 原子提交，
可由 replay 通道逐文件复算。
"""

from __future__ import annotations

import json
import math
from pathlib import Path, PurePosixPath

import polars as pl
from pydantic import BaseModel, ConfigDict, field_validator

from engine.backtest.run import (RunRejected, canonical_json_bytes, start_run)
from engine.ftmo import (MonteCarloChallenge, MonteCarloConfig, load_ruleset)
from engine.ledger import TrialLedger
from engine.pipeline.verdict import (_load_run, _supporting_run_for_status,
                                     run_artifact_hash)

CHALLENGE_RUN_VERSION = "challenge-1.0.0"


class ChallengeRunConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_run_id: str
    source_artifact_hash: str
    ruleset_path: str
    monte_carlo: MonteCarloConfig
    challenge_version: str = CHALLENGE_RUN_VERSION

    @field_validator("source_run_id")
    @classmethod
    def _source_id(cls, value: str) -> str:
        if not value or "/" in value or "\\" in value:
            raise ValueError("source_run_id 必须是单个非空目录名")
        return value

    @field_validator("source_artifact_hash")
    @classmethod
    def _source_hash(cls, value: str) -> str:
        if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
            raise ValueError("source_artifact_hash 必须是 64 位小写十六进制")
        return value

    @field_validator("ruleset_path")
    @classmethod
    def _ruleset(cls, value: str) -> str:
        p = PurePosixPath(value)
        if (p.is_absolute() or ".." in p.parts or len(p.parts) != 2
                or p.parts[0] != "rulesets" or p.suffix not in (".yaml", ".yml")):
            raise ValueError(
                "ruleset_path 必须形如 rulesets/<name>.yaml，且不得越界")
        return value

    @field_validator("challenge_version")
    @classmethod
    def _version(cls, value: str) -> str:
        if value != CHALLENGE_RUN_VERSION:
            raise ValueError(
                f"challenge_version 不可伪造: {value!r} "
                f"!= {CHALLENGE_RUN_VERSION}")
        return value

    def canonical(self) -> dict:
        return json.loads(self.model_dump_json())


def _risk_frequency(source_dir: Path, source_cfg: dict) -> dict:
    try:
        account = pl.read_parquet(
            source_dir / "account_events.parquet", columns=["ts_utc_ms"])
        trades = pl.read_parquet(source_dir / "trades.parquet")
    except Exception as e:
        raise RunRejected(f"S6 source artifact 不可读: {e}") from e
    if account.height < 2:
        raise RunRejected("S6 source account_events 时间范围不足")
    days = max(
        (int(account["ts_utc_ms"].max()) - int(account["ts_utc_ms"].min()))
        / 86_400_000, 1.0)
    usd_per_r = source_cfg.get("usd_per_r")
    balance = source_cfg.get("balance_usd")
    if (isinstance(usd_per_r, bool) or not isinstance(usd_per_r, (int, float))
            or isinstance(balance, bool) or not isinstance(balance, (int, float))
            or not math.isfinite(float(usd_per_r))
            or not math.isfinite(float(balance))
            or float(usd_per_r) <= 0 or float(balance) <= 0):
        raise RunRejected(
            "S6 source config 缺合法 usd_per_r/balance_usd，"
            "无法输出单笔风险配置")
    return {
        "usd_per_r": float(usd_per_r),
        "initial_balance_usd": float(balance),
        "risk_fraction_of_initial_balance": float(usd_per_r) / float(balance),
        "observed_trades_per_30_calendar_days": trades.height * 30.0 / days,
        "source_n_trades": trades.height,
        "source_span_calendar_days": days,
    }


def write_challenge_artifacts(
        *, repo_root: Path, runs_dir: Path, config: ChallengeRunConfig,
        out_dir: Path) -> dict:
    """纯确定性产物生成器；run 与 replay 共用。"""
    source_dir = Path(runs_dir) / config.source_run_id
    actual_hash = run_artifact_hash(source_dir)
    if actual_hash != config.source_artifact_hash:
        raise RunRejected(
            "S6 config.source_artifact_hash 与 source run 当前内容不符")
    try:
        source_meta = json.loads((source_dir / "meta.json").read_text())
        source_cfg = json.loads((source_dir / "config.yaml").read_text())
        account = pl.read_parquet(source_dir / "account_events.parquet")
    except Exception as e:
        raise RunRejected(f"S6 source run 不完整: {e}") from e
    if source_meta.get("stage") != "S5":
        raise RunRejected("S6 source_run_id 必须是 S5 holdout run")
    ruleset = load_ruleset(Path(repo_root) / config.ruleset_path)
    symbol = source_cfg.get("symbol")
    if not isinstance(symbol, str) or not symbol:
        raise RunRejected("S6 source config 缺 symbol")
    from engine.clock import load_symbol_clock
    report = MonteCarloChallenge(
        ruleset, account, config.monte_carlo,
        load_symbol_clock(symbol).market_hours).report()
    breach_rates = [
        block["breach_rate"] for block in report["phases"].values()
        if block.get("breach_rate") is not None]
    max_breach = max(breach_rates) if breach_rates else 0.0
    metrics = {
        "challenge_version": CHALLENGE_RUN_VERSION,
        "source_run_id": config.source_run_id,
        "source_artifact_hash": actual_hash,
        "joint_pass_rate": report["joint_pass_rate"],
        "max_breach_rate": max_breach,
        "risk_frequency_config": _risk_frequency(source_dir, source_cfg),
    }
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "config.yaml").write_bytes(
        canonical_json_bytes(config.canonical()) + b"\n")
    (out / "challenge.json").write_bytes(
        canonical_json_bytes(report) + b"\n")
    (out / "metrics.json").write_bytes(
        canonical_json_bytes(metrics) + b"\n")
    return {"report": report, "metrics": metrics}


def run_challenge(
        *, repo_root: Path, runs_dir: Path, ledger: TrialLedger,
        hypothesis_id: str, trial_id: str,
        config: ChallengeRunConfig) -> str:
    """S6 生产入口，返回 run_id。"""
    if ledger.pipeline_status(hypothesis_id) != "s5":
        raise RunRejected("S6 challenge 只能在 status='s5' 时执行")
    supporting = _supporting_run_for_status(ledger, hypothesis_id, "s5")
    if supporting.get("run_id") != config.source_run_id:
        raise RunRejected(
            "S6 source_run_id 必须是当前 s5 状态的支撑 run")
    source_dir, source_meta, _ = _load_run(
        runs_dir=runs_dir, ledger=ledger, hypothesis_id=hypothesis_id,
        stage="S5", trial_id=supporting["trial_id"],
        run_id=config.source_run_id, require_since_state=False)
    if run_artifact_hash(source_dir) != config.source_artifact_hash:
        raise RunRejected("S6 source run 内容与配置绑定哈希不符")

    with start_run(
            repo_root=repo_root, runs_dir=runs_dir, ledger=ledger,
            trial_id=trial_id, hypothesis_id=hypothesis_id, stage="S6",
            config=config.canonical(),
            data_manifest_hash=source_meta["data_manifest_hash"],
            partitions_read=[],
            seeds={"numpy": config.monte_carlo.seed}) as ctx:
        result = write_challenge_artifacts(
            repo_root=repo_root, runs_dir=runs_dir, config=config,
            out_dir=ctx.tmp_dir)
        ctx.meta.update({
            "source_run_id": config.source_run_id,
            "source_artifact_hash": config.source_artifact_hash,
            "ruleset_hash": result["report"]["ruleset_hash"],
        })
    return ctx.run_id
