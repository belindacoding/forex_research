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


def test_run_id_sensitivity_including_seeds_partitions_stage():
    base = make_run_id("c1", "d1", "g1", "e1", {"python": 42}, ["p1", "p2"], "S3")
    assert len(base) == 16
    assert make_run_id("c1", "d1", "g1", "e1", {"python": 42}, ["p2", "p1"], "S3") == base
    assert make_run_id("c2", "d1", "g1", "e1", {"python": 42}, ["p1", "p2"], "S3") != base
    assert make_run_id("c1", "d1", "g1", "e1", {"python": 43}, ["p1", "p2"], "S3") != base
    # 实际分区集合与 stage 均进 run_id（Codex 四审/五审）
    assert make_run_id("c1", "d1", "g1", "e1", {"python": 42}, ["p1"], "S3") != base
    assert make_run_id("c1", "d1", "g1", "e1", {"python": 42}, ["p1", "p2"], "S4") != base


def test_tick_partitions_must_match_config_symbol():
    from engine.backtest.run import validate_tick_partitions

    validate_tick_partitions(
        ["curated/ticks/XAUUSD/2026/07.parquet"], "XAUUSD")
    with pytest.raises(RunRejected, match="config.symbol"):
        validate_tick_partitions(
            ["curated/ticks/EURUSD/2026/07.parquet"], "XAUUSD")
    with pytest.raises(RunRejected, match="不得为空"):
        validate_tick_partitions([], "XAUUSD")
    with pytest.raises(RunRejected, match="重复"):
        validate_tick_partitions(
            ["curated/ticks/XAUUSD/2026/07.parquet"] * 2, "XAUUSD")


def test_seeds_actually_applied():
    """seeds 必须真实施加到随机源，缺省也从 run 身份派生——同一 run
    身份必然同一随机序列（Codex 四审：旧实现 seeds 只是标签）。"""
    import random
    from engine.backtest.run import apply_seeds
    eff1 = apply_seeds({"python": 42}, "00000000000000aa")
    seq1 = [random.random() for _ in range(3)]
    apply_seeds({"python": 42}, "00000000000000aa")
    assert [random.random() for _ in range(3)] == seq1
    # 未显式给种子：从 run_id 派生，仍然确定
    eff2 = apply_seeds({}, "00000000000000aa")
    seq2 = [random.random() for _ in range(3)]
    apply_seeds({}, "00000000000000aa")
    assert [random.random() for _ in range(3)] == seq2
    assert eff1["python"] == 42 and eff2["python"] != 42
    with pytest.raises(RunRejected, match="未知随机源"):
        apply_seeds({"torch": 1}, "00000000000000aa")


def test_macro_point_in_time_ignores_late_revision_of_older_event():
    import polars as pl
    from engine.backtest.run import macro_series_from_frames
    from engine.data.macro import MACRO_SCHEMA

    frame = pl.DataFrame({
        "event_time": [100, 200, 100, 200],
        "available_at": [10, 20, 30, 40],
        "ingested_at": [10, 20, 30, 40],
        "vintage": ["v1", "v1", "v2", "v2"],
        "value": [1.0, 2.0, 9.0, 3.0],
    }, schema=MACRO_SCHEMA)
    available, values = macro_series_from_frames({"x": frame})["x"]
    assert available.tolist() == [10, 20, 40]
    assert values.tolist() == [1.0, 2.0, 3.0]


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
    (repo / ".gitignore").write_text("__pycache__/\n")   # 导入策略模块会产生缓存
    g("add", "."), g("commit", "-qm", "init")
    return repo


CFG = {"strategy": "ref", "param": 1.5}


def _register(led: TrialLedger, trial="T-1", cfg=CFG) -> None:
    led.append({"trial_id": trial, "hypothesis_id": "H-001", "stage": "S3",
                "config_hash": config_hash(cfg), "status": "registered"})


