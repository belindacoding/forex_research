"""Typed evaluator verdict（PROJECT_SPEC §4 / M5）。

状态迁移不再把“存在一份 completed run”误当成“达到预注册标准”。本模块：

1. 只从 ledger 已完成 run 或已登记证据读取观测值；
2. 阈值只从 S1 冻结的 hypothesis 预注册文本严格解析；
3. 计算 pass / reject / inconclusive；
4. 把结论写成不可覆盖、内容哈希绑定的 ``verdict`` 证据。

transition 与 ledger 会复验 verdict 的 current_status / target_status /
prereg_hash 绑定。evaluator 不能另传阈值，也不能手选与计算结果不同的状态。
"""

from __future__ import annotations

import json
import math
from datetime import date
from pathlib import Path

from blake3 import blake3

from engine.backtest.run import file_blake3, verify_meta_consistency
from engine.ledger import TrialLedger
from engine.pipeline.evidence import (EvidenceError, load_verified_evidence,
                                      write_evidence)
from engine.pipeline.hypothesis import (preregistration_hash,
                                        preregistered_criteria,
                                        validate_hypothesis)
from engine.pipeline.s2_segments import (S2SegmentPlanError,
                                         preregistered_s2_segment_plan)
from engine.pipeline.state import VERDICT_STAGE_BY_CURRENT

VERDICT_VERSION = "verdict-1.1.0"


class VerdictError(Exception):
    pass


