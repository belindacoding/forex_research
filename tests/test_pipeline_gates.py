"""M5：run 协议阶段闸门（run-1.5.0）——状态机查询、阶段前置证据、
holdout 分区锁。每条新机制都配拒绝路径（验收要求）。"""

import json
from pathlib import Path

import pytest
from blake3 import blake3

from engine.backtest.run import RunRejected, config_hash, start_run
from engine.ledger import TrialLedger
from engine.pipeline.evidence import evidence_path

from helpers_m5 import (expected_run_id, git_repo, head_sha,
                        seed_paranoid_evidence, seed_status,
                        seed_vector_evidence)

CFG = {"strategy": "ref", "param": 1.5}


def _register(led, trial="T-1", stage="S3", hyp="H-001", cfg=CFG):
    led.append({"trial_id": trial, "hypothesis_id": hyp, "stage": stage,
                "config_hash": config_hash(cfg), "status": "registered"})


def _start(repo, runs, led, **over):
    kw = dict(repo_root=repo, runs_dir=runs, ledger=led, trial_id="T-1",
              hypothesis_id="H-001", stage="S3", config=CFG,
              data_manifest_hash="dm", partitions_read=["p1"], seeds={})
    kw.update(over)
    return start_run(**kw)


# ---------- 状态机查询 ----------

def test_no_pipeline_record_rejected(tmp_path):
    repo = git_repo(tmp_path)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    _register(led)
    with pytest.raises(RunRejected, match="无状态迁移记录"):
        _start(repo, tmp_path / "runs", led)


def test_wrong_status_rejected_no_skip(tmp_path):
    """S4 要求 s3——s1/s2/s4 状态都不放行（不可跳级）。"""
    repo = git_repo(tmp_path)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s1")
    _register(led, stage="S4")
    with pytest.raises(RunRejected, match="不允许 S4|不可跳级"):
        _start(repo, tmp_path / "runs", led, stage="S4")


def test_non_run_stage_rejected_by_state_machine(tmp_path):
    repo = git_repo(tmp_path)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s5")
    _register(led, stage="S6")
    with pytest.raises(RunRejected, match="不产生 run 产物"):
        _start(repo, tmp_path / "runs", led, stage="S6")


# ---------- S3：向量化筛选证据 ----------

def test_s3_requires_vector_evidence(tmp_path):
    repo = git_repo(tmp_path)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s2")
    _register(led)
    with pytest.raises(RunRejected, match="向量化筛选证据"):
        _start(repo, tmp_path / "runs", led)


def test_s3_tampered_evidence_rejected(tmp_path):
    repo = git_repo(tmp_path)
    runs = tmp_path / "runs"
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s2")
    p = seed_vector_evidence(led, runs, "T-1", "H-001")
    _register(led)
    doc = json.loads(p.read_text())
    doc["net_expectation_positive"] = False        # 事后改写证据
    p.write_text(json.dumps(doc, ensure_ascii=False))
    with pytest.raises(RunRejected, match="哈希不符|被改动"):
        _start(repo, runs, led)


def test_s3_with_evidence_passes_gate(tmp_path):
    repo = git_repo(tmp_path)
    runs = tmp_path / "runs"
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s2")
    seed_vector_evidence(led, runs, "T-1", "H-001")
    _register(led)
    ctx = _start(repo, runs, led)          # 闸门全过，进入 run 生命周期
    assert ctx.meta["gate_vector_screen_evidence"]
    ctx.__exit__(RuntimeError, RuntimeError("abort"), None)   # 清理


def test_s3_rejects_negative_cross_hypothesis_and_other_data(tmp_path):
    repo = git_repo(tmp_path)

    negative = TrialLedger(tmp_path / "negative" / "trials.jsonl")
    seed_status(negative, "H-001", "s2")
    seed_vector_evidence(
        negative, tmp_path / "runs-negative", "T-1", "H-001",
        positive=False)
    _register(negative)
    with pytest.raises(RunRejected, match="净期望不为正"):
        _start(repo, tmp_path / "runs-negative", negative)

    cross = TrialLedger(tmp_path / "cross" / "trials.jsonl")
    seed_status(cross, "H-001", "s2")
    seed_status(cross, "H-999", "s2")
    seed_vector_evidence(cross, tmp_path / "runs-cross", "T-1", "H-001")
    _register(cross, hyp="H-999")
    with pytest.raises(RunRejected, match="不能用于"):
        _start(repo, tmp_path / "runs-cross", cross, hypothesis_id="H-999")

    other_data = TrialLedger(tmp_path / "other-data" / "trials.jsonl")
    seed_status(other_data, "H-001", "s2")
    seed_vector_evidence(
        other_data, tmp_path / "runs-data", "T-1", "H-001",
        data_manifest_hash="other")
    _register(other_data)
    with pytest.raises(RunRejected, match="data_manifest_hash"):
        _start(repo, tmp_path / "runs-data", other_data)


# ---------- S4：paranoid 证据绑定 ----------

def test_s4_requires_paranoid_evidence(tmp_path):
    repo = git_repo(tmp_path)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s3")
    _register(led, stage="S4")
    with pytest.raises(RunRejected, match="paranoid"):
        _start(repo, tmp_path / "runs", led, stage="S4")