def _ledger(tmp_path: Path) -> TrialLedger:
    """M5 契约同步（run-1.9.0）：S3 run 需要 hypothesis 状态 s2 +
    同 trial 向量化筛选证据（m5-backlog 1）——夹具随契约播种前置。"""
    from helpers_m5 import seed_status, seed_vector_evidence
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s2")
    seed_vector_evidence(led, tmp_path / "runs", "T-1", "H-001")
    _register(led)
    return led


def _start(repo, runs, led, **over):
    kw = dict(repo_root=repo, runs_dir=runs, ledger=led, trial_id="T-1",
              hypothesis_id="H-001", stage="S3", config=CFG,
              data_manifest_hash="dm", partitions_read=["p1"], seeds={})
    kw.update(over)
    return start_run(**kw)


def _fill_dir(d: Path) -> None:
    """写入 schema 正确且字节确定的最小产物集（列集合校验生效后，
    单列杂表也不能冒充产物）。"""
    import polars as pl
    from engine.backtest.artifacts import (_ACCT_SCHEMA, _DEC_SCHEMA,
                                           _EQ_SCHEMA, _TRD_SCHEMA)
    from engine.data.store import write_parquet_deterministic
    # M4 三审裁定：account_events 升五列事件路径；四审起产物校验要求
    # account_events 非空且首行为开局基准行（此段随契约同步更新）
    schemas = {"decisions.parquet": _DEC_SCHEMA, "trades.parquet": _TRD_SCHEMA,
               "equity.parquet": _EQ_SCHEMA, "account_events.parquet": _ACCT_SCHEMA}
    for name, schema in schemas.items():
        if name == "account_events.parquet":
            df = pl.DataFrame({"ts_utc_ms": [0], "balance_micro_usd": [1],
                               "equity_micro_usd": [1], "open_fill_count": [0],
                               "open_position_count": [0]}, schema=schema)
        else:
            df = pl.DataFrame(schema=schema)
        write_parquet_deterministic(df, d / name)
    (d / "metrics.json").write_text(
        '{"n_bars":0,"n_decisions":0,"n_trades":0}\n')


def _write_artifacts(ctx) -> None:
    _fill_dir(ctx.tmp_dir)                        # config.yaml 由 start_run 写


# ---------- 入口强制 ----------

def test_gate_context_cannot_be_constructed_directly(tmp_path):
    with pytest.raises(RunRejected, match="不得直接构造"):
        RunContext("x", tmp_path, {}, TrialLedger(tmp_path / "l.jsonl"))


def test_unregistered_and_wrong_binding_rejected(tmp_path):
    # M5 契约同步：闸门（状态/证据）先于登记检查——播种前置后
    # 未登记仍必须被拒（铁律 4 断言不变）
    from helpers_m5 import seed_status, seed_vector_evidence
    repo = _git_repo(tmp_path)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s2")
    seed_vector_evidence(led, tmp_path / "runs", "T-1", "H-001")
    with pytest.raises(RunRejected, match="未登记"):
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
    # 登记已被消耗：换 seeds（新 run_id，绕开查重）仍然不得再跑
    with pytest.raises(RunRejected, match="未登记|已被消耗"):
        _start(repo, runs, led, seeds={"python": 1})
    # 同输入 → 同 run_id → 在消费登记**之前**被查重拒绝（登记不受损，
    # Codex 四审：旧顺序会让新登记永久停在 running）
    _register(led)
    with pytest.raises(RunRejected, match="已存在"):
        _start(repo, runs, led)
    assert led.latest("T-1")["status"] == "registered"   # 登记未被消耗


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
    _fill_dir(tmp)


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


# ---------- run_backtest：标准入口端到端（config 构造引擎 + manifest 绑定数据） ----------

