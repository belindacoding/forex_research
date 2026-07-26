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
import tempfile
from pathlib import Path

import polars as pl
from blake3 import blake3

from engine.backtest.paranoid import PARANOID_VERSION
from engine.backtest.run import (RunConfig, RunRejected, _load_macro_bound,
                                 _iter_tick_frames_bound, canonical_json_bytes,
                                 config_hash, env_manifest, git_state,
                                 make_run_id, run_backtest,
                                 validate_tick_partitions)
from engine.ledger import TrialLedger
from engine.pipeline.evidence import write_evidence
from engine.pipeline.paranoid_worker import write_frame

RUNNER_VERSION = "runner-1.3.0"  # tick 分区强绑定 config.symbol


class ParanoidFailed(Exception):
    pass


def _run_worker(*, repo_root: Path, cfg: RunConfig, seeds: dict,
                partitions: list[str], macro_frames: dict,
                seed_key: str, cutoff_ts_ms: int | None = None,
                timeout_s: int = 3600) -> list[dict]:
    """一个子进程 = 一次隔离重跑。

    父进程逐分区把列式 IPC 写进临时序列化流；不构造全窗口 ``Tick`` 列表，
    也不把整个 payload 复制给 ``communicate(bytes)``。子进程只从 stdin
    逐帧消费，仍然没有 data/ 文件入口。
    """
    header = {"config": cfg.canonical(), "repo_root": str(repo_root),
              "macro_names": sorted(macro_frames),
              "seeds": seeds, "seed_key": seed_key,
              "tick_frames_until_eof": True}
    with tempfile.TemporaryFile() as payload:
        write_frame(payload, json.dumps(header, ensure_ascii=False).encode())
        for name in header["macro_names"]:
            b = io.BytesIO()
            macro_frames[name].write_ipc(b, compression="zstd")
            write_frame(payload, b.getvalue())
        for _, df in _iter_tick_frames_bound(
                repo_root, partitions, columns=["ts_utc_ms", "bid", "ask"]):
            if cutoff_ts_ms is not None:
                df = df.filter(pl.col("ts_utc_ms") <= cutoff_ts_ms)
            if df.height == 0:
                continue
            b = io.BytesIO()
            df.write_ipc(b, compression="zstd")
            write_frame(payload, b.getvalue())
        payload.seek(0)
        proc = subprocess.run(
            [sys.executable, "-m", "engine.pipeline.paranoid_worker"],
            stdin=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=repo_root, timeout=timeout_s)
    if proc.returncode != 0:
        raise ParanoidFailed(
            f"paranoid 子进程退出码 {proc.returncode}: "
            f"{proc.stderr.decode(errors='replace')[-2000:]}")
    return json.loads(proc.stdout)["decisions"]


def paranoid_subprocess_check(*, repo_root: Path, cfg: RunConfig, seeds: dict,
                              partitions: list[str], macro_frames: dict,
                              probe_ts_ms: list[int], seed_key: str) -> dict:
    """子进程隔离版 paranoid（语义与 engine.backtest.paranoid 同构：
    确定性预检 + 截断前缀比对；空探针判不通过）。返回报告 dict。"""
    if not probe_ts_ms:
        return {"passed": False, "n_probes": 0, "violations": [],
                "deterministic": True,
                "note": "空探针列表判不通过（par-1.2.0 契约）"}
    kw = dict(repo_root=repo_root, cfg=cfg, seeds=seeds,
              partitions=partitions, seed_key=seed_key)
    full = _run_worker(macro_frames=macro_frames, **kw)
    again = _run_worker(macro_frames=macro_frames, **kw)
    if full != again:
        return {"passed": False, "n_probes": 0, "violations": [],
                "deterministic": False}
    violations = []
    for T in sorted(probe_ts_ms):
        trunc_macro = {name: df.filter(pl.col("available_at") <= T)
                       for name, df in macro_frames.items()}
        partial = _run_worker(macro_frames=trunc_macro, cutoff_ts_ms=T, **kw)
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


def _tick_bounds(*, repo_root: Path,
                 partitions: list[str]) -> tuple[int, int]:
    first: int | None = None
    last: int | None = None
    prev: int | None = None
    for part, df in _iter_tick_frames_bound(
            repo_root, partitions, columns=["ts_utc_ms"]):
        if df.height == 0:
            continue
        ts = df["ts_utc_ms"]
        if not ts.is_sorted():
            raise RunRejected(f"分区 {part!r} tick 时间戳非单调")
        lo, hi = int(ts[0]), int(ts[-1])
        if prev is not None and lo < prev:
            raise RunRejected(f"tick 分区间时间戳倒退: {lo} < {prev}")
        first = lo if first is None else first
        last = hi
        prev = hi
    if first is None or last is None:
        raise RunRejected("分区内没有 tick——无法做 paranoid 检查")
    return first, last


