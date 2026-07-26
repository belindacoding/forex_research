"""Approved ECR-001: S1-bound segmented S2 typed verdicts."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import polars as pl
import pytest

from engine.backtest.run import (canonical_json_bytes, config_hash,
                                 replay_verify, start_run)
from engine.data.store import write_parquet_deterministic
from engine.ledger import TrialLedger
from engine.pipeline.transitions import transition
from engine.pipeline.verdict import VerdictError, evaluate_stage
from helpers_m5 import git_repo

REPO = Path(__file__).resolve().parents[1]


def _test_hypothesis(hypothesis_id: str) -> str:
    text = (REPO / "hypotheses" / f"{hypothesis_id}.md").read_text()
    text = text.replace("status: s1", "status: backlog", 1)
    text = text.replace(
        "- S2 每组样本量下限：500",
        "- S2 每组样本量下限：2")
    text = text.replace(
        "- S2 每组样本量下限：1000",
        "- S2 每组样本量下限：2")
    text = text.replace("不足 500", "不足 2")
    text = text.replace("不足 1000", "不足 2")
    text = text.replace("每组不足 500", "每组不足 2")
    text = text.replace(
        "- S2 显著性阈值：0.01",
        "- S2 显著性阈值：0.05")
    text = text.replace("p 值大于 0.01", "p 值大于 0.05")
    text = text.replace(
        "- S2 置换次数：10000",
        "- S2 置换次数：200")
    return text


def _commit(repo: Path, *paths: str) -> None:
    subprocess.run(
        ["git", "add", *paths], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-qm", "fixture"],
        cwd=repo, check=True, capture_output=True)


def _rows(
        segment: str, market_date: str, *,
        n_treatment: int, n_control: int,
        treatment_value: float, control_value: float = 0.0) -> list[dict]:
    common = {"segment": segment, "market_date": market_date}
    return [
        {**common, "cohort": "treatment", "value": treatment_value}
        for _ in range(n_treatment)
    ] + [
        {**common, "cohort": "control", "value": control_value}
        for _ in range(n_control)
    ]


def _segmented_run(
        tmp_path: Path, hypothesis_id: str, rows: list[dict]
) -> tuple[Path, TrialLedger, str, str, dict, pl.DataFrame]:
    repo = git_repo(tmp_path)
    (repo / "symbols").mkdir()
    (repo / "symbols" / "XAUUSD.yaml").write_bytes(
        (REPO / "symbols" / "XAUUSD.yaml").read_bytes())
    (repo / "hypotheses").mkdir()
    (repo / "hypotheses" / f"{hypothesis_id}.md").write_text(
        _test_hypothesis(hypothesis_id), encoding="utf-8")
    _commit(repo, "symbols", "hypotheses")

    ledger = TrialLedger(repo / "ledger" / "trials.jsonl")
    transition(
        repo_root=repo, ledger=ledger,
        hypothesis_id=hypothesis_id, to_status="s1")
    _commit(repo, f"hypotheses/{hypothesis_id}.md")

    trial_id = f"T-{hypothesis_id}-S2"
    config = {"screen": "segmented-fixture", "version": 1}
    ledger.append({
        "trial_id": trial_id,
        "hypothesis_id": hypothesis_id,
        "stage": "S2",
        "config_hash": config_hash(config),
        "status": "registered",
    })
    table = pl.DataFrame(rows).select(
        "cohort", "value", "segment", "market_date")
    with start_run(
            repo_root=repo, runs_dir=repo / "runs", ledger=ledger,
            trial_id=trial_id, hypothesis_id=hypothesis_id, stage="S2",
            config=config, data_manifest_hash="manifest-fixture",
            partitions_read=["fixture"], seeds={}) as ctx:
        write_parquet_deterministic(table, ctx.path("screen.parquet"))
        ctx.path("metrics.json").write_bytes(canonical_json_bytes({
            "n_rows": table.height,
            "evaluation": {
                "p_value": 0.0,
                "segments": "must be ignored by evaluator",
            },
        }) + b"\n")
    return repo, ledger, trial_id, ctx.run_id, config, table


def _evaluate(repo: Path, ledger: TrialLedger, hypothesis_id: str,
              trial_id: str, run_id: str) -> dict:
    return evaluate_stage(
        repo_root=repo, runs_dir=repo / "runs", ledger=ledger,
        hypothesis_id=hypothesis_id, stage="S2", trial_id=trial_id,
        source_run_id=run_id)


def test_covid_segments_pass_and_pressure_rows_are_excluded(tmp_path):
    rows = (
        _rows("pre_covid", "2020-02-23", n_treatment=20, n_control=20,
              treatment_value=10.0)
        + _rows("covid_liquidity", "2020-02-24",
                n_treatment=40, n_control=40, treatment_value=-100.0)
        + _rows("post_covid", "2020-06-01",
                n_treatment=20, n_control=20, treatment_value=10.0)
    )
    repo, ledger, trial, run_id, _, _ = _segmented_run(
        tmp_path, "H-009", rows)
    verdict = _evaluate(repo, ledger, "H-009", trial, run_id)

    assert verdict["outcome"] == "pass"
    assert verdict["target_status"] == "s2"
    assert verdict["observed"]["n_treatment"] == 40
    assert verdict["observed"]["segments"]["covid_liquidity"][
        "n_treatment"] == 40
    assert verdict["criteria"]["segmentation"]["prereg_hash"] == (
        verdict["prereg_hash"])
    assert verdict["criteria"]["segmentation"]["binding_hash"] == (
        verdict["observed"]["segment_plan_binding_hash"])


def test_segment_direction_failure_rejects_even_when_combined_is_positive(
        tmp_path):
    rows = (
        _rows("pre_covid", "2020-02-23", n_treatment=20, n_control=20,
              treatment_value=10.0)
        + _rows("post_covid", "2020-06-01",
                n_treatment=20, n_control=20, treatment_value=-1.0)
    )
    repo, ledger, trial, run_id, _, _ = _segmented_run(
        tmp_path, "H-010", rows)
    verdict = _evaluate(repo, ledger, "H-010", trial, run_id)

    assert verdict["outcome"] == "reject"
    assert verdict["target_status"] == "rejected_s2"
    assert verdict["observed"]["observed_diff"] > 0
    assert any(
        check["name"] == "segment:post_covid:effect_direction"
        and check["passed"] is False
        for check in verdict["checks"])


def test_combined_primary_test_must_pass_after_segment_gates(tmp_path):
    rows = []
    for segment, market_date in (
            ("pre_covid", "2020-02-23"),
            ("post_covid", "2020-06-01")):
        rows.extend([
            {"cohort": "treatment", "value": 1.0,
             "segment": segment, "market_date": market_date},
            {"cohort": "treatment", "value": -0.9,
             "segment": segment, "market_date": market_date},
            {"cohort": "control", "value": 0.0,
             "segment": segment, "market_date": market_date},
            {"cohort": "control", "value": 0.0,
             "segment": segment, "market_date": market_date},
        ])
    repo, ledger, trial, run_id, _, _ = _segmented_run(
        tmp_path, "H-009", rows)
    verdict = _evaluate(repo, ledger, "H-009", trial, run_id)

    assert verdict["outcome"] == "reject"
    assert all(
        check["passed"]
        for check in verdict["checks"]
        if check["name"].endswith(":effect_direction"))
    assert any(
        check["name"] == "primary:p_value" and check["passed"] is False
        for check in verdict["checks"])


def test_required_segment_sample_shortage_is_inconclusive(tmp_path):
    rows = (
        _rows("pre_covid", "2020-02-23", n_treatment=20, n_control=20,
              treatment_value=10.0)
        + _rows("post_covid", "2020-06-01",
                n_treatment=1, n_control=2, treatment_value=10.0)
    )
    repo, ledger, trial, run_id, _, _ = _segmented_run(
        tmp_path, "H-009", rows)
    verdict = _evaluate(repo, ledger, "H-009", trial, run_id)

    assert verdict["outcome"] == "inconclusive"
    assert verdict["target_status"] == "inconclusive"
    assert any(
        check["name"] == "segment:post_covid:n_treatment"
        and check["passed"] is False
        for check in verdict["checks"])


def test_wrong_break_boundary_is_rejected(tmp_path):
    rows = (
        _rows("pre_covid", "2020-02-24", n_treatment=20, n_control=20,
              treatment_value=10.0)
        + _rows("post_covid", "2020-06-01",
                n_treatment=20, n_control=20, treatment_value=10.0)
    )
    repo, ledger, trial, run_id, _, _ = _segmented_run(
        tmp_path, "H-009", rows)
    with pytest.raises(VerdictError, match="冻结断点边界"):
        _evaluate(repo, ledger, "H-009", trial, run_id)


def test_prereg_hash_mismatch_is_rejected_before_verdict(tmp_path):
    rows = (
        _rows("pre_covid", "2020-02-23", n_treatment=20, n_control=20,
              treatment_value=10.0)
        + _rows("post_covid", "2020-06-01",
                n_treatment=20, n_control=20, treatment_value=10.0)
    )
    repo, ledger, trial, run_id, _, _ = _segmented_run(
        tmp_path, "H-009", rows)
    path = repo / "hypotheses" / "H-009.md"
    path.write_text(
        path.read_text().replace("2020-02-24", "2020-02-25"),
        encoding="utf-8")

    with pytest.raises(VerdictError, match="冻结哈希不一致"):
        _evaluate(repo, ledger, "H-009", trial, run_id)


def test_h001_requires_both_break_segments_in_one_artifact(tmp_path):
    electronic = _rows(
        "electronic_auction", "2015-03-20",
        n_treatment=20, n_control=20, treatment_value=10.0)
    repo, ledger, trial, run_id, _, _ = _segmented_run(
        tmp_path, "H-001", electronic)
    with pytest.raises(VerdictError, match="同一 screen.parquet"):
        _evaluate(repo, ledger, "H-001", trial, run_id)


def test_h001_only_electronic_auction_rows_drive_primary_verdict(tmp_path):
    rows = (
        _rows("old_fix", "2015-03-19",
              n_treatment=20, n_control=20, treatment_value=-100.0)
        + _rows("electronic_auction", "2015-03-20",
                n_treatment=20, n_control=20, treatment_value=10.0)
    )
    repo, ledger, trial, run_id, _, _ = _segmented_run(
        tmp_path, "H-001", rows)
    verdict = _evaluate(repo, ledger, "H-001", trial, run_id)

    assert verdict["outcome"] == "pass"
    assert verdict["observed"]["n_treatment"] == 20
    assert verdict["observed"]["segments"]["old_fix"][
        "observed_diff"] == -100.0


def test_segmented_screen_replay_is_file_identical(tmp_path):
    rows = (
        _rows("pre_covid", "2020-02-23", n_treatment=20, n_control=20,
              treatment_value=10.0)
        + _rows("post_covid", "2020-06-01",
                n_treatment=20, n_control=20, treatment_value=10.0)
    )
    repo, ledger, trial, run_id, config, table = _segmented_run(
        tmp_path, "H-009", rows)
    _evaluate(repo, ledger, "H-009", trial, run_id)

    def rerun(out_dir: Path) -> None:
        write_parquet_deterministic(table, out_dir / "screen.parquet")
        (out_dir / "config.yaml").write_bytes(
            canonical_json_bytes(config) + b"\n")
        (out_dir / "metrics.json").write_bytes(canonical_json_bytes({
            "n_rows": table.height,
            "evaluation": {
                "p_value": 0.0,
                "segments": "must be ignored by evaluator",
            },
        }) + b"\n")

    report = replay_verify(
        repo / "runs", run_id, rerun, ledger=ledger)
    assert report["identical"] is True, json.dumps(
        report, ensure_ascii=False, indent=2)