def _make_repo_with_data(tmp_path):
    """tmp git 仓库 + XAUUSD 风格 RunConfig 所需的 manifest 登记数据。"""
    from datetime import UTC, datetime
    import polars as pl
    from engine.data.store import update_manifest, write_parquet_deterministic

    repo = _git_repo(tmp_path)
    # 真实 registry（2026-07-25 已全部核实，executor fail-closed 可通过）
    real_yaml = Path(__file__).resolve().parents[1] / "symbols" / "XAUUSD.yaml"
    (repo / "symbols").mkdir()
    (repo / "symbols" / "XAUUSD.yaml").write_bytes(real_yaml.read_bytes())
    t0 = int(datetime(2024, 1, 16, 14, 0, tzinfo=UTC).timestamp() * 1000)
    df = pl.DataFrame({
        "ts_utc_ms": [t0 + i * 30_000 for i in range(6)],
        "bid": [2000.0 + i * 0.1 for i in range(6)],
        "ask": [2000.05 + i * 0.1 for i in range(6)],
    })
    part = "curated/ticks/XAUUSD/2024/01.parquet"
    fpath = repo / "data" / part
    fpath.parent.mkdir(parents=True)
    write_parquet_deterministic(df, fpath)
    update_manifest({part: fpath}, path=repo / "data" / "manifest.json",
                    base_dir=repo / "data")
    from helpers_m5 import declare_sample_in_scope
    declare_sample_in_scope(repo)
    import subprocess
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "data"], cwd=repo, check=True,
                   capture_output=True)
    return repo, part


_STRAT_MODULE = '''
from engine.backtest import Open

def buy_once_factory(params):
    class BuyOnce:
        params_spec = {}
        declared_state = {"done": False}
        def on_bar(self, ctx, state):
            if not state["done"]:
                state["done"] = True
                return [Open(1, params.get("size_r", 1.0),
                             ctx.hist[0].close - 1.0, None, "t1")], state
            return [], state
    return BuyOnce()
'''


def _install_strategy(repo: Path, monkeypatch) -> str:
    """把策略模块写进 tmp 仓库（resolve_factory 强制模块位于仓库内）。"""
    import subprocess
    name = f"crucible_test_strat_{repo.parent.name[-8:]}"
    (repo / f"{name}.py").write_text(_STRAT_MODULE)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "strat"], cwd=repo, check=True,
                   capture_output=True)
    monkeypatch.syspath_prepend(str(repo))
    return f"{name}:buy_once_factory"


def _run_cfg(strategy_name: str):
    from engine.backtest.run import RunConfig
    return RunConfig(symbol="XAUUSD", usd_per_r=100.0, balance_usd=100_000.0,
                     leverage=100.0, commission_per_side_usd_per_lot=0.0,
                     strategy_name=strategy_name,
                     strategy_params={"size_r": 1.0})


def test_run_backtest_end_to_end(tmp_path, monkeypatch):
    from engine.backtest.run import run_backtest
    from helpers_m5 import seed_status, seed_vector_evidence
    repo, part = _make_repo_with_data(tmp_path)
    cfg = _run_cfg(_install_strategy(repo, monkeypatch))
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    manifest = json.loads((repo / "data" / "manifest.json").read_text())
    # M5 契约同步：S3 前置（状态 s2 + 向量化证据）
    seed_status(led, "H-001", "s2")
    seed_vector_evidence(
        led, tmp_path / "runs", "T-9", "H-001",
        data_manifest_hash=manifest["manifest_hash"],
        partitions_read=[part],
        run_config_hash=config_hash(cfg.canonical()))
    led.append({"trial_id": "T-9", "hypothesis_id": "H-001", "stage": "S3",
                "config_hash": config_hash(cfg.canonical()),
                "status": "registered"})
    runs = tmp_path / "runs"
    run_id = run_backtest(
        repo_root=repo, runs_dir=runs, ledger=led, trial_id="T-9",
        hypothesis_id="H-001", stage="S3", config=cfg, partitions=[part])
    final = runs / run_id
    for name in REQUIRED_ARTIFACTS + ("meta.json",):
        assert (final / name).exists() and (final / name).stat().st_size > 0, name
    metrics = json.loads((final / "metrics.json").read_text())
    assert metrics["n_decisions"] == 1 and metrics["n_bars"] >= 2
    meta = json.loads((final / "meta.json").read_text())
    assert meta["partitions_read"] == [part]
    # data_manifest_hash 来自 manifest 本体，不是调用方口头值
    assert meta["data_manifest_hash"] == manifest["manifest_hash"]
    assert led.latest("T-9")["status"] == "completed"


