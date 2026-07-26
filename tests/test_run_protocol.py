"""M3 Run 协议测试（§7.5）：run_id 确定性（含 seeds）、dirty-tree/未登记/
重复拒绝、产物完备性、原子写入、生命周期、meta 自洽、replay --verify。"""

import json
import subprocess
from pathlib import Path

import pytest

from engine.backtest.run import (
    REQUIRED_ARTIFACTS,
    RunContext,
    RunRejected,
    canonical_json_bytes,
    config_hash,
    make_run_id,
    replay_verify,
    start_run,
)
from engine.ledger import TrialLedger


# ---------- 规范化 ----------

def test_canonical_json_deterministic():
    a = {"b": 1, "a": [1.5, 0.1], "c": {"y": True, "x": "文"}}
    b = {"c": {"x": "文", "y": True}, "a": [1.5, 0.1], "b": 1}
    assert canonical_json_bytes(a) == canonical_json_bytes(b)
    with pytest.raises(ValueError):
        canonical_json_bytes({"x": float("nan")})


def test_run_id_sensitivity_including_seeds():
    base = make_run_id("c1", "d1", "g1", "e1", {"mc": 42})
    assert len(base) == 16
    assert make_run_id("c1", "d1", "g1", "e1", {"mc": 42}) == base
    assert make_run_id("c2", "d1", "g1", "e1", {"mc": 42}) != base
    assert make_run_id("c1", "d1", "g1", "e1", {"mc": 43}) != base   # 种子进 run_id


# ---------- 夹具 ----------

