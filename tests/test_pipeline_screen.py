"""M5：S2 screen run（三件套产物）与 S3 向量化筛选证据 → 闸门端到端。"""

import json
from datetime import UTC, datetime
from pathlib import Path

import polars as pl
import pytest

from engine.backtest.run import (REQUIRED_ARTIFACTS_SCREEN, RunRejected,
                                 config_hash)
from engine.data.store import update_manifest, write_parquet_deterministic
from engine.ledger import TrialLedger
from engine.pipeline.screen import ScreenConfig, run_screen, run_vector_screen

from helpers_m5 import (commit_all, declare_sample_in_scope, git_repo,
                        seed_status)

REPO = Path(__file__).resolve().parents[1]
T0 = int(datetime(2024, 1, 16, 14, 0, tzinfo=UTC).timestamp() * 1000)


def _repo_with_data(tmp_path, n_minutes=6):
    repo = git_repo(tmp_path)
    (repo / "symbols").mkdir()
    (repo / "symbols" / "XAUUSD.yaml").write_bytes(
        (REPO / "symbols" / "XAUUSD.yaml").read_bytes())
    rows = [{"ts_utc_ms": T0 + i * 30_000, "bid": 2000.0 + i * 0.05,
             "ask": 2000.05 + i * 0.05} for i in range(n_minutes * 2)]
    part = "curated/ticks/XAUUSD/2024/01.parquet"
    write_parquet_deterministic(pl.DataFrame(rows), repo / "data" / part)
    update_manifest({part: repo / "data" / part},
                    path=repo / "data" / "manifest.json",
                    base_dir=repo / "data")
    declare_sample_in_scope(repo)
    commit_all(repo, "data")
    return repo, part


_ANALYSIS = '''
import polars as pl

def analysis(ctx, params):
    """最小条件分布分析：逐分区统计 tick 数与点差分位。"""
    rows = []
    for part, df in ctx.tick_frames():
        spread = (df["ask"] - df["bid"])
        rows.append({"partition": part, "n_ticks": df.height,
                     "spread_p90": float(spread.quantile(0.9))})
    table = pl.DataFrame(rows)
    return table, {"partitions": len(rows)}

def bad_analysis(ctx, params):
    return [], "not-a-dict"

def signals(bars, params):
    from engine.backtest.vectorized import Signal
    # 每根偶数 bar 出一个多头信号
    return [Signal(bar_idx=i, direction=1, sl_price=bars[i].close - 0.5,
                   tp_price=bars[i].close + 0.5)
            for i in range(0, len(bars) - 2, 2)]
'''


def _install(repo, monkeypatch):
    name = f"screen_mod_{repo.parent.name[-6:]}"
    (repo / f"{name}.py").write_text(_ANALYSIS)
    commit_all(repo, "analysis")
    monkeypatch.syspath_prepend(str(repo))
    return name


def test_s2_screen_end_to_end(tmp_path, monkeypatch):
    repo, part = _repo_with_data(tmp_path)
    mod = _install(repo, monkeypatch)
    cfg = ScreenConfig(symbol="XAUUSD", screen_name=f"{mod}:analysis")
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-009", "s1")                  # S2 要求 status == s1
    led.append({"trial_id": "T-s2", "hypothesis_id": "H-009", "stage": "S2",
                "config_hash": config_hash(cfg.canonical()),
                "status": "registered"})
    run_id = run_screen(repo_root=repo, runs_dir=tmp_path / "runs",
                        ledger=led, trial_id="T-s2", hypothesis_id="H-009",
                        config=cfg, partitions=[part])
    final = tmp_path / "runs" / run_id
    for name in REQUIRED_ARTIFACTS_SCREEN + ("meta.json",):
        assert (final / name).exists() and (final / name).stat().st_size > 0
    metrics = json.loads((final / "metrics.json").read_text())
    assert metrics["n_rows"] == 1 and metrics["partitions"] == 1
    table = pl.read_parquet(final / "screen.parquet")
    assert table["n_ticks"][0] == 12
    assert led.latest("T-s2")["status"] == "completed"
    # 回测七件套不适用于 S2——产物集按 stage 分化
    assert not (final / "trades.parquet").exists()


def test_s2_requires_s1_status(tmp_path, monkeypatch):
    repo, part = _repo_with_data(tmp_path)
    mod = _install(repo, monkeypatch)
    cfg = ScreenConfig(symbol="XAUUSD", screen_name=f"{mod}:analysis")
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    led.append({"trial_id": "T-s2", "hypothesis_id": "H-009", "stage": "S2",
                "config_hash": config_hash(cfg.canonical()),
                "status": "registered"})
    with pytest.raises(RunRejected, match="无状态迁移记录"):
        run_screen(repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
                   trial_id="T-s2", hypothesis_id="H-009", config=cfg,
                   partitions=[part])


def test_s2_bad_return_type_fails_run(tmp_path, monkeypatch):
    repo, part = _repo_with_data(tmp_path)
    mod = _install(repo, monkeypatch)
    cfg = ScreenConfig(symbol="XAUUSD", screen_name=f"{mod}:bad_analysis")
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-009", "s1")
    led.append({"trial_id": "T-s2", "hypothesis_id": "H-009", "stage": "S2",
                "config_hash": config_hash(cfg.canonical()),
                "status": "registered"})
    with pytest.raises(RunRejected, match="pl.DataFrame"):
        run_screen(repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
                   trial_id="T-s2", hypothesis_id="H-009", config=cfg,
                   partitions=[part])
    assert led.latest("T-s2")["status"] == "failed"   # 失败不留产物