def _finite_number(value, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise VerdictError(f"{label} 必须是数值，得到 {value!r}")
    out = float(value)
    if not math.isfinite(out):
        raise VerdictError(f"{label} 必须是有限数，得到 {value!r}")
    return out


def _nonnegative_int(value, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise VerdictError(f"{label} 必须是非负整数，得到 {value!r}")
    return value


def run_artifact_hash(run_dir: Path) -> str:
    """整份 run 目录的规范内容哈希，防 verdict 与 source 之间被换文件。"""
    run_dir = Path(run_dir)
    if not run_dir.is_dir():
        raise VerdictError(f"run artifact 不存在: {run_dir}")
    files = sorted(p for p in run_dir.iterdir() if p.is_file())
    if not files:
        raise VerdictError(f"run artifact 为空: {run_dir}")
    payload = [{"name": p.name, "blake3": file_blake3(p)} for p in files]
    from engine.backtest.run import canonical_json_bytes
    return blake3(canonical_json_bytes(payload)).hexdigest()


def _completed_entry_since_state(
        ledger: TrialLedger, hypothesis_id: str, stage: str,
        *, trial_id: str, run_id: str) -> dict:
    row = ledger.completed_run_entry_since_current_state(
        hypothesis_id, stage, trial_id=trial_id, run_id=run_id)
    if row is None:
        raise VerdictError(
            f"{hypothesis_id} 当前状态建立后没有匹配的 "
            f"{stage} completed run（trial={trial_id!r}, run_id={run_id!r}）")
    return row


def _load_run(*, runs_dir: Path, ledger: TrialLedger, hypothesis_id: str,
              stage: str, trial_id: str, run_id: str,
              require_since_state: bool = True) -> tuple[Path, dict, dict]:
    if require_since_state:
        _completed_entry_since_state(
            ledger, hypothesis_id, stage, trial_id=trial_id, run_id=run_id)
    else:
        found = any(
            e.get("status") == "completed"
            and e.get("hypothesis_id") == hypothesis_id
            and e.get("stage") == stage
            and e.get("trial_id") == trial_id
            and e.get("run_id") == run_id
            for e in ledger.entries())
        if not found:
            raise VerdictError(
                f"ledger 中没有匹配的 {hypothesis_id}/{stage} completed run")
    run_dir = Path(runs_dir) / run_id
    try:
        meta = json.loads((run_dir / "meta.json").read_text())
        metrics = json.loads((run_dir / "metrics.json").read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise VerdictError(f"run {run_id} 产物不可读: {e}") from e
    if (meta.get("run_id") != run_id
            or meta.get("trial_id") != trial_id
            or meta.get("hypothesis_id") != hypothesis_id
            or meta.get("stage") != stage):
        raise VerdictError(f"run {run_id} meta 身份与 ledger/请求不匹配")
    problems = verify_meta_consistency(run_dir)
    if problems:
        raise VerdictError(f"run {run_id} meta 不自洽: {problems}")
    return run_dir, meta, metrics


def _supporting_run_for_status(
        ledger: TrialLedger, hypothesis_id: str, status: str) -> dict:
    """找到产生当前 ``sN`` 状态的那份 completed ``SN`` run。"""
    stage = status.upper()
    entries = ledger.entries()
    boundary = None
    for i, e in enumerate(entries):
        if (e.get("status") == "transition"
                and e.get("hypothesis_id") == hypothesis_id
                and e.get("stage") == status):
            boundary = i
    if boundary is None:
        raise VerdictError(f"{hypothesis_id} 没有 {status} transition")
    for e in reversed(entries[:boundary]):
        if (e.get("status") == "completed"
                and e.get("hypothesis_id") == hypothesis_id
                and e.get("stage") == stage):
            return e
    raise VerdictError(f"{hypothesis_id} 的 {status} 状态找不到支撑 run")


def record_adversary_report(
        *, runs_dir: Path, ledger: TrialLedger, hypothesis_id: str,
        trial_id: str, source_run_id: str, report: dict) -> Path:
    """登记 S5 adversary 报告。

    报告必须绑定当前 s4 的支撑 run 和一个待执行的 S5 trial。致命反驳为真
    时 evaluator 会直接给 rejected_s5，不解锁也不读取 holdout。
    """
    if ledger.pipeline_status(hypothesis_id) != "s4":
        raise VerdictError("adversary 只能在 S4 已通过（status='s4'）后执行")
    registration = ledger.latest(trial_id)
    if (registration is None or registration.get("status") != "registered"
            or registration.get("hypothesis_id") != hypothesis_id
            or registration.get("stage") != "S5"):
        raise VerdictError(
            "adversary 前必须登记待消费的同 hypothesis S5 trial")
    supporting = _supporting_run_for_status(ledger, hypothesis_id, "s4")
    if registration.get("config_hash") != supporting.get("config_hash"):
        raise VerdictError(
            "S5 trial config_hash 必须与当前 s4 支撑 run 完全一致")
    if supporting.get("run_id") != source_run_id:
        raise VerdictError(
            f"adversary 必须审查当前 s4 的支撑 run "
            f"{supporting.get('run_id')!r}，不是 {source_run_id!r}")
    run_dir, _, _ = _load_run(
        runs_dir=runs_dir, ledger=ledger, hypothesis_id=hypothesis_id,
        stage="S4", trial_id=supporting["trial_id"], run_id=source_run_id,
        require_since_state=False)
    if set(report) != {"fatal_objection", "findings"}:
        raise VerdictError(
            "adversary report 必须恰含 fatal_objection 与 findings")
    fatal = report["fatal_objection"]
    findings = report["findings"]
    if not isinstance(fatal, bool):
        raise VerdictError("fatal_objection 必须是 bool")
    if (not isinstance(findings, list)
            or any(not isinstance(x, str) or not x.strip() for x in findings)):
        raise VerdictError("findings 必须是非空字符串列表（可为空列表）")
    if fatal and not findings:
        raise VerdictError("成立的致命反驳必须至少给出一条具体 finding")
    return write_evidence(
        runs_dir=runs_dir, ledger=ledger, trial_id=trial_id,
        hypothesis_id=hypothesis_id, stage="S5", kind="adversary",
        payload={
            "verdict_version": VERDICT_VERSION,
            "source_run_id": source_run_id,
            "source_artifact_hash": run_artifact_hash(run_dir),
            "fatal_objection": fatal,
            "findings": findings,
        })


def _s2_group_observation(
        screen, criteria: dict) -> tuple[str, dict, list[dict]]:
    """从一组标准观测行重算样本数、效应与置换 p 值。"""
    import polars as pl
    from engine.stats.s2 import S2Error, permutation_pvalue

    if screen["cohort"].null_count() or screen["value"].null_count():
        raise VerdictError("S2 cohort/value 不得含 null")
    cohorts = screen["cohort"].to_list()
    if any(not isinstance(x, str) for x in cohorts):
        raise VerdictError("S2 cohort 必须是字符串 treatment|control")
    unknown = set(cohorts) - {"treatment", "control"}
    if unknown:
        raise VerdictError(f"S2 cohort 含未知分组: {sorted(unknown)}")
    try:
        treatment = [
            _finite_number(v, "S2 treatment value")
            for v in screen.filter(
                pl.col("cohort") == "treatment")["value"].to_list()]
        control = [
            _finite_number(v, "S2 control value")
            for v in screen.filter(
                pl.col("cohort") == "control")["value"].to_list()]
    except Exception as e:
        if isinstance(e, VerdictError):
            raise
        raise VerdictError(f"S2 value 必须是有限数值: {e}") from e
    n_t, n_c = len(treatment), len(control)
    minimum = criteria["min_samples_per_group"]
    checks = [
        {"name": "n_treatment", "observed": n_t, "operator": ">=",
         "threshold": minimum, "passed": n_t >= minimum},
        {"name": "n_control", "observed": n_c, "operator": ">=",
         "threshold": minimum, "passed": n_c >= minimum},
    ]
    diff = ((sum(treatment) / n_t - sum(control) / n_c)
            if n_t and n_c else None)
    observed = {"n_treatment": n_t, "n_control": n_c,
                "observed_diff": diff, "p_value": None}
    if n_t < minimum or n_c < minimum:
        return "inconclusive", observed, checks
    alternative = ("greater" if criteria["direction"] == "positive"
                   else "less")
    try:
        permutation = permutation_pvalue(
            treatment, control, n_perm=criteria["n_permutations"],
            seed=criteria["seed"], alternative=alternative,
            min_n=minimum)
    except S2Error as e:
        raise VerdictError(f"S2 置换检验失败: {e}") from e
    p_value = permutation["p_value"]
    observed.update({
        "observed_diff": permutation["observed"],
        "p_value": p_value,
        "permutation": permutation,
    })
    diff = permutation["observed"]
    direction_ok = (
        diff > 0 if criteria["direction"] == "positive" else diff < 0)
    checks.extend([
        {"name": "effect_direction", "observed": diff,
         "operator": criteria["direction"], "threshold": 0.0,
         "passed": direction_ok},
        {"name": "p_value", "observed": p_value, "operator": "<=",
         "threshold": criteria["max_p_value"],
         "passed": p_value <= criteria["max_p_value"]},
    ])
    return ("pass" if all(c["passed"] for c in checks) else "reject",
            observed, checks)


def _market_date(value, *, row_number: int) -> date:
    if not isinstance(value, str):
        raise VerdictError(
            f"S2 market_date 第 {row_number} 行必须是 ISO 日期字符串")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as e:
        raise VerdictError(
            f"S2 market_date 第 {row_number} 行不是合法 ISO 日期: "
            f"{value!r}") from e
    if parsed.isoformat() != value:
        raise VerdictError(
            f"S2 market_date 第 {row_number} 行不是规范 ISO 日期: "
            f"{value!r}")
    return parsed


def _expected_segment(market_date: date, plan: dict) -> str:
    start = date.fromisoformat(plan["break_start"])
    labels = plan["labels"]
    if plan["protocol"] == "point_break":
        return labels["before"] if market_date < start else labels["after"]
    end = date.fromisoformat(plan["break_end"])
    if market_date < start:
        return labels["before"]
    if market_date <= end:
        return labels["during"]
    return labels["after"]


def _segment_summary(screen, segment: str) -> dict:
    import polars as pl

    subset = screen.filter(pl.col("_segment") == segment)
    treatment = [
        _finite_number(v, f"S2 {segment} treatment value")
        for v in subset.filter(
            pl.col("cohort") == "treatment")["value"].to_list()]
    control = [
        _finite_number(v, f"S2 {segment} control value")
        for v in subset.filter(
            pl.col("cohort") == "control")["value"].to_list()]
    n_t, n_c = len(treatment), len(control)
    return {
        "n_treatment": n_t,
        "n_control": n_c,
        "treatment_mean": sum(treatment) / n_t if n_t else None,
        "control_mean": sum(control) / n_c if n_c else None,
        "observed_diff": (
            sum(treatment) / n_t - sum(control) / n_c
            if n_t and n_c else None),
    }


def _segmented_s2_observation(
        screen, criteria: dict, plan: dict
) -> tuple[str, dict, list[dict]]:
    """Apply the S1-bound conjunctive segment gates before the main test."""
    import polars as pl

    if screen["cohort"].null_count() or screen["value"].null_count():
        raise VerdictError("S2 cohort/value 不得含 null")
    cohorts = screen["cohort"].to_list()
    if any(not isinstance(value, str) for value in cohorts):
        raise VerdictError("S2 cohort 必须是字符串 treatment|control")
    unknown_cohorts = set(cohorts) - {"treatment", "control"}
    if unknown_cohorts:
        raise VerdictError(
            f"S2 cohort 含未知分组: {sorted(unknown_cohorts)}")
    for value in screen["value"].to_list():
        _finite_number(value, "S2 value")
    if screen["segment"].null_count() or screen["market_date"].null_count():
        raise VerdictError("segmented S2 segment/market_date 不得含 null")
    declared = screen["segment"].to_list()
    dates = screen["market_date"].to_list()
    if any(not isinstance(value, str) for value in declared):
        raise VerdictError("segmented S2 segment 必须是字符串")
    computed = [
        _expected_segment(_market_date(value, row_number=i), plan)
        for i, value in enumerate(dates, start=1)
    ]
    mismatches = [
        {"row": i, "market_date": market_date, "declared": actual,
         "expected": expected}
        for i, (market_date, actual, expected) in enumerate(
            zip(dates, declared, computed), start=1)
        if actual != expected
    ]
    if mismatches:
        raise VerdictError(
            "S2 segment 与 S1 冻结断点边界不一致: "
            f"{mismatches[:5]}")
    screen = screen.with_columns(
        pl.Series("_segment", computed, dtype=pl.String))

    all_segments = (
        plan["primary_segments"] + plan["descriptive_segments"])
    summaries = {
        segment: _segment_summary(screen, segment)
        for segment in all_segments
    }
    for segment in plan["required_artifact_segments"]:
        summary = summaries[segment]
        if (summary["n_treatment"] == 0
                or summary["n_control"] == 0):
            raise VerdictError(
                f"S2 强制断点段 {segment!r} 必须在同一 screen.parquet "
                "中同时含 treatment/control 逐观测行")

    minimum = criteria["min_samples_per_group"]
    segment_checks: list[dict] = []
    insufficient = False
    for segment in plan["required_sample_segments"]:
        summary = summaries[segment]
        for cohort, key in (
                ("treatment", "n_treatment"),
                ("control", "n_control")):
            passed = summary[key] >= minimum
            insufficient = insufficient or not passed
            segment_checks.append({
                "name": f"segment:{segment}:n_{cohort}",
                "observed": summary[key],
                "operator": ">=",
                "threshold": minimum,
                "passed": passed,
            })

    wrong_direction = False
    for segment in plan["required_direction_segments"]:
        diff = summaries[segment]["observed_diff"]
        passed = (
            diff is not None
            and (diff > 0 if criteria["direction"] == "positive"
                 else diff < 0))
        wrong_direction = wrong_direction or not passed
        segment_checks.append({
            "name": f"segment:{segment}:effect_direction",
            "observed": diff,
            "operator": criteria["direction"],
            "threshold": 0.0,
            "passed": passed,
        })

    primary = screen.filter(
        pl.col("_segment").is_in(plan["primary_segments"]))
    main_outcome, main_observed, main_checks = _s2_group_observation(
        primary.select(["cohort", "value"]), criteria)
    checks = segment_checks + [
        {**check, "name": f"primary:{check['name']}"}
        for check in main_checks
    ]
    observed = {
        **main_observed,
        "segment_plan_binding_hash": plan["binding_hash"],
        "segments": summaries,
    }
    if insufficient:
        return "inconclusive", observed, checks
    if wrong_direction:
        return "reject", observed, checks
    return main_outcome, observed, checks


def _s2_observation(
        run_dir: Path, criteria: dict, segment_plan: dict | None = None
) -> tuple[str, dict, list[dict]]:
    """从标准观测行重算样本数、效应、分段闸门与置换 p 值。

    ``metrics.json`` 可保留描述性汇总，但不参与晋级判定，防 screen 代码
    直接上报伪造的样本数/p 值。
    """
    import polars as pl
    columns = ["cohort", "value"]
    if segment_plan is not None:
        columns.extend(["segment", "market_date"])
    try:
        screen = pl.read_parquet(
            Path(run_dir) / "screen.parquet", columns=columns)
    except Exception as e:
        raise VerdictError(
            f"S2 screen.parquet 必须含标准观测列 {columns}") from e
    if segment_plan is None:
        return _s2_group_observation(screen, criteria)
    return _segmented_s2_observation(screen, criteria, segment_plan)


def _s3_observation(ev: dict, criteria: dict) -> tuple[str, dict, list[dict]]:
    n = _nonnegative_int(ev.get("n_filled"), "S3 n_filled")
    mean = ev.get("pnl_ticks_mean")
    observed = {"n_filled": n, "pnl_ticks_mean": mean}
    enough = n >= criteria["min_filled_signals"]
    checks = [{
        "name": "n_filled", "observed": n, "operator": ">=",
        "threshold": criteria["min_filled_signals"], "passed": enough,
    }]
    if not enough:
        return "inconclusive", observed, checks
    mean_f = _finite_number(mean, "S3 pnl_ticks_mean")
    positive = mean_f > criteria["min_net_expectation_ticks_exclusive"]
    checks.append({
        "name": "pessimistic_net_expectation_ticks",
        "observed": mean_f, "operator": ">",
        "threshold": criteria["min_net_expectation_ticks_exclusive"],
        "passed": positive,
    })
    observed["pnl_ticks_mean"] = mean_f
    return ("pass" if positive else "reject", observed, checks)


def _s4_observation(metrics: dict, criteria: dict) -> tuple[str, dict, list[dict]]:
    ev = metrics.get("evaluation")
    if not isinstance(ev, dict):
        raise VerdictError(
            "S4 metrics.json 缺 evaluation（必须由统计 runner 产出 DSR/WFE）")
    dsr = ev.get("dsr")
    wfe = ev.get("walk_forward_efficiency")
    if dsr is None or wfe is None:
        observed = {"dsr": dsr, "walk_forward_efficiency": wfe}
        return "inconclusive", observed, []
    dsr_f = _finite_number(dsr, "S4 dsr")
    wfe_f = _finite_number(wfe, "S4 walk_forward_efficiency")
    checks = [
        {"name": "dsr", "observed": dsr_f, "operator": ">=",
         "threshold": criteria["min_dsr"],
         "passed": dsr_f >= criteria["min_dsr"]},
        {"name": "walk_forward_efficiency", "observed": wfe_f,
         "operator": ">=", "threshold": criteria["min_wfe"],
         "passed": wfe_f >= criteria["min_wfe"]},
    ]
    return ("pass" if all(c["passed"] for c in checks) else "reject",
            {"dsr": dsr_f, "walk_forward_efficiency": wfe_f}, checks)


def _trade_expectation(run_dir: Path) -> tuple[int, float | None]:
    import polars as pl
    try:
        pnl = pl.read_parquet(
            run_dir / "trades.parquet", columns=["pnl_micro_usd"])
    except Exception as e:
        raise VerdictError(f"trades.parquet 不可读: {e}") from e
    n = pnl.height
    return n, (float(pnl["pnl_micro_usd"].mean()) if n else None)


def _target(stage: str, outcome: str) -> str:
    if outcome == "pass":
        return f"s{stage[1:]}"
    if outcome == "reject":
        return f"rejected_s{stage[1:]}"
    if outcome == "inconclusive":
        return "inconclusive"
    raise VerdictError(f"未知 verdict outcome: {outcome}")


def evaluate_stage(
        *, repo_root: Path, runs_dir: Path, ledger: TrialLedger,
        hypothesis_id: str, stage: str, trial_id: str,
        source_run_id: str | None = None) -> dict:
    """计算并登记 S2–S6 verdict，返回 verdict 文档（不执行状态迁移）。"""
    if stage not in ("S2", "S3", "S4", "S5", "S6"):
        raise VerdictError("stage 必须是 S2|S3|S4|S5|S6")
    current = ledger.pipeline_status(hypothesis_id)
    if current is None or VERDICT_STAGE_BY_CURRENT.get(current) != stage:
        raise VerdictError(
            f"{hypothesis_id} 当前状态 {current or 'backlog'!r} "
            f"不处于 {stage} 评估面")
    hyp_path = Path(repo_root) / "hypotheses" / f"{hypothesis_id}.md"
    hyp = validate_hypothesis(hyp_path, repo_root=repo_root)
    frozen = ledger.preregistration_hash(hypothesis_id)
    current_hash = preregistration_hash(hyp_path)
    if not frozen or current_hash != frozen:
        raise VerdictError("hypothesis 预注册内容与 S1 冻结哈希不一致")
    criteria_all = preregistered_criteria(hyp)
    criteria = criteria_all[stage.lower()]
    segment_plan = None
    if stage == "S2":
        try:
            segment_plan = preregistered_s2_segment_plan(
                hyp, repo_root=repo_root, prereg_hash=frozen)
        except S2SegmentPlanError as e:
            raise VerdictError(str(e)) from e
        if segment_plan is not None:
            criteria = {**criteria, "segmentation": segment_plan}
    source_hash = None
    source_trial_id = trial_id
    requires_completed = stage in ("S2", "S3", "S4", "S5")
    reason_code = None

    if stage in ("S2", "S3", "S4"):
        if not source_run_id:
            raise VerdictError(f"{stage} evaluator 必须给 source_run_id")
        run_dir, _, metrics = _load_run(
            runs_dir=runs_dir, ledger=ledger, hypothesis_id=hypothesis_id,
            stage=stage, trial_id=trial_id, run_id=source_run_id)
        source_hash = run_artifact_hash(run_dir)
        if stage == "S2":
            base_criteria = {
                key: value for key, value in criteria.items()
                if key != "segmentation"
            }
            outcome, observed, checks = _s2_observation(
                run_dir, base_criteria, segment_plan)
        elif stage == "S3":
            ev = load_verified_evidence(
                runs_dir=runs_dir, ledger=ledger, trial_id=trial_id,
                stage="S3", kind="vector_screen",
                hypothesis_id=hypothesis_id)
            outcome, observed, checks = _s3_observation(ev, criteria)
        else:
            try:
                stats = load_verified_evidence(
                    runs_dir=runs_dir, ledger=ledger, trial_id=trial_id,
                    stage="S4", kind="stage_stats",
                    hypothesis_id=hypothesis_id)
            except EvidenceError as e:
                raise VerdictError(
                    f"S4 缺从 source run 重算的 stage_stats 证据: {e}") from e
            if (stats.get("source_run_id") != source_run_id
                    or stats.get("source_artifact_hash") != source_hash
                    or stats.get("prereg_hash") != frozen):
                raise VerdictError(
                    "S4 stage_stats 未绑定当前 source run/prereg，或 source "
                    "在统计后被改动")
            outcome, observed, checks = _s4_observation(
                {"evaluation": {
                    "dsr": stats.get("dsr"),
                    "walk_forward_efficiency":
                        stats.get("walk_forward_efficiency"),
                }}, criteria)
    elif stage == "S5":
        try:
            adversary = load_verified_evidence(
                runs_dir=runs_dir, ledger=ledger, trial_id=trial_id,
                stage="S5", kind="adversary",
                hypothesis_id=hypothesis_id)
        except EvidenceError as e:
            raise VerdictError(f"S5 缺 adversary 报告: {e}") from e
        if adversary.get("fatal_objection") is True:
            if source_run_id != adversary.get("source_run_id"):
                raise VerdictError("fatal adversary verdict 必须绑定其审查的 S4 run")
            outcome, reason_code = "reject", "adversary_fatal"
            observed = {"fatal_objection": True,
                        "findings": adversary.get("findings")}
            checks = [{"name": "adversary_fatal_objection",
                       "observed": True, "operator": "is", "threshold": False,
                       "passed": False}]
            requires_completed = False
            source_trial_id = trial_id
            source_hash = adversary.get("source_artifact_hash")
        else:
            if not source_run_id:
                raise VerdictError("S5 holdout evaluator 必须给 S5 source_run_id")
            run_dir, _, _ = _load_run(
                runs_dir=runs_dir, ledger=ledger, hypothesis_id=hypothesis_id,
                stage="S5", trial_id=trial_id, run_id=source_run_id)
            source_hash = run_artifact_hash(run_dir)
            supporting = _supporting_run_for_status(ledger, hypothesis_id, "s4")
            is_dir, _, _ = _load_run(
                runs_dir=runs_dir, ledger=ledger, hypothesis_id=hypothesis_id,
                stage="S4", trial_id=supporting["trial_id"],
                run_id=supporting["run_id"], require_since_state=False)
            n_is, mean_is = _trade_expectation(is_dir)
            n_oos, mean_oos = _trade_expectation(run_dir)
            observed = {"n_is_trades": n_is, "n_holdout_trades": n_oos,
                        "is_expectation_micro_usd": mean_is,
                        "holdout_expectation_micro_usd": mean_oos}
            enough = n_oos >= criteria["min_holdout_trades"]
            checks = [{
                "name": "n_holdout_trades", "observed": n_oos,
                "operator": ">=", "threshold": criteria["min_holdout_trades"],
                "passed": enough,
            }]
            if not enough:
                outcome = "inconclusive"
            elif mean_is is None or mean_is <= 0 or mean_oos is None:
                outcome = "reject"
                reason_code = "nonpositive_expectation"
            else:
                decay = 1.0 - mean_oos / mean_is
                observed["holdout_decay"] = decay
                passed = decay <= criteria["max_decay"]
                checks.append({
                    "name": "holdout_decay", "observed": decay,
                    "operator": "<=", "threshold": criteria["max_decay"],
                    "passed": passed,
                })
                outcome = "pass" if passed else "reject"
    else:
        if not source_run_id:
            raise VerdictError("S6 evaluator 必须给 challenge source_run_id")
        run_dir, _, challenge = _load_run(
            runs_dir=runs_dir, ledger=ledger, hypothesis_id=hypothesis_id,
            stage="S6", trial_id=trial_id, run_id=source_run_id)
        source_hash = run_artifact_hash(run_dir)
        joint = _finite_number(
            challenge.get("joint_pass_rate"), "S6 joint_pass_rate")
        breach = _finite_number(
            challenge.get("max_breach_rate"), "S6 max_breach_rate")
        checks = [
            {"name": "joint_pass_rate", "observed": joint, "operator": ">=",
             "threshold": criteria["min_joint_pass_rate"],
             "passed": joint >= criteria["min_joint_pass_rate"]},
            {"name": "max_breach_rate", "observed": breach, "operator": "<=",
             "threshold": criteria["max_breach_rate"],
             "passed": breach <= criteria["max_breach_rate"]},
        ]
        outcome = "pass" if all(c["passed"] for c in checks) else "reject"
        observed = {"joint_pass_rate": joint, "max_breach_rate": breach}
        requires_completed = True

    target = _target(stage, outcome)
    bindings = {
        "current_status": current,
        "target_status": target,
        "prereg_hash": frozen,
        "outcome": outcome,
        "requires_completed_run": requires_completed,
        "source_trial_id": source_trial_id,
        "source_run_id": source_run_id,
        "source_artifact_hash": source_hash,
        "reason_code": reason_code,
    }
    payload = {
        "verdict_version": VERDICT_VERSION,
        **bindings,
        "criteria": criteria,
        "observed": observed,
        "checks": checks,
    }
    path = write_evidence(
        runs_dir=runs_dir, ledger=ledger, trial_id=trial_id,
        hypothesis_id=hypothesis_id, stage=stage, kind="verdict",
        payload=payload, ledger_bindings=bindings)
    payload["evidence_path"] = str(path)
    return payload


def verify_transition_verdict(
        *, runs_dir: Path, ledger: TrialLedger, hypothesis_id: str,
        stage: str, current_status: str, target_status: str,
        prereg_hash: str) -> dict:
    """transition 工具在落账前复验 verdict 文件与 source artifact。"""
    row = ledger.verdict_entry_since_current_state(hypothesis_id, stage)
    if row is None:
        raise VerdictError(f"{stage} typed verdict 不存在")
    source_trial = row["trial_id"].removeprefix("evidence:verdict:")
    try:
        doc = load_verified_evidence(
            runs_dir=runs_dir, ledger=ledger, trial_id=source_trial,
            stage=stage, kind="verdict", hypothesis_id=hypothesis_id)
    except EvidenceError as e:
        raise VerdictError(str(e)) from e
    if (doc.get("current_status") != current_status
            or doc.get("target_status") != target_status
            or doc.get("prereg_hash") != prereg_hash):
        raise VerdictError("verdict 文件与当前迁移身份不匹配")
    if (doc.get("requires_completed_run")
            or doc.get("reason_code") == "adversary_fatal"):
        source_run_id = doc.get("source_run_id")
        run_dir = Path(runs_dir) / str(source_run_id)
        if run_artifact_hash(run_dir) != doc.get("source_artifact_hash"):
            raise VerdictError(
                f"source run {source_run_id} 在 verdict 后被改动")
    return doc