def test_run_backtest_rejects_tampered_partition(tmp_path, monkeypatch):
    """分区文件被改动（与 manifest 哈希不符）→ 拒绝运行——ticks 真实来源
    由 manifest 绑定（Codex 三审 2026-07-25）。"""
    from engine.backtest.run import run_backtest
    from helpers_m5 import commit_all, seed_status, seed_vector_evidence
    repo, part = _make_repo_with_data(tmp_path)
    cfg = _run_cfg(_install_strategy(repo, monkeypatch))
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    manifest = json.loads((repo / "data" / "manifest.json").read_text())
    seed_status(led, "H-001", "s2")                    # M5 契约同步
    seed_vector_evidence(
        led, tmp_path / "runs", "T-9", "H-001",
        data_manifest_hash=manifest["manifest_hash"],
        partitions_read=[part],
        run_config_hash=config_hash(cfg.canonical()))
    led.append({"trial_id": "T-9", "hypothesis_id": "H-001", "stage": "S3",
                "config_hash": config_hash(cfg.canonical()),
                "status": "registered"})
    (repo / "data" / part).write_bytes(b"tampered")
    commit_all(repo, "tampered data with stale manifest")
    with pytest.raises(RunRejected, match="manifest 哈希不符"):
        run_backtest(repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
                     trial_id="T-9", hypothesis_id="H-001", stage="S3",
                     config=cfg, partitions=[part])
    assert led.latest("T-9")["status"] == "failed"


def test_concurrent_registration_consumed_once(tmp_path):
    """并发复现（Codex 三审）：同一条登记在 barrier 并发下只能启动一个
    context——检查与消费在 ledger 锁内原子完成。"""
    import threading
    repo, led, runs = _git_repo(tmp_path), _ledger(tmp_path), tmp_path / "runs"
    barrier = threading.Barrier(2)
    outcomes = []

    def attempt():
        barrier.wait()
        try:
            ctx = _start(repo, runs, led)
            outcomes.append(("ok", ctx))
        except RunRejected as e:
            outcomes.append(("rejected", str(e)))

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    [t.start() for t in threads], [t.join() for t in threads]
    kinds = sorted(k for k, _ in outcomes)
    assert kinds == ["ok", "rejected"], outcomes
    statuses = [e["status"] for e in led.entries() if e["trial_id"] == "T-1"]
    assert statuses == ["registered", "running"]      # 只消耗一次


def test_corrupt_ledger_cannot_authorize_run(tmp_path):
    """内部断链的 ledger 不得授权运行（Codex 三审：旧实现只验尾行）。"""
    repo, led, runs = _git_repo(tmp_path), _ledger(tmp_path), tmp_path / "runs"
    _register(led)                                     # 两行，篡改第一行
    lines = (led.path).read_text().splitlines()
    doctored = json.loads(lines[0])
    doctored["status"] = "completed"
    lines[0] = json.dumps(doctored, ensure_ascii=False, sort_keys=True)
    led.path.write_text("\n".join(lines) + "\n")
    with pytest.raises(RunRejected):
        _start(repo, runs, led)


# ---------- Codex 四审回归（2026-07-25） ----------

def test_fake_parquet_rejected_at_commit(tmp_path):
    """文本冒充 .parquet 不能 completed——产物格式可解析校验。"""
    repo, led, runs = _git_repo(tmp_path), _ledger(tmp_path), tmp_path / "runs"
    ctx = _start(repo, runs, led)
    _fill_dir(ctx.tmp_dir)
    ctx.path("trades.parquet").write_text("i am not parquet\n")
    with pytest.raises(RunRejected, match="校验失败|不可解析"):
        ctx.__exit__(None, None, None)
    assert led.latest("T-1")["status"] == "failed"