def test_s4_paranoid_bound_to_sha_and_config(tmp_path):
    repo = git_repo(tmp_path)
    runs = tmp_path / "runs"
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s3")
    sha = head_sha(repo)
    # 绑错 config → 拒
    seed_paranoid_evidence(led, runs, "T-1", "H-001", sha, "not-this-config")
    _register(led, stage="S4")
    with pytest.raises(RunRejected, match="config_hash 与本次 run 不符"):
        _start(repo, runs, led, stage="S4")
    # 绑对 config 但代码变了 → 拒
    led2 = TrialLedger(tmp_path / "ledger2" / "trials.jsonl")
    seed_status(led2, "H-001", "s3")
    seed_paranoid_evidence(led2, runs / "2", "T-1", "H-001",
                           "0" * 40, config_hash(CFG))
    _register(led2, stage="S4")
    with pytest.raises(RunRejected, match="git_sha"):
        _start(repo, runs / "2", led2, stage="S4")
    # 失败报告 → 拒
    led3 = TrialLedger(tmp_path / "ledger3" / "trials.jsonl")
    seed_status(led3, "H-001", "s3")
    seed_paranoid_evidence(led3, runs / "3", "T-1", "H-001", sha,
                           config_hash(CFG), passed=False)
    _register(led3, stage="S4")
    with pytest.raises(RunRejected, match="不通过"):
        _start(repo, runs / "3", led3, stage="S4")
    # 全对 → 过闸
    led4 = TrialLedger(tmp_path / "ledger4" / "trials.jsonl")
    seed_status(led4, "H-001", "s3")
    run_seed_key = expected_run_id(repo, CFG, "dm", ["p1"], "S4")
    seed_paranoid_evidence(led4, runs / "4", "T-1", "H-001", sha,
                           config_hash(CFG), run_seed_key=run_seed_key)
    _register(led4, stage="S4")
    ctx = _start(repo, runs / "4", led4, stage="S4")
    assert ctx.meta["gate_paranoid_evidence"]
    ctx.__exit__(RuntimeError, RuntimeError("abort"), None)


def test_s4_paranoid_bound_to_exact_data_and_seed_identity(tmp_path):
    repo = git_repo(tmp_path)
    sha = head_sha(repo)
    run_seed_key = expected_run_id(repo, CFG, "dm", ["p1"], "S4")

    wrong_window = TrialLedger(tmp_path / "wrong-window" / "trials.jsonl")
    seed_status(wrong_window, "H-001", "s3")
    seed_paranoid_evidence(
        wrong_window, tmp_path / "runs-window", "T-1", "H-001", sha,
        config_hash(CFG), partitions_read=["p2"],
        run_seed_key=run_seed_key)
    _register(wrong_window, stage="S4")
    with pytest.raises(RunRejected, match="partitions_read"):
        _start(repo, tmp_path / "runs-window", wrong_window, stage="S4")

    wrong_seed = TrialLedger(tmp_path / "wrong-seed" / "trials.jsonl")
    seed_status(wrong_seed, "H-001", "s3")
    seed_paranoid_evidence(
        wrong_seed, tmp_path / "runs-seed", "T-1", "H-001", sha,
        config_hash(CFG), run_seed_key="another-run")
    _register(wrong_seed, stage="S4")
    with pytest.raises(RunRejected, match="随机种子身份"):
        _start(repo, tmp_path / "runs-seed", wrong_seed, stage="S4")


# ---------- S5：holdout 解锁引用 ----------

def test_s5_requires_holdout_unlock_and_meta_reference(tmp_path):
    repo = git_repo(tmp_path)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s4")
    _register(led, stage="S5")
    with pytest.raises(RunRejected, match="holdout 解锁"):
        _start(repo, tmp_path / "runs", led, stage="S5")
    led.unlock_holdout("H-001")
    ctx = _start(repo, tmp_path / "runs", led, stage="S5")
    assert "gate_holdout_unlock_ts" in ctx.meta      # S5 run 引用解锁记录
    ctx.__exit__(RuntimeError, RuntimeError("abort"), None)


# ---------- holdout 分区锁 ----------

def _repo_with_holdout_manifest(tmp_path):
    repo = git_repo(tmp_path)
    (repo / "data").mkdir()
    part = "curated/ticks/XAUUSD/2026/07.parquet"
    (repo / "data" / "manifest.json").write_text(json.dumps({
        "version": 1, "files": {part: {"blake3": "x", "size": 1}},
        "manifest_hash": "h",
        "holdout": {"XAUUSD": {"locked_from_ts_utc_ms": 0,
                               "locked_partitions": [part],
                               "declared_on": "2026-07-26"}}}))
    import subprocess
    subprocess.run(["git", "add", "."], cwd=repo, check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-qm", "m"], cwd=repo, check=True,
                   capture_output=True)
    return repo, part


def test_locked_partition_rejected_outside_s5(tmp_path):
    repo, part = _repo_with_holdout_manifest(tmp_path)
    runs = tmp_path / "runs"
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s2")
    seed_vector_evidence(
        led, runs, "T-1", "H-001", partitions_read=[part])
    _register(led)
    with pytest.raises(RunRejected, match="holdout 锁定集"):
        _start(repo, runs, led, partitions_read=[part])


def test_locked_partition_allowed_in_unlocked_s5(tmp_path):
    repo, part = _repo_with_holdout_manifest(tmp_path)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s4")
    _register(led, stage="S5")
    led.unlock_holdout("H-001")
    ctx = _start(repo, tmp_path / "runs", led, stage="S5",
                 partitions_read=[part])
    ctx.__exit__(RuntimeError, RuntimeError("abort"), None)


# ---------- 证据文件缺失 ----------

def test_evidence_ledger_row_without_file_rejected(tmp_path):
    repo = git_repo(tmp_path)
    runs = tmp_path / "runs"
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-001", "s2")
    p = seed_vector_evidence(led, runs, "T-1", "H-001")
    p.unlink()                                     # 文件被删
    _register(led)
    with pytest.raises(RunRejected, match="证据文件缺失"):
        _start(repo, runs, led)
    assert not evidence_path(runs, "H-001", "vector_screen", "T-1").exists()
