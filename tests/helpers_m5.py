"""M5 测试共用夹具：tmp git 仓库、流水线状态播种、证据播种、最小产物。

新契约（run-1.9.0）下 start_run 需要：hypothesis 的 ledger 权威状态
允许该 stage + 阶段前置证据。测试经**引擎正规 API**播种这些前置
（record_transition 走不了跳级——用直接 append 造既成事实是 ledger
runtime 角色内的合法动作，等价于历史上按序完成过各阶段）。
"""

from __future__ import annotations

import json
import subprocess
from datetime import date
from pathlib import Path

from blake3 import blake3

from engine.backtest.run import (canonical_json_bytes, config_hash,
                                 env_manifest, git_state, make_run_id)
from engine.ledger import TrialLedger
from engine.pipeline.evidence import write_evidence
from engine.stats.holdout import declare_holdout


def git_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()

    def g(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    g("init", "-q")
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    (repo / "f.txt").write_text("x")
    (repo / ".gitignore").write_text("__pycache__/\n")
    g("add", "."), g("commit", "-qm", "init")
    return repo


def commit_all(repo: Path, msg: str = "wip") -> None:
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", msg], cwd=repo, check=True,
                   capture_output=True)


def seed_status(led: TrialLedger, hypothesis_id: str, status: str, *,
                support_config_hash: str = "-") -> None:
    """把 hypothesis 的 ledger 权威状态直接置为 status（测试播种）。"""
    if status == "s4":
        # S5 adversary 必须能追溯当前 s4 的支撑 run；正规历史中该 completed
        # 行位于 s4 transition 之前，测试夹具也保持这一形状。
        led.append({"trial_id": f"T-support-{hypothesis_id}-S4",
                    "hypothesis_id": hypothesis_id, "stage": "S4",
                    "config_hash": support_config_hash, "status": "completed",
                    "run_id": f"r-support-{hypothesis_id}-S4"})
    led.append({"trial_id": f"pipeline:{hypothesis_id}",
                "hypothesis_id": hypothesis_id, "stage": status,
                "config_hash": "-", "status": "transition"})


def seed_typed_verdict(
        led: TrialLedger, hypothesis_id: str, stage: str, target_status: str,
        *, source_trial_id: str, source_run_id: str,
        prereg_hash: str = "pre", runs_dir: Path | None = None,
        reason_code: str | None = None,
        requires_completed_run: bool = True) -> None:
    """经正规 evidence API 播种一份与 completed run 精确绑定的 verdict。"""
    outcome = ("pass" if target_status == f"s{stage[1:]}"
               else "inconclusive" if target_status == "inconclusive"
               else "revise" if target_status == "s3" and stage == "S6"
               else "reject")
    bindings = {
        "current_status": led.pipeline_status(hypothesis_id),
        "target_status": target_status,
        "prereg_hash": prereg_hash,
        "outcome": outcome,
        "requires_completed_run": requires_completed_run,
        "source_trial_id": source_trial_id,
        "source_run_id": source_run_id,
        "source_artifact_hash": "artifact",
        "reason_code": reason_code,
    }
    if runs_dir is None:
        led.record_evidence(
            trial_id=source_trial_id, hypothesis_id=hypothesis_id,
            stage=stage, kind="verdict", path="dummy.json",
            content_hash="verdict", bindings=bindings)
        return
    from engine.pipeline.evidence import write_evidence
    from engine.pipeline.verdict import run_artifact_hash
    source = Path(runs_dir) / source_run_id
    source.mkdir(parents=True, exist_ok=True)
    (source / "artifact.bin").write_bytes(b"test-artifact")
    bindings["source_artifact_hash"] = run_artifact_hash(source)
    write_evidence(
        runs_dir=runs_dir, ledger=led, trial_id=source_trial_id,
        hypothesis_id=hypothesis_id, stage=stage, kind="verdict",
        payload=dict(bindings), ledger_bindings=bindings)