def test_stage_whitelist(tmp_path):
    # M5 契约同步：字符串集合白名单升级为状态机查询（m5-backlog 1），
    # 断言语义不变（S8 不产生 run 产物）、报错措辞随契约更新
    repo, led, runs = _git_repo(tmp_path), _ledger(tmp_path), tmp_path / "runs"
    with pytest.raises(RunRejected, match="不产生 run 产物"):
        _start(repo, runs, led, stage="S8")


def test_runconfig_rejects_nan_and_forged_version():
    from engine.backtest.run import RunConfig
    from pydantic import ValidationError
    base = dict(symbol="XAUUSD", usd_per_r=100.0, balance_usd=1e5,
                leverage=100.0, commission_per_side_usd_per_lot=0.0,
                strategy_name="m:f")
    with pytest.raises(ValidationError, match="有限数|greater than"):
        RunConfig(**{**base, "balance_usd": float("nan")})
    with pytest.raises(ValidationError, match="有限数|greater than"):
        RunConfig(**{**base, "commission_per_side_usd_per_lot": float("nan")})
    with pytest.raises(ValidationError, match="有限数"):
        RunConfig(**{**base, "usd_per_r": float("inf")})   # inf 过 gt=0，被 _finite 拦
    with pytest.raises(ValidationError, match="不可伪造"):
        RunConfig(**{**base, "fill_model_version": "fm-forged"})
    with pytest.raises(ValidationError, match="market 与 stop"):
        RunConfig(**{**base, "slippage_k": {"market": 0.1}})


def test_replay_binds_ledger_row(tmp_path):
    """meta 的 trial/stage 被篡改 → 与 ledger completed 行不符，检出。"""
    repo, led, runs = _git_repo(tmp_path), _ledger(tmp_path), tmp_path / "runs"
    with _start(repo, runs, led) as ctx:
        _write_artifacts(ctx)
    meta_path = runs / ctx.run_id / "meta.json"
    meta = json.loads(meta_path.read_text())
    meta["stage"] = "S8"
    meta_path.write_bytes(canonical_json_bytes(meta) + b"\n")
    rep = replay_verify(runs, ctx.run_id, _rerun_ok, ledger=led)
    assert any("stage" in p for p in rep["meta_problems"])
    assert not rep["identical"]


# ---------- Codex 五审回归（2026-07-25） ----------

def test_strategy_params_nested_nan_rejected():
    from engine.backtest.run import RunConfig
    from pydantic import ValidationError
    base = dict(symbol="XAUUSD", usd_per_r=100.0, balance_usd=1e5,
                leverage=100.0, commission_per_side_usd_per_lot=0.0,
                strategy_name="m:f")
    with pytest.raises(ValidationError, match="非有限数"):
        RunConfig(**{**base, "strategy_params": {"a": {"b": [1.0, float("nan")]}}})
    with pytest.raises(ValidationError, match="不可序列化"):
        RunConfig(**{**base, "strategy_params": {"a": object()}})


def test_resolve_factory_outside_repo_rejected(tmp_path):
    from engine.backtest.run import resolve_factory
    repo = _git_repo(tmp_path)
    with pytest.raises(RunRejected, match="不在仓库内"):
        resolve_factory("json:loads", repo_root=repo)      # stdlib 在仓库外


def test_tick_stream_detects_swap_after_check(tmp_path, monkeypatch):
    """TOCTOU：manifest 校验后、读取前替换分区文件——流式读取按同一份
    字节验哈希，替换必被检出（Codex 五审 2026-07-25）。"""
    from engine.backtest.run import _load_ticks_bound
    repo, part = _make_repo_with_data(tmp_path)
    stream, _ = _load_ticks_bound(repo, [part])
    (repo / "data" / part).write_bytes(b"swapped-after-check")
    with pytest.raises(RunRejected, match="读取时与 manifest 哈希不符"):
        next(iter(stream))