def _git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    def g(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    g("init", "-q")
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    (repo / "f.txt").write_text("x")
    g("add", "."), g("commit", "-qm", "init")
    return repo


CFG = {"strategy": "ref", "param": 1.5}


def _register(led: TrialLedger, trial="T-1", cfg=CFG) -> None:
    led.append({"trial_id": trial, "hypothesis_id": "H-001", "stage": "S3",
                "config_hash": config_hash(cfg), "status": "registered"})


def _ledger(tmp_path: Path) -> TrialLedger:
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    _register(led)
    return led


def _start(repo, runs, led, **over):
    kw = dict(repo_root=repo, runs_dir=runs, ledger=led, trial_id="T-1",
              hypothesis_id="H-001", stage="S3", config=CFG,
              data_manifest_hash="dm", partitions_read=["p1"], seeds={})
    kw.update(over)
    return start_run(**kw)


def _write_artifacts(ctx) -> None:
    for name in REQUIRED_ARTIFACTS:
        if name != "config.yaml":                 # config.yaml 由 start_run 写
            ctx.path(name).write_text(f"content-of-{name}\n")


# ---------- 入口强制 ----------

def test_gate_context_cannot_be_constructed_directly(tmp_path):
    with pytest.raises(RunRejected, match="不得直接构造"):
        RunContext("x", tmp_path, {}, TrialLedger(tmp_path / "l.jsonl"))


def test_unregistered_and_wrong_binding_rejected(tmp_path):
    repo = _git_repo(tmp_path)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    with pytest.raises(RunRejected, match="未在 ledger 登记"):
        _start(repo, tmp_path / "runs", led)
    _register(led)
    with pytest.raises(RunRejected):              # hypothesis 不匹配也拒
        _start(repo, tmp_path / "runs", led, hypothesis_id="H-999")
    with pytest.raises(RunRejected):              # stage 不匹配也拒
        _start(repo, tmp_path / "runs", led, stage="S8")


def test_dirty_tree_rejected(tmp_path):
    repo = _git_repo(tmp_path)
    led = _ledger(tmp_path)
    (repo / "f.txt").write_text("modified")
    with pytest.raises(RunRejected, match="dirty working tree"):
        _start(repo, tmp_path / "runs", led)


# ---------- with 语义 / 完备性 / 原子性 / 生命周期 ----------

def test_with_statement_keeps_config_snapshot(tmp_path):
    """标准用法 with start_run(...) as ctx：二次 __enter__ 必须幂等，
    不得删掉已写入的 config.yaml（Codex 审查 2026-07-25 的复现场景）。"""
    repo, led, runs = _git_repo(tmp_path), _ledger(tmp_path), tmp_path / "runs"
    with _start(repo, runs, led) as ctx:
        _write_artifacts(ctx)
    final = runs / ctx.run_id
    assert json.loads((final / "config.yaml").read_text()) == CFG
    for name in REQUIRED_ARTIFACTS:
        assert (final / name).exists()
    assert not (runs / ".tmp" / ctx.run_id).exists()
    # 生命周期：registered → running → completed
    statuses = [e["status"] for e in led.entries() if e["trial_id"] == "T-1"]
    assert statuses == ["registered", "running", "completed"]
    # 登记已被消耗：不重新登记不得再跑
    with pytest.raises(RunRejected, match="未在 ledger 登记|已被消耗"):
        _start(repo, runs, led)
    # 重新登记后，同输入 → 同 run_id → 指向已有产物
    _register(led)
    with pytest.raises(RunRejected, match="已存在"):
        _start(repo, runs, led)


def test_incomplete_artifacts_rejected(tmp_path):
    repo, led, runs = _git_repo(tmp_path), _ledger(tmp_path), tmp_path / "runs"
    ctx = _start(repo, runs, led)
    ctx.path("trades.parquet").write_text("only-one")
    with pytest.raises(RunRejected, match="产物不完整"):
        ctx.__exit__(None, None, None)
    assert not (runs / ctx.run_id).exists()
    assert not (runs / ".tmp" / ctx.run_id).exists()
    assert led.latest("T-1")["status"] == "failed"


def test_failed_run_leaves_no_artifact_and_marks_failed(tmp_path):
    repo, led, runs = _git_repo(tmp_path), _ledger(tmp_path), tmp_path / "runs"
    ctx = _start(repo, runs, led)
    ctx.path("partial.csv").write_text("half")
    ctx.__exit__(RuntimeError, RuntimeError("boom"), None)
    assert not (runs / ctx.run_id).exists()
    assert not (runs / ".tmp" / ctx.run_id).exists()
    assert led.latest("T-1")["status"] == "failed"


# ---------- replay --verify ----------

def _committed_run(tmp_path):
    repo, led, runs = _git_repo(tmp_path), _ledger(tmp_path), tmp_path / "runs"
    with _start(repo, runs, led) as ctx:
        _write_artifacts(ctx)
    return runs, ctx.run_id

def _rerun_ok(tmp: Path) -> None:
    (tmp / "config.yaml").write_bytes(canonical_json_bytes(CFG) + b"\n")
    for name in REQUIRED_ARTIFACTS:
        if name != "config.yaml":
            (tmp / name).write_text(f"content-of-{name}\n")


def test_replay_verify_identical_and_tampered_artifact(tmp_path):
    runs, run_id = _committed_run(tmp_path)
    rep = replay_verify(runs, run_id, _rerun_ok)
    assert rep["identical"] and not rep["meta_problems"], rep

    (runs / run_id / "trades.parquet").write_text("tampered\n")
    rep2 = replay_verify(runs, run_id, _rerun_ok)
    assert not rep2["identical"]
    assert not rep2["files"]["trades.parquet"]["match"]


def test_replay_verify_catches_forged_meta(tmp_path):
    """把 meta.json 的 git_sha 改成伪造值：产物逐字节仍一致，但 run_id
    推导对不上——provenance 伪造必须被检出（Codex 审查 2026-07-25）。"""
    runs, run_id = _committed_run(tmp_path)
    meta_path = runs / run_id / "meta.json"
    meta = json.loads(meta_path.read_text())
    meta["git_sha"] = "forged"
    meta_path.write_bytes(canonical_json_bytes(meta) + b"\n")
    rep = replay_verify(runs, run_id, _rerun_ok)
    assert not rep["identical"]
    assert any("run_id" in p for p in rep["meta_problems"])


# ---------- run_backtest：标准入口端到端 ----------

def test_run_backtest_end_to_end(tmp_path):
    from datetime import UTC, datetime
    from engine.backtest import AccountConfig, Open, RiskConfig, Tick, TickExecutor
    from engine.backtest.engine import BacktestEngine
    from engine.backtest.run import run_backtest
    from engine.clock import load_symbol_clock
    from engine.cost import CostConfig, CostModel
    from engine.registry import SymbolSpec

    spec = SymbolSpec.model_validate({
        "symbol": "TEST", "asset_class": "metal",
        "base_ccy": "XAU", "quote_ccy": "USD", "profit_ccy": "USD", "margin_ccy": "USD",
        "tick_size": 0.01, "tick_value": 1.0, "contract_size": 100,
        "min_lot": 0.01, "lot_step": 0.01, "max_lot": 100.0,
        "stops_level_points": 0, "freeze_level_points": 0,
        "filling_modes": ["IOC"], "account_margin_mode": "hedging",
        "swap": {"mode": "points", "long": -10.0, "short": 5.0,
                 "triple_day": "wednesday",
                 "charge_time": "17:00 America/New_York"},
        "spec_valid_from": "2026-01-01", "broker_aliases": {"ftmo": "TEST"},
        "sessions": [], "structural_events": [], "regime_breaks": [],
        "data_sources": {"tick": {"provider": "dukascopy", "symbol": "TEST",
                                  "start": "2020-01-01"}},
        "market_structure_doc": "docs/market-structure/test.md"})
    cost = CostModel(CostConfig(0.0), swap=spec.swap, tick_value=1.0, tick_size=0.01)
    account = AccountConfig(balance_usd=100_000.0, leverage=100.0)
    executor = TickExecutor(spec, cost, RiskConfig(usd_per_r=100.0), account)
    engine = BacktestEngine(symbol="TEST", executor=executor, account=account,
                            clock=load_symbol_clock("XAUUSD"))

    class BuyOnce:
        params: dict = {}
        declared_state = {"done": False}
        def on_bar(self, ctx, state):
            if not state["done"]:
                state["done"] = True
                return [Open(1, 1.0, ctx.hist[0].close - 1.0, None, "t1")], state
            return [], state

    t0 = int(datetime(2024, 1, 16, 14, 0, tzinfo=UTC).timestamp() * 1000)
    ticks = [Tick(t0 + i * 30_000, 2000.0 + i * 0.1, 2000.05 + i * 0.1)
             for i in range(6)]

    repo, runs = _git_repo(tmp_path), tmp_path / "runs"
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    cfg = {"strategy": "buy_once", "usd_per_r": 100.0}
    led.append({"trial_id": "T-9", "hypothesis_id": "H-001", "stage": "S3",
                "config_hash": config_hash(cfg), "status": "registered"})

    run_id = run_backtest(
        repo_root=repo, runs_dir=runs, ledger=led, trial_id="T-9",
        hypothesis_id="H-001", stage="S3", config=cfg,
        data_manifest_hash="dm", partitions_read=["ticks/TEST/2024/01"],
        seeds={}, engine=engine, ticks=ticks, strategy=BuyOnce())

    final = runs / run_id
    for name in REQUIRED_ARTIFACTS + ("meta.json",):
        assert (final / name).exists(), name
    metrics = json.loads((final / "metrics.json").read_text())
    assert metrics["n_decisions"] == 1 and metrics["n_bars"] >= 2
    meta = json.loads((final / "meta.json").read_text())
    assert meta["partitions_read"] == ["ticks/TEST/2024/01"]
    assert led.latest("T-9")["status"] == "completed"
