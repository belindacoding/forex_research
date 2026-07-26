"""M5 测试共用夹具：tmp git 仓库、流水线状态播种、证据播种、最小产物。

新契约（run-1.4.0）下 start_run 需要：hypothesis 的 ledger 权威状态
允许该 stage + 阶段前置证据。测试经**引擎正规 API**播种这些前置
（record_transition 走不了跳级——用直接 append 造既成事实是 ledger
runtime 角色内的合法动作，等价于历史上按序完成过各阶段）。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from engine.ledger import TrialLedger
from engine.pipeline.evidence import write_evidence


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


def seed_status(led: TrialLedger, hypothesis_id: str, status: str) -> None:
    """把 hypothesis 的 ledger 权威状态直接置为 status（测试播种）。"""
    led.append({"trial_id": f"pipeline:{hypothesis_id}",
                "hypothesis_id": hypothesis_id, "stage": status,
                "config_hash": "-", "status": "transition"})


def seed_vector_evidence(led: TrialLedger, runs_dir: Path, trial_id: str,
                         hypothesis_id: str) -> Path:
    return write_evidence(
        runs_dir=runs_dir, ledger=led, trial_id=trial_id,
        hypothesis_id=hypothesis_id, stage="S3", kind="vector_screen",
        payload={"n_signals": 1, "net_expectation_positive": True,
                 "vectorized_version": "vec-test"})


def seed_paranoid_evidence(led: TrialLedger, runs_dir: Path, trial_id: str,
                           hypothesis_id: str, git_sha: str,
                           run_config_hash: str, passed: bool = True) -> Path:
    return write_evidence(
        runs_dir=runs_dir, ledger=led, trial_id=trial_id,
        hypothesis_id=hypothesis_id, stage="S4", kind="paranoid",
        payload={"passed": passed, "git_sha": git_sha,
                 "run_config_hash": run_config_hash, "n_probes": 4,
                 "deterministic": True, "violations": []})


def head_sha(repo: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                          capture_output=True, text=True,
                          check=True).stdout.strip()