def test_git_recheck_before_commit(tmp_path):
    """运行期间弄脏工作区 → 提交被拒，产物不落盘（Codex 五审）。"""
    repo, led, runs = _git_repo(tmp_path), _ledger(tmp_path), tmp_path / "runs"
    ctx = _start(repo, runs, led)
    _write_artifacts(ctx)
    (repo / "f.txt").write_text("mutated-during-run")
    with pytest.raises(RunRejected, match="dirty working tree"):
        ctx.__exit__(None, None, None)
    assert not (runs / ctx.run_id).exists()
    assert led.latest("T-1")["status"] == "failed"


# ---------- A′ punch list 回归（人工裁定 2026-07-25） ----------

def test_cli_run_and_replay_with_in_repo_ledger(tmp_path, monkeypatch):
    """真实生产布局端到端：ledger 在仓库内 + 官方 CLI run + replay --verify。
    复现并封死 A′ 第 1 项：消费登记写 ledger 不得把 run 判为 dirty。"""
    from engine import cli
    from helpers_m5 import seed_status, seed_vector_evidence
    repo, part = _make_repo_with_data(tmp_path)
    strategy_name = _install_strategy(repo, monkeypatch)
    cfg = _run_cfg(strategy_name)
    monkeypatch.setenv("CRUCIBLE_REPO_ROOT", str(repo))

    led = TrialLedger(repo / "ledger" / "trials.jsonl")   # 仓库内 ledger
    manifest = json.loads((repo / "data" / "manifest.json").read_text())
    seed_status(led, "H-001", "s2")                       # M5 契约同步
    seed_vector_evidence(
        led, repo / "runs", "T-cli", "H-001",
        data_manifest_hash=manifest["manifest_hash"],
        partitions_read=[part],
        run_config_hash=config_hash(cfg.canonical()))
    led.append({"trial_id": "T-cli", "hypothesis_id": "H-001", "stage": "S3",
                "config_hash": config_hash(cfg.canonical()),
                "status": "registered"})

    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps(cfg.canonical()))
    rc = cli.main(["run", "--config", str(cfg_file), "--trial-id", "T-cli",
                   "--hypothesis-id", "H-001", "--stage", "S3",
                   "--partitions", part])
    assert rc == 0
    completed = [e for e in led.entries() if e["status"] == "completed"]
    assert len(completed) == 1
    run_id = completed[0]["run_id"]
    assert (repo / "runs" / run_id / "meta.json").exists()
    # replay --verify 全链路（含 ledger 链验证与 completed 行绑定）
    assert cli.main(["replay", run_id, "--verify"]) == 0


def test_invalid_seed_value_rejected_before_consumption(tmp_path):
    """A′ 第 2 项：seed 值域非法必须在消费登记前拒绝，不留永久 running。"""
    repo, led, runs = _git_repo(tmp_path), _ledger(tmp_path), tmp_path / "runs"
    for bad in ({"numpy": -1}, {"python": 2 ** 32}, {"python": True},
                {"python": "42"}):
        with pytest.raises(RunRejected, match="uint32|整数"):
            _start(repo, runs, led, seeds=bad)
    assert led.latest("T-1")["status"] == "registered"     # 登记未被消耗


def test_tick_rejects_nan_nonpositive_and_negative_spread():
    """A′ 第 4 项：执行器 fail closed——Bid>Ask 会制造买入价格改善。"""
    from engine.backtest import Tick
    with pytest.raises(ValueError, match="负 spread"):
        Tick(0, 2000.00, 1999.95)
    with pytest.raises(ValueError, match="必须为正"):
        Tick(0, float("nan"), 2000.0)
    with pytest.raises(ValueError, match="必须为正"):
        Tick(0, -1.0, 2000.0)
    with pytest.raises(ValueError, match="inf"):
        Tick(0, 2000.0, float("inf"))
    Tick(0, 2000.0, 2000.0)                                # 零点差合法