def _probes_from_bounds(t0: int, t1: int, *, n: int,
                        timeframe_ms: int) -> list[int]:
    span = t1 - t0
    return sorted({
        (t0 + span * (i + 1) // (n + 1)) // timeframe_ms * timeframe_ms
        for i in range(n)
    })


def run_paranoid_and_record(*, repo_root: Path, runs_dir: Path,
                            ledger: TrialLedger, trial_id: str,
                            hypothesis_id: str, cfg: RunConfig,
                            partitions: list[str], seeds: dict,
                            n_probes: int = 4) -> dict:
    """加载数据 → 子进程 paranoid → 写证据（含失败——失败也是证据，
    S4 闸门只认 passed=true 的报告）。"""
    from engine.backtest.run import validate_seeds
    from engine.pipeline.gates import (GateRejected, authorize_data_access,
                                       check_evidence_production_entry)

    validate_seeds(seeds)
    validate_tick_partitions(partitions, cfg.symbol)
    cfg_hash = config_hash(cfg.canonical())
    try:
        check_evidence_production_entry(
            stage="S4", hypothesis_id=hypothesis_id, trial_id=trial_id,
            ledger=ledger, config_hash=cfg_hash)
    except GateRejected as e:
        raise RunRejected(str(e)) from e
    partitions_read = list(partitions) + list(dict.fromkeys(cfg.features.values()))
    try:
        authorize_data_access(
            repo_root=repo_root, stage="S4", partitions=partitions_read,
            hypothesis_id=hypothesis_id, ledger=ledger)
    except GateRejected as e:
        raise RunRejected(str(e)) from e
    manifest = json.loads(
        (Path(repo_root) / "data" / "manifest.json").read_text())
    data_manifest_hash = manifest["manifest_hash"]
    git_sha = git_state(repo_root)
    env_hash = blake3(canonical_json_bytes(env_manifest(repo_root))).hexdigest()
    run_seed_key = make_run_id(
        cfg_hash, data_manifest_hash, git_sha, env_hash,
        seeds, partitions_read, "S4")
    base_payload = {
        "paranoid_version": PARANOID_VERSION,
        "runner_version": RUNNER_VERSION,
        "isolation": "subprocess+audit-hook",
        "git_sha": git_sha,
        "run_config_hash": cfg_hash,
        "strategy_name": cfg.strategy_name,
        "data_manifest_hash": data_manifest_hash,
        "partitions_read": sorted(partitions_read),
        "run_seed_key": run_seed_key,
        "macro_truncation": "available_at<=T",
    }
    try:
        macro_frames, macro_parts = _load_macro_bound(repo_root, cfg.features)
        partitions_read = list(partitions) + macro_parts
        t0, t1 = _tick_bounds(repo_root=repo_root, partitions=partitions)
        probes = _probes_from_bounds(
            t0, t1, n=n_probes, timeframe_ms=cfg.timeframe_ms)
        report = paranoid_subprocess_check(
            repo_root=repo_root, cfg=cfg, seeds=seeds, partitions=partitions,
            macro_frames=macro_frames, probe_ts_ms=probes,
            seed_key=run_seed_key)
    except Exception as exc:
        write_evidence(
            runs_dir=runs_dir, ledger=ledger, trial_id=trial_id,
            hypothesis_id=hypothesis_id, stage="S4", kind="paranoid",
            payload={**base_payload, "passed": False, "n_probes": 0,
                     "violations": [], "deterministic": False,
                     "error": f"{type(exc).__name__}: {exc}"})
        raise
    payload = {**base_payload, **report}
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
    if stage not in ("S3", "S4", "S5"):
        raise RunRejected(
            f"统一 backtest runner 只接受 S3/S4/S5，得到 {stage!r}；"
            "S2 用 screen，S6 用 challenge")
    if stage == "S4":
        # standalone `crucible paranoid` 已产生的唯一证据可直接交给
        # start_run 复验；不存在时才自动执行，禁止同 trial 重复“试到通过”。
        if ledger.evidence_entry(trial_id, "S4", "paranoid") is None:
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
