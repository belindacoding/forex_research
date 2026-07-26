"""M3 Run 协议测试（§7.5）：run_id 确定性、dirty-tree/未登记/重复拒绝、
原子写入、replay --verify（M3 验收硬条款）。"""

import json
import subprocess
from pathlib import Path

import pytest

from engine.backtest.run import (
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


def test_run_id_sensitivity():
    base = make_run_id("c1", "d1", "g1", "e1")
    assert len(base) == 16
    assert make_run_id("c1", "d1", "g1", "e1") == base
    assert make_run_id("c2", "d1", "g1", "e1") != base
    assert make_run_id("c1", "d2", "g1", "e1") != base


# ---------- 入口强制 ----------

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


def _registered_ledger(tmp_path: Path, config: dict) -> TrialLedger:
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    led.append({"trial_id": "T-1", "hypothesis_id": "H-001", "stage": "S3",
                "config_hash": config_hash(config), "status": "registered"})
    return led


CFG = {"strategy": "ref", "param": 1.5}


def test_unregistered_run_rejected(tmp_path):
    repo = _git_repo(tmp_path)
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")   # 空 ledger
    with pytest.raises(RunRejected, match="未在 ledger 登记"):
        start_run(repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
                  trial_id="T-1", hypothesis_id="H-001", stage="S3",
                  config=CFG, data_manifest_hash="dm")


def test_dirty_tree_rejected(tmp_path):
    repo = _git_repo(tmp_path)
    led = _registered_ledger(tmp_path, CFG)
    (repo / "f.txt").write_text("modified")                   # 弄脏
    with pytest.raises(RunRejected, match="dirty working tree"):
        start_run(repo_root=repo, runs_dir=tmp_path / "runs", ledger=led,
                  trial_id="T-1", hypothesis_id="H-001", stage="S3",
                  config=CFG, data_manifest_hash="dm")


def test_run_commit_atomic_and_duplicate_rejected(tmp_path):
    repo = _git_repo(tmp_path)
    led = _registered_ledger(tmp_path, CFG)
    runs = tmp_path / "runs"

    ctx = start_run(repo_root=repo, runs_dir=runs, ledger=led,
                    trial_id="T-1", hypothesis_id="H-001", stage="S3",
                    config=CFG, data_manifest_hash="dm")
    ctx.path("trades.csv").write_text("a,b\n1,2\n")
    ctx.__exit__(None, None, None)

    final = runs / ctx.run_id
    assert (final / "meta.json").exists()
    assert (final / "config.json").exists()
    assert (final / "trades.csv").exists()
    assert not (runs / ".tmp" / ctx.run_id).exists()
    meta = json.loads((final / "meta.json").read_text())
    assert meta["config_hash"] == config_hash(CFG)
    assert meta["fill_model_version"].startswith("fm-")

    # 同输入 → 同 run_id → 拒绝并指向已有产物
    with pytest.raises(RunRejected, match="已存在"):
        start_run(repo_root=repo, runs_dir=runs, ledger=led,
                  trial_id="T-1", hypothesis_id="H-001", stage="S3",
                  config=CFG, data_manifest_hash="dm")


def test_failed_run_leaves_no_artifact(tmp_path):
    repo = _git_repo(tmp_path)
    led = _registered_ledger(tmp_path, CFG)
    runs = tmp_path / "runs"
    ctx = start_run(repo_root=repo, runs_dir=runs, ledger=led,
                    trial_id="T-1", hypothesis_id="H-001", stage="S3",
                    config=CFG, data_manifest_hash="dm")
    ctx.path("partial.csv").write_text("half")
    ctx.__exit__(RuntimeError, RuntimeError("boom"), None)    # 模拟中途失败
    assert not (runs / ctx.run_id).exists()
    assert not (runs / ".tmp" / ctx.run_id).exists()          # 不留半成品


# ---------- replay --verify ----------

def test_replay_verify_identical_and_tampered(tmp_path):
    repo = _git_repo(tmp_path)
    led = _registered_ledger(tmp_path, CFG)
    runs = tmp_path / "runs"
    ctx = start_run(repo_root=repo, runs_dir=runs, ledger=led,
                    trial_id="T-1", hypothesis_id="H-001", stage="S3",
                    config=CFG, data_manifest_hash="dm")
    ctx.path("trades.csv").write_text("deterministic-output\n")
    ctx.__exit__(None, None, None)

    def rerun(tmp: Path) -> None:
        (tmp / "config.json").write_bytes(canonical_json_bytes(CFG) + b"\n")
        (tmp / "trades.csv").write_text("deterministic-output\n")

    rep = replay_verify(runs, ctx.run_id, rerun)
    assert rep["identical"], rep

    # 篡改产物 → 必须报不一致
    (runs / ctx.run_id / "trades.csv").write_text("tampered\n")
    rep2 = replay_verify(runs, ctx.run_id, rerun)
    assert not rep2["identical"]
    assert not rep2["files"]["trades.csv"]["match"]
