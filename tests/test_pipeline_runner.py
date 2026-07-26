"""M5：统一 runner + paranoid 子进程隔离（m5-backlog 2）。

覆盖：干净策略过 paranoid（子进程 ×2 确定性 + 截断前缀）、宏观特征
available_at 截断参与重跑、子进程禁读 data/（audit hook）、跨进程
非确定性（str 哈希随机化）被检出、S4 经 runner 自动前置 paranoid、
证据落盘 + S4 闸门端到端放行。"""

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import polars as pl
import pytest

from engine.backtest.run import RunConfig, RunRejected, config_hash
from engine.data.macro import MACRO_SCHEMA
from engine.data.store import update_manifest, write_parquet_deterministic
from engine.ledger import TrialLedger
from engine.pipeline.runner import (ParanoidFailed, run_paranoid_and_record,
                                    run_stage)

from helpers_m5 import (commit_all, declare_sample_in_scope, git_repo,
                        seed_status)

REPO = Path(__file__).resolve().parents[1]
T0 = int(datetime(2024, 1, 16, 14, 0, tzinfo=UTC).timestamp() * 1000)


def _repo_with_data(tmp_path, n_minutes=8):
    repo = git_repo(tmp_path)
    (repo / "symbols").mkdir()
    (repo / "symbols" / "XAUUSD.yaml").write_bytes(
        (REPO / "symbols" / "XAUUSD.yaml").read_bytes())
    rows = []
    for i in range(n_minutes * 2):                    # 每 30s 一个 tick
        rows.append({"ts_utc_ms": T0 + i * 30_000,
                     "bid": 2000.0 + (i % 7) * 0.1,
                     "ask": 2000.05 + (i % 7) * 0.1})
    part = "curated/ticks/XAUUSD/2024/01.parquet"
    fpath = repo / "data" / part
    write_parquet_deterministic(pl.DataFrame(rows), fpath)
    # 宏观分区（available_at 覆盖样本中段——截断有效果）
    macro = pl.DataFrame({
        "event_time": [T0 - 86_400_000, T0 + 2 * 60_000],
        "available_at": [T0, T0 + 4 * 60_000],
        "ingested_at": [T0, T0],
        "vintage": ["v1", "v2"],
        "value": [1.0, 2.0]}, schema=MACRO_SCHEMA)
    mpart = "curated/macro/fred/TESTX.parquet"
    write_parquet_deterministic(macro, repo / "data" / mpart)
    update_manifest({part: fpath, mpart: repo / "data" / mpart},
                    path=repo / "data" / "manifest.json",
                    base_dir=repo / "data")
    declare_sample_in_scope(repo)
    commit_all(repo, "data")
    return repo, part, mpart


_CLEAN_STRAT = '''
from engine.backtest import Open

def factory(params):
    class S:
        params_spec = {}
        declared_state = {"n": 0}
        def on_bar(self, ctx, state):
            state["n"] += 1
            # 用宏观特征（as-of available_at）参与决策——截断重跑必须一致
            feat = ctx.features.get("testx", 0.0)
            if state["n"] == 2 and feat >= 0.0:
                return [Open(1, 1.0, ctx.hist[0].close - 1.0, None, "t1")], state
            return [], state
    return S()
'''

_DATA_READER_STRAT = '''
import io
from engine.backtest import Open

def factory(params):
    class S:
        params_spec = {}
        declared_state = {"done": False}
        def on_bar(self, ctx, state):
            # io.open 绕过静态检查的 bare-open 禁令——audit hook 必须拦截
            f = io.open("data/manifest.json")
            f.close()
            return [], state
    return S()
'''

_HASH_STRAT = '''
from engine.backtest import Open

def factory(params):
    class S:
        params_spec = {}
        declared_state = {"n": 0}
        def on_bar(self, ctx, state):
            state["n"] += 1
            # str 哈希在每个进程里随机化——跨进程非确定性，子进程 ×2 必检出
            if state["n"] == 2 and hash("crucible") % 2 == 0:
                return [Open(1, 1.0, ctx.hist[0].close - 1.0, None, "t1")], state
            return [], state
    return S()
'''


