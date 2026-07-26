"""M5 typed evaluator verdict：阈值来自冻结 prereg，观测来自 run artifact。"""

import json
import subprocess
from pathlib import Path

import polars as pl
import pytest

from engine.backtest.run import canonical_json_bytes, config_hash, start_run
from engine.data.store import write_parquet_deterministic
from engine.ledger import TrialLedger
from engine.pipeline.hypothesis import render_template
from engine.pipeline.transitions import TransitionError, transition
from engine.pipeline.verdict import evaluate_stage
from helpers_m5 import git_repo

REPO = Path(__file__).resolve().parents[1]


def _filled_hypothesis(hid: str) -> str:
    text = render_template("market_edge", hid, "XAUUSD")
    replacements = {
        'cell: "<Edge 矩阵单元格，如 SF·T>"': "cell: SF·T",
        "applicable_breaks: []   # 必填：声明适用的 regime break（registry 中已声明的 id）":
            "applicable_breaks: [lbma_electronic]",
        "<一句话可检验命题：谁、在什么时点、因什么被迫交易，价格因此如何偏离。>":
            "定盘参与者的被迫成交造成短窗偏移。",
        "<必填。对手方是谁、为什么他们接受这个成本。填不出来就不要写这个策略。>":
            "必须按基准价完成的商业套保盘承担成本。",
        "<若假设为真，数据必须呈现什么；呈现什么则假设被证伪。>":
            "处理组相对对照组均值差为正。",
        "<针对 applicable_breaks 中每个断点的前后对比方案。>":
            "在 lbma_electronic 前后分别复算同口径效应。",
        "- S2 每组样本量下限：": "- S2 每组样本量下限：20",
        "- S2 效应方向：<positive|negative>": "- S2 效应方向：positive",
        "- S2 显著性阈值：": "- S2 显著性阈值：0.05",
        "- S2 置换次数：<至少 200>": "- S2 置换次数：500",
        "- S2 随机种子：<uint32>": "- S2 随机种子：42",
        "- S3 最少成交信号数：": "- S3 最少成交信号数：20",
        "- 参数搜索空间大小：": "- 参数搜索空间大小：1",
        "- walk-forward 方案：<scheme=anchored; folds=5; "
        "purge_ms=14400000; embargo_trading_days=1>":
            "- walk-forward 方案：scheme=anchored; folds=3; "
            "purge_ms=3600000; embargo_trading_days=1",
        "- S4 walk-forward efficiency 下限：":
            "- S4 walk-forward efficiency 下限：0.5",
        "- S5 holdout 最少成交数：": "- S5 holdout 最少成交数：10",
        "- S5 holdout 衰减允许值：": "- S5 holdout 衰减允许值：0.5",
        "- S6 联合通过率下限：": "- S6 联合通过率下限：0.1",
        "- S6 爆仓率上限：": "- S6 爆仓率上限：0.5",
        "- 提前终止条件：": "- 提前终止条件：任一组样本不足即 inconclusive",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    return text


def _commit_paths(repo: Path, *paths: str) -> None:
    subprocess.run(["git", "add", *paths], cwd=repo, check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=repo, check=True,
                   capture_output=True)


def _s2_run(tmp_path: Path, evaluation: dict):
    repo = git_repo(tmp_path)
    (repo / "symbols").mkdir()
    (repo / "symbols" / "XAUUSD.yaml").write_bytes(
        (REPO / "symbols" / "XAUUSD.yaml").read_bytes())
    (repo / "hypotheses").mkdir()
    hid = "H-901"
    (repo / "hypotheses" / f"{hid}.md").write_text(
        _filled_hypothesis(hid), encoding="utf-8")
    _commit_paths(repo, "symbols", "hypotheses")

    led = TrialLedger(repo / "ledger" / "trials.jsonl")
    transition(repo_root=repo, ledger=led, hypothesis_id=hid, to_status="s1")
    _commit_paths(repo, f"hypotheses/{hid}.md")

    trial_id = "T-S2-1"
    cfg = {"screen": "fixture", "version": 1}
    led.append({"trial_id": trial_id, "hypothesis_id": hid, "stage": "S2",
                "config_hash": config_hash(cfg), "status": "registered"})
    ctx = start_run(
        repo_root=repo, runs_dir=repo / "runs", ledger=led,
        trial_id=trial_id, hypothesis_id=hid, stage="S2", config=cfg,
        data_manifest_hash="manifest-fixture", partitions_read=["fixture"],
        seeds={})
    with ctx:
        n_t = evaluation["n_treatment"]
        n_c = evaluation["n_control"]
        diff = evaluation["observed_diff"]
        write_parquet_deterministic(
            pl.DataFrame({
                "cohort": ["treatment"] * n_t + ["control"] * n_c,
                "value": [diff] * n_t + [0.0] * n_c,
            }),
            ctx.path("screen.parquet"))
        ctx.path("metrics.json").write_bytes(canonical_json_bytes({
            # 故意保留调用方给的 p_value；evaluator 必须忽略并从观测行重算。
            "n_rows": n_t + n_c, "evaluation": evaluation,
        }) + b"\n")
    return repo, led, hid, trial_id, ctx.run_id


@pytest.mark.parametrize(
    ("evaluation", "outcome", "target"),
    [
        ({"n_treatment": 30, "n_control": 30,
          "observed_diff": 0.4, "p_value": 0.01}, "pass", "s2"),
        ({"n_treatment": 30, "n_control": 30,
          "observed_diff": -0.1, "p_value": 0.01}, "reject", "rejected_s2"),
        ({"n_treatment": 5, "n_control": 30,
          "observed_diff": 0.4, "p_value": 0.01},
         "inconclusive", "inconclusive"),
    ],
)
def test_s2_verdict_drives_exact_transition(tmp_path, evaluation, outcome, target):
    repo, led, hid, trial, run_id = _s2_run(tmp_path, evaluation)
    verdict = evaluate_stage(
        repo_root=repo, runs_dir=repo / "runs", ledger=led,
        hypothesis_id=hid, stage="S2", trial_id=trial,
        source_run_id=run_id)
    assert verdict["outcome"] == outcome
    assert verdict["target_status"] == target
    transition(repo_root=repo, ledger=led, hypothesis_id=hid, to_status=target)
    assert led.pipeline_status(hid) == target


def test_pass_verdict_cannot_be_used_for_rejection(tmp_path):
    repo, led, hid, trial, run_id = _s2_run(tmp_path, {
        "n_treatment": 30, "n_control": 30,
        "observed_diff": 0.4, "p_value": 0.01,
    })
    evaluate_stage(
        repo_root=repo, runs_dir=repo / "runs", ledger=led,
        hypothesis_id=hid, stage="S2", trial_id=trial,
        source_run_id=run_id)
    with pytest.raises(TransitionError, match="目标|不匹配"):
        transition(repo_root=repo, ledger=led, hypothesis_id=hid,
                   to_status="rejected_s2")
    assert led.pipeline_status(hid) == "s1"


def test_source_run_tamper_after_verdict_rejected(tmp_path):
    repo, led, hid, trial, run_id = _s2_run(tmp_path, {
        "n_treatment": 30, "n_control": 30,
        "observed_diff": 0.4, "p_value": 0.01,
    })
    evaluate_stage(
        repo_root=repo, runs_dir=repo / "runs", ledger=led,
        hypothesis_id=hid, stage="S2", trial_id=trial,
        source_run_id=run_id)
    metrics = repo / "runs" / run_id / "metrics.json"
    doc = json.loads(metrics.read_text())
    doc["evaluation"]["p_value"] = 0.9
    metrics.write_text(json.dumps(doc))
    with pytest.raises(TransitionError, match="source run.*被改动"):
        transition(repo_root=repo, ledger=led, hypothesis_id=hid,
                   to_status="s2")


def test_verdict_file_tamper_rejected(tmp_path):
    repo, led, hid, trial, run_id = _s2_run(tmp_path, {
        "n_treatment": 30, "n_control": 30,
        "observed_diff": 0.4, "p_value": 0.01,
    })
    verdict = evaluate_stage(
        repo_root=repo, runs_dir=repo / "runs", ledger=led,
        hypothesis_id=hid, stage="S2", trial_id=trial,
        source_run_id=run_id)
    path = Path(verdict["evidence_path"])
    doc = json.loads(path.read_text())
    doc["target_status"] = "rejected_s2"
    path.write_text(json.dumps(doc))
    with pytest.raises(TransitionError, match="哈希不符|被改动"):
        transition(repo_root=repo, ledger=led, hypothesis_id=hid,
                   to_status="s2")
