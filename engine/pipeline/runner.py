"""统一策略 runner（m5-backlog 2：策略只能经 runner 执行）。

职责链（S4 为例）：

1. 策略编写契约静态检查（contract_check，import 前）
2. manifest 绑定加载 tick 与宏观 raw（三时间戳契约）
3. **paranoid 前置**（`crucible run --stage S4` 自动执行，不通过拒绝）：
   - 全量运行 ×2（两个独立子进程）——确定性预检
   - 每个探针 T：tick 按 ts ≤ T、宏观按 available_at ≤ T 截断，
     经序列化通道交给子进程重跑（进程内禁读 data/），比对 T 前决策前缀
   - 通过 → 写 paranoid 证据（绑定 git_sha + config_hash）+ ledger 登记
4. run_backtest（run 协议闸门在 start_run 内复验证据——绕过 runner
   直接调 run_backtest 依然过不了 S4 闸门）

S2 screen 由 screen.py 承接；S3 的向量化筛选证据由 vector_screen 承接。
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import polars as pl

from engine.backtest.fills import Tick
from engine.backtest.paranoid import PARANOID_VERSION
from engine.backtest.run import (RunConfig, RunRejected, _load_macro_bound,
                                 _load_ticks_bound, config_hash, git_state,
                                 run_backtest)
from engine.ledger import TrialLedger
from engine.pipeline.evidence import write_evidence
from engine.pipeline.paranoid_worker import write_frame

RUNNER_VERSION = "runner-1.0.0"


class ParanoidFailed(Exception):
    pass


def _ticks_df(ticks: list[Tick]) -> pl.DataFrame:
    return pl.DataFrame({"ts_utc_ms": [t.ts_utc_ms for t in ticks],
                         "bid": [t.bid for t in ticks],
                         "ask": [t.ask for t in ticks]},
                        schema={"ts_utc_ms": pl.Int64, "bid": pl.Float64,
                                "ask": pl.Float64})


def _run_worker(*, repo_root: Path, cfg: RunConfig, seeds: dict,
                ticks_df: pl.DataFrame, macro_frames: dict,
                timeout_s: int = 3600) -> list[dict]:
    """一个子进程 = 一次隔离重跑。载荷只含（可能已截断的）数据。"""
    header = {"config": cfg.canonical(), "repo_root": str(repo_root),
              "macro_names": sorted(macro_frames),
              "seeds": seeds, "seed_key": config_hash(cfg.canonical())}
    proc = subprocess.Popen(
        [sys.executable, "-m", "engine.pipeline.paranoid_worker"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, cwd=repo_root)
    try:
        buf = io.BytesIO()
        write_frame(buf, json.dumps(header, ensure_ascii=False).encode())
        b = io.BytesIO()
        ticks_df.write_ipc(b, compression="zstd")
        write_frame(buf, b.getvalue())
        for name in header["macro_names"]:
            b = io.BytesIO()
            macro_frames[name].write_ipc(b, compression="zstd")
            write_frame(buf, b.getvalue())
        out, err = proc.communicate(buf.getvalue(), timeout=timeout_s)
    except Exception:
        proc.kill()
        raise
    if proc.returncode != 0:
        raise ParanoidFailed(
            f"paranoid 子进程退出码 {proc.returncode}: "
            f"{err.decode(errors='replace')[-2000:]}")
    return json.loads(out)["decisions"]


def paranoid_subprocess_check(*, repo_root: Path, cfg: RunConfig, seeds: dict,
                              ticks: list[Tick], macro_frames: dict,
                              probe_ts_ms: list[int]) -> dict:
    """子进程隔离版 paranoid（语义与 engine.backtest.paranoid 同构：
    确定性预检 + 截断前缀比对；空探针判不通过）。返回报告 dict。"""
    if not probe_ts_ms:
        return {"passed": False, "n_probes": 0, "violations": [],
                "deterministic": True,
                "note": "空探针列表判不通过（par-1.2.0 契约）"}
    tdf = _ticks_df(ticks)
    kw = dict(repo_root=repo_root, cfg=cfg, seeds=seeds)
    full = _run_worker(ticks_df=tdf, macro_frames=macro_frames, **kw)
    again = _run_worker(ticks_df=tdf, macro_frames=macro_frames, **kw)
    if full != again:
        return {"passed": False, "n_probes": 0, "violations": [],
                "deterministic": False}
    violations = []
    for T in sorted(probe_ts_ms):
        trunc_ticks = tdf.filter(pl.col("ts_utc_ms") <= T)
        trunc_macro = {name: df.filter(pl.col("available_at") <= T)
                       for name, df in macro_frames.items()}
        partial = _run_worker(ticks_df=trunc_ticks, macro_frames=trunc_macro,
                              **kw)
        expected = [d for d in full if d["ts_utc_ms"] <= T]
        for i in range(max(len(expected), len(partial))):
            f = expected[i] if i < len(expected) else None
            p = partial[i] if i < len(partial) else None
            if f != p:
                violations.append({"probe_ts_ms": T, "index": i,
                                   "full": f, "truncated": p})
                break
    return {"passed": not violations, "n_probes": len(probe_ts_ms),
            "violations": violations, "deterministic": True}


def run_paranoid_and_record(*, repo_root: Path, runs_dir: Path,
                            ledger: TrialLedger, trial_id: str,
                            hypothesis_id: str, cfg: RunConfig,
                            partitions: list[str], seeds: dict,
                            n_probes: int = 4) -> dict:
    """加载数据 → 子进程 paranoid → 写证据（含失败——失败也是证据，
    S4 闸门只认 passed=true 的报告）。"""
    from engine.backtest.paranoid import default_probes

    tick_stream, _ = _load_ticks_bound(repo_root, partitions)
    ticks = list(tick_stream)
    if not ticks:
        raise RunRejected("分区内没有 tick——无法做 paranoid 检查")
    macro_frames, _ = _load_macro_bound(repo_root, cfg.features)
    probes = default_probes(ticks, n=n_probes, timeframe_ms=cfg.timeframe_ms)
    report = paranoid_subprocess_check(
        repo_root=repo_root, cfg=cfg, seeds=seeds, ticks=ticks,
        macro_frames=macro_frames, probe_ts_ms=probes)
    payload = {"paranoid_version": PARANOID_VERSION,
               "runner_version": RUNNER_VERSION,
               "isolation": "subprocess+audit-hook",
               "git_sha": git_state(repo_root),
               "run_config_hash": config_hash(cfg.canonical()),
               "strategy_name": cfg.strategy_name,
               "partitions": sorted(partitions),
               "macro_truncation": "available_at<=T",
               **report}
    write_evidence(runs_dir=runs_dir, ledger=ledger, trial_id=trial_id,
                   hypothesis_id=hypothesis_id, stage="S4", kind="paranoid",
                   payload=payload)
    return payload


def run_stage(*, repo_root: Path, runs_dir: Path, ledger: TrialLedger,
              trial_id: str, hypothesis_id: str, stage: str,
              config: RunConfig, partitions: list[str],
              seeds: dict | None = None) -> str:
    """回测阶段统一入口：S4 自动前置 paranoid（不通过 → 拒绝，且失败
    报告已作为证据落盘）；S3/S5 直接进 run 协议（各自闸门在 start_run
    内强制）。返回 run_id。"""
    seeds = seeds or {}
    if stage == "S4":
        report = run_paranoid_and_record(
            repo_root=repo_root, runs_dir=runs_dir, ledger=ledger,
            trial_id=trial_id, hypothesis_id=hypothesis_id, cfg=config,
            partitions=partitions, seeds=seeds)
        if not report["passed"]:
            raise RunRejected(
                "paranoid 不通过——S4 拒绝运行（铁律 2；报告已作为证据"
                f"落盘）: deterministic={report['deterministic']}, "
                f"violations={len(report['violations'])}")
    return run_backtest(
        repo_root=repo_root, runs_dir=runs_dir, ledger=ledger,
        trial_id=trial_id, hypothesis_id=hypothesis_id, stage=stage,
        config=config, partitions=partitions, seeds=seeds)