def _install(repo, src, name):
    (repo / f"{name}.py").write_text(src)
    commit_all(repo, name)
    return f"{name}:factory"


def _cfg(strategy_name, mpart=None):
    features = {"testx": mpart} if mpart else {}
    return RunConfig(symbol="XAUUSD", usd_per_r=100.0, balance_usd=100_000.0,
                     leverage=100.0, commission_per_side_usd_per_lot=0.0,
                     strategy_name=strategy_name, features=features)


def _env_with_repo(repo):
    import os
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{repo}:{REPO}"
    return env


@pytest.fixture()
def worker_path(monkeypatch):
    """子进程要 import 策略模块（在 tmp 仓库）与 engine 包（真仓库）。"""
    return None


def _patch_env(monkeypatch, repo):
    monkeypatch.setenv("PYTHONPATH", f"{repo}:{REPO}")
    monkeypatch.syspath_prepend(str(repo))


def _register_s4(led, trial_id, cfg):
    led.append({"trial_id": trial_id, "hypothesis_id": "H-001",
                "stage": "S4", "config_hash": config_hash(cfg.canonical()),
                "status": "registered"})


def test_paranoid_clean_strategy_passes_with_macro_truncation(tmp_path, monkeypatch):
    repo, part, mpart = _repo_with_data(tmp_path)
    name = _install(repo, _CLEAN_STRAT, f"strat_clean_{tmp_path.name[-6:]}")
    _patch_env(monkeypatch, repo)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s3")
    cfg = _cfg(name, mpart)
    _register_s4(led, "T-p", cfg)
    report = run_paranoid_and_record(
        repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
        trial_id="T-p", hypothesis_id="H-001", cfg=cfg,
        partitions=[part], seeds={})
    assert report["passed"] and report["deterministic"]
    assert report["n_probes"] >= 1
    assert report["macro_truncation"] == "available_at<=T"
    # 证据已登记（ledger evidence 行 + 文件哈希一致）
    row = led.evidence_entry("T-p", "S4", "paranoid")
    assert row is not None


def test_paranoid_requires_registration_and_reuses_single_evidence(
        tmp_path, monkeypatch):
    repo, part, mpart = _repo_with_data(tmp_path)
    name = _install(repo, _CLEAN_STRAT, f"strat_once_{tmp_path.name[-6:]}")
    _patch_env(monkeypatch, repo)
    cfg = _cfg(name, mpart)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s3")
    kwargs = dict(
        repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
        trial_id="T-once", hypothesis_id="H-001", cfg=cfg,
        partitions=[part], seeds={})
    with pytest.raises(RunRejected, match="必须先登记"):
        run_paranoid_and_record(**kwargs)

    _register_s4(led, "T-once", cfg)
    report = run_paranoid_and_record(**kwargs)
    assert report["passed"]
    # 正式 runner 复用这份唯一证据，不再执行第二次 paranoid。
    run_id = run_stage(
        repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
        trial_id="T-once", hypothesis_id="H-001", stage="S4",
        config=cfg, partitions=[part], seeds={})
    assert (tmp_path / "runs" / run_id / "meta.json").exists()


def test_paranoid_worker_cannot_read_data_dir(tmp_path, monkeypatch):
    repo, part, mpart = _repo_with_data(tmp_path)
    name = _install(repo, _DATA_READER_STRAT, f"strat_leak_{tmp_path.name[-6:]}")
    _patch_env(monkeypatch, repo)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s3")
    cfg = _cfg(name)
    _register_s4(led, "T-p", cfg)
    with pytest.raises(ParanoidFailed, match="禁读|paranoid 子进程"):
        run_paranoid_and_record(
            repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
            trial_id="T-p", hypothesis_id="H-001", cfg=cfg,
            partitions=[part], seeds={})
    row = led.evidence_entry("T-p", "S4", "paranoid")
    assert row is not None
    with pytest.raises(RunRejected, match="已产生过"):
        run_paranoid_and_record(
            repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
            trial_id="T-p", hypothesis_id="H-001", cfg=cfg,
            partitions=[part], seeds={})