def seed_adversary_evidence(
        led: TrialLedger, runs_dir: Path, trial_id: str,
        hypothesis_id: str, *, fatal: bool = False) -> None:
    """为 S5 gate 播种绑定当前 s4 支撑 run 的 adversary 证据。"""
    from engine.pipeline.evidence import write_evidence
    from engine.pipeline.verdict import (_supporting_run_for_status,
                                         run_artifact_hash)
    supporting = _supporting_run_for_status(led, hypothesis_id, "s4")
    source = Path(runs_dir) / supporting["run_id"]
    source.mkdir(parents=True, exist_ok=True)
    (source / "artifact.bin").write_bytes(b"s4-source")
    write_evidence(
        runs_dir=runs_dir, ledger=led, trial_id=trial_id,
        hypothesis_id=hypothesis_id, stage="S5", kind="adversary",
        payload={
            "source_run_id": supporting["run_id"],
            "source_artifact_hash": run_artifact_hash(source),
            "fatal_objection": fatal,
            "findings": ["fatal"] if fatal else [],
        })


def seed_vector_evidence(led: TrialLedger, runs_dir: Path, trial_id: str,
                         hypothesis_id: str, *,
                         data_manifest_hash: str = "dm",
                         partitions_read: tuple[str, ...] | list[str] = ("p1",),
                         positive: bool = True,
                         run_config_hash: str | None = None) -> Path:
    if run_config_hash is None:
        run_config_hash = config_hash({"strategy": "ref", "param": 1.5})
    return write_evidence(
        runs_dir=runs_dir, ledger=led, trial_id=trial_id,
        hypothesis_id=hypothesis_id, stage="S3", kind="vector_screen",
        payload={"n_signals": 1, "net_expectation_positive": positive,
                 "vectorized_version": "vec-test",
                 "run_config_hash": run_config_hash,
                 "data_manifest_hash": data_manifest_hash,
                 "partitions_read": list(partitions_read)})


def seed_paranoid_evidence(led: TrialLedger, runs_dir: Path, trial_id: str,
                           hypothesis_id: str, git_sha: str,
                           run_config_hash: str, passed: bool = True, *,
                           data_manifest_hash: str = "dm",
                           partitions_read: tuple[str, ...] | list[str] = ("p1",),
                           run_seed_key: str = "not-this-run") -> Path:
    return write_evidence(
        runs_dir=runs_dir, ledger=led, trial_id=trial_id,
        hypothesis_id=hypothesis_id, stage="S4", kind="paranoid",
        payload={"passed": passed, "git_sha": git_sha,
                 "run_config_hash": run_config_hash, "n_probes": 4,
                 "deterministic": True, "violations": [],
                 "data_manifest_hash": data_manifest_hash,
                 "partitions_read": list(partitions_read),
                 "run_seed_key": run_seed_key})


def expected_run_id(repo: Path, config: dict, data_manifest_hash: str,
                    partitions: list[str], stage: str,
                    seeds: dict | None = None) -> str:
    """按生产 run 协议推导测试所需的证据绑定身份。"""
    seeds = seeds or {}
    env_hash = blake3(canonical_json_bytes(env_manifest(repo))).hexdigest()
    return make_run_id(config_hash(config), data_manifest_hash,
                       git_state(repo), env_hash, seeds, partitions, stage)


def declare_sample_in_scope(repo: Path, symbol: str = "XAUUSD",
                            locked_from: date = date(2025, 1, 1)) -> None:
    """为临时测试数据显式声明样本内/holdout 边界。

    测试样本均早于默认边界；生产闸门对缺声明的 symbol 会保守锁住最近
    12 个月，因此夹具必须像真实数据摄取流程一样明确声明。
    """
    path = repo / "data" / "manifest.json"
    manifest = json.loads(path.read_text())
    declare_holdout(manifest, symbol, locked_from, date.today())
    path.write_text(json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                               indent=2) + "\n")


def head_sha(repo: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                          capture_output=True, text=True,
                          check=True).stdout.strip()