def test_vector_screen_checks_holdout_before_tick_read(tmp_path, monkeypatch):
    repo, part = _repo_with_data(tmp_path)
    mod = _install(repo, monkeypatch)
    manifest_path = repo / "data" / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["holdout"]["XAUUSD"]["locked_from_ts_utc_ms"] = 0
    manifest_path.write_text(json.dumps(manifest))

    touched = False

    def must_not_read(*args, **kwargs):
        nonlocal touched
        touched = True
        raise AssertionError("holdout 授权前读取了 tick")

    monkeypatch.setattr(
        "engine.pipeline.screen._iter_tick_frames_bound", must_not_read)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-009", "s2")
    led.append({"trial_id": "T-s3", "hypothesis_id": "H-009", "stage": "S3",
                "config_hash": "target", "status": "registered"})
    cfg = ScreenConfig(symbol="XAUUSD", screen_name=f"{mod}:signals")
    with pytest.raises(RunRejected, match="holdout 锁定集"):
        run_vector_screen(
            repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
            trial_id="T-s3", hypothesis_id="H-009", config=cfg,
            partitions=[part], spread_ticks_pessimistic=5,
            cost_ticks_roundturn=2, holding_cost_ticks_per_bar=0.0,
            max_hold_bars=3)
    assert not touched


def test_vector_screen_evidence_unblocks_s3_gate(tmp_path, monkeypatch):
    """S3 闸门端到端：先 vector-screen 产证据，再 start_run(S3) 过闸。"""
    from engine.backtest.run import start_run
    repo, part = _repo_with_data(tmp_path, n_minutes=10)
    mod = _install(repo, monkeypatch)
    cfg = ScreenConfig(symbol="XAUUSD", screen_name=f"{mod}:signals")
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-009", "s2")
    run_cfg = {"strategy": "x"}
    led.append({"trial_id": "T-s3", "hypothesis_id": "H-009", "stage": "S3",
                "config_hash": config_hash(run_cfg), "status": "registered"})
    payload = run_vector_screen(
        repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
        trial_id="T-s3", hypothesis_id="H-009", config=cfg,
        partitions=[part], spread_ticks_pessimistic=5,
        cost_ticks_roundturn=2, holding_cost_ticks_per_bar=0.0,
        max_hold_bars=3)
    assert payload["n_signals"] >= 1
    assert "net_expectation_positive" in payload
    manifest = json.loads((repo / "data" / "manifest.json").read_text())
    ctx = start_run(repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
                    trial_id="T-s3", hypothesis_id="H-009", stage="S3",
                    config=run_cfg,
                    data_manifest_hash=manifest["manifest_hash"],
                    partitions_read=[part], seeds={})
    ctx.__exit__(RuntimeError, RuntimeError("abort"), None)


def test_vector_screen_requires_registration_and_is_single_attempt(
        tmp_path, monkeypatch):
    repo, part = _repo_with_data(tmp_path, n_minutes=10)
    mod = _install(repo, monkeypatch)
    cfg = ScreenConfig(symbol="XAUUSD", screen_name=f"{mod}:signals")
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-009", "s2")

    kwargs = dict(
        repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
        trial_id="T-s3", hypothesis_id="H-009", config=cfg,
        partitions=[part], spread_ticks_pessimistic=5,
        cost_ticks_roundturn=2, holding_cost_ticks_per_bar=0.0,
        max_hold_bars=3)
    with pytest.raises(RunRejected, match="必须先登记"):
        run_vector_screen(**kwargs)

    led.append({"trial_id": "T-s3", "hypothesis_id": "H-009",
                "stage": "S3", "config_hash": "target-a",
                "status": "registered"})
    payload = run_vector_screen(**kwargs)
    assert payload["run_config_hash"] == "target-a"
    with pytest.raises(RunRejected, match="已产生过|不得重复"):
        run_vector_screen(**kwargs)


def test_vector_evidence_invalid_after_target_config_changes(
        tmp_path, monkeypatch):
    from engine.backtest.run import start_run

    repo, part = _repo_with_data(tmp_path, n_minutes=10)
    mod = _install(repo, monkeypatch)
    screen_cfg = ScreenConfig(
        symbol="XAUUSD", screen_name=f"{mod}:signals")
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-009", "s2")
    cfg_a, cfg_b = {"strategy": "a"}, {"strategy": "b"}
    led.append({"trial_id": "T-s3", "hypothesis_id": "H-009",
                "stage": "S3", "config_hash": config_hash(cfg_a),
                "status": "registered"})
    run_vector_screen(
        repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
        trial_id="T-s3", hypothesis_id="H-009", config=screen_cfg,
        partitions=[part], spread_ticks_pessimistic=5,
        cost_ticks_roundturn=2, holding_cost_ticks_per_bar=0.0,
        max_hold_bars=3)
    led.append({"trial_id": "T-s3", "hypothesis_id": "H-009",
                "stage": "S3", "config_hash": config_hash(cfg_b),
                "status": "registered"})
    manifest = json.loads((repo / "data" / "manifest.json").read_text())
    with pytest.raises(RunRejected, match="run config_hash"):
        start_run(
            repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
            trial_id="T-s3", hypothesis_id="H-009", stage="S3",
            config=cfg_b, data_manifest_hash=manifest["manifest_hash"],
            partitions_read=[part], seeds={})