def test_paranoid_checks_holdout_before_loading_data(tmp_path, monkeypatch):
    repo, part, mpart = _repo_with_data(tmp_path)
    name = _install(repo, _CLEAN_STRAT, f"strat_lock_{tmp_path.name[-6:]}")
    _patch_env(monkeypatch, repo)
    manifest_path = repo / "data" / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["holdout"]["XAUUSD"]["locked_from_ts_utc_ms"] = 0
    manifest_path.write_text(json.dumps(manifest))

    touched = False

    def must_not_read(*args, **kwargs):
        nonlocal touched
        touched = True
        raise AssertionError("holdout 授权前读取了 macro")

    monkeypatch.setattr("engine.pipeline.runner._load_macro_bound",
                        must_not_read)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s3")
    cfg = _cfg(name, mpart)
    _register_s4(led, "T-p", cfg)
    with pytest.raises(RunRejected, match="holdout 锁定集"):
        run_paranoid_and_record(
            repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
            trial_id="T-p", hypothesis_id="H-001", cfg=cfg,
            partitions=[part], seeds={})
    assert not touched


def test_paranoid_detects_cross_process_nondeterminism(tmp_path, monkeypatch):
    """str 哈希随机化：同进程跑两次结果相同（旧 in-process 预检发现
    不了），两个独立子进程各有随机 hash seed——必然暴露。这是子进程
    隔离相对 M3 in-process paranoid 的增量能力。"""
    monkeypatch.delenv("PYTHONHASHSEED", raising=False)
    repo, part, mpart = _repo_with_data(tmp_path)
    name = _install(repo, _HASH_STRAT, f"strat_hash_{tmp_path.name[-6:]}")
    _patch_env(monkeypatch, repo)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s3")
    cfg = _cfg(name)
    # hash("crucible") % 2 每进程 50/50——重试至两个进程分歧（≤10 次
    # 全同的概率 2^-10）；每次子进程对都独立
    for _ in range(10):
        trial_id = f"T-h{_}"
        _register_s4(led, trial_id, cfg)
        report = run_paranoid_and_record(
            repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
            trial_id=trial_id, hypothesis_id="H-001", cfg=cfg,
            partitions=[part], seeds={})
        if not report["deterministic"]:
            break
    assert not report["deterministic"] and not report["passed"]


def test_run_stage_s4_auto_paranoid_end_to_end(tmp_path, monkeypatch):
    """`crucible run --stage S4`：runner 自动前置 paranoid → 证据落盘 →
    run 协议 S4 闸门放行 → completed run。绕过 runner 直接 run_backtest
    则被闸门拒绝（对照组）。"""
    from engine.backtest.run import run_backtest
    repo, part, mpart = _repo_with_data(tmp_path)
    name = _install(repo, _CLEAN_STRAT, f"strat_s4_{tmp_path.name[-6:]}")
    _patch_env(monkeypatch, repo)
    cfg = _cfg(name, mpart)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s3")
    led.append({"trial_id": "T-s4", "hypothesis_id": "H-001", "stage": "S4",
                "config_hash": config_hash(cfg.canonical()),
                "status": "registered"})
    # 对照：绕过 runner → 没有 paranoid 证据 → 拒
    with pytest.raises(RunRejected, match="paranoid"):
        run_backtest(repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
                     trial_id="T-s4", hypothesis_id="H-001", stage="S4",
                     config=cfg, partitions=[part])
    run_id = run_stage(
        repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
        trial_id="T-s4", hypothesis_id="H-001", stage="S4", config=cfg,
        partitions=[part], seeds={})
    final = tmp_path / "runs" / run_id
    assert (final / "meta.json").exists()
    meta = json.loads((final / "meta.json").read_text())
    assert meta["stage"] == "S4"
    # 宏观分区进 partitions_read（run_id 覆盖全部数据输入）
    assert mpart in meta["partitions_read"]
    assert led.latest("T-s4")["status"] == "completed"
