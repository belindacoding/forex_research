"""M5：S1–S8 状态机 + ledger 迁移行 + holdout 单次解锁 + 文件镜像。"""

from pathlib import Path

import pytest

from engine.ledger import LedgerError, TrialLedger
from engine.pipeline import state as ps
from engine.pipeline.hypothesis import render_template
from engine.pipeline.transitions import (TransitionError, sync_status_mirror,
                                         transition)

from helpers_m5 import seed_status, seed_typed_verdict


# ---------- 状态机（纯逻辑） ----------

def test_legal_chain_and_no_skip():
    assert ps.is_legal_transition("backlog", "s1")
    assert ps.is_legal_transition("s1", "s2")
    assert ps.is_legal_transition("s5", "s3")        # S6 带新风险配置回 S4
    assert not ps.is_legal_transition("backlog", "s2")   # 跳级
    assert not ps.is_legal_transition("s1", "s3")        # 跳级
    assert not ps.is_legal_transition("s2", "s1")        # 回退
    with pytest.raises(ps.IllegalTransition, match="未知"):
        ps.is_legal_transition("s1", "s99")


def test_terminal_states_frozen():
    for st in ("rejected_s2", "rejected_s5", "promoted"):
        for target in ("s1", "backlog", "s5"):
            assert not ps.is_legal_transition(st, target)
    with pytest.raises(ps.IllegalTransition, match="终局"):
        ps.check_transition("rejected_s2", "s1")


def test_run_stage_query():
    assert ps.run_stage_allowed("s1", "S2")
    assert ps.run_stage_allowed("s2", "S3")
    assert ps.run_stage_allowed("s3", "S4")
    assert ps.run_stage_allowed("s4", "S5")
    assert ps.run_stage_allowed("s5", "S6")
    assert not ps.run_stage_allowed("s1", "S3")
    assert not ps.run_stage_allowed(None, "S2")
    with pytest.raises(ps.IllegalTransition, match="不产生 run 产物"):
        ps.run_stage_allowed("s6", "S7")
    with pytest.raises(ps.IllegalTransition):
        ps.required_status_for_stage("S8")


# ---------- ledger 迁移行 ----------

def _hyp_file(tmp_path: Path, hid="H-101", status="backlog") -> Path:
    root = tmp_path / "hypotheses"
    root.mkdir(exist_ok=True)
    text = render_template("market_edge", hid, "XAUUSD").replace(
        "status: backlog", f"status: {status}")
    # 填满必填面，使 s1 校验可通过（applicable_breaks 交叉核验用真 registry
    # ——这里不给 repo_root 的 symbols，改走可独立校验的路径：见下方
    # test_transition_s1_requires_validation 用真仓库根）
    p = root / f"{hid}.md"
    p.write_text(text, encoding="utf-8")
    return p


def test_record_transition_legality_and_run_evidence(tmp_path):
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    led.record_transition("H-101", "s1", "dochash", prereg_hash="pre")
    assert led.pipeline_status("H-101") == "s1"
    # 跳级在 ledger 层拒绝
    with pytest.raises(LedgerError, match="非法迁移|不可跳级"):
        led.record_transition("H-101", "s3", "dochash", prereg_hash="pre")
    # s1 → s2 先要求 typed verdict；仅有 run 也不能冒充达标结论。
    with pytest.raises(LedgerError, match="typed verdict"):
        led.record_transition("H-101", "s2", "dochash", prereg_hash="pre")
    led.append({"trial_id": "T-x", "hypothesis_id": "H-101", "stage": "S2",
                "config_hash": "c", "status": "registered"})
    led.append({"trial_id": "T-x", "hypothesis_id": "H-101", "stage": "S2",
                "config_hash": "c", "status": "completed", "run_id": "r1"})
    with pytest.raises(LedgerError, match="typed verdict"):
        led.record_transition("H-101", "s2", "dochash", prereg_hash="pre")
    seed_typed_verdict(
        led, "H-101", "S2", "s2", source_trial_id="T-x",
        source_run_id="r1")
    led.record_transition("H-101", "s2", "dochash", prereg_hash="pre")
    assert led.pipeline_status("H-101") == "s2"


def test_s5_reset_invalidates_old_stage_runs(tmp_path):
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    led.record_transition("H-101", "s1", "h", prereg_hash="pre")
    for stage, status in (("S2", "s2"), ("S3", "s3"), ("S4", "s4"),
                          ("S5", "s5")):
        led.append({"trial_id": f"T-{stage}", "hypothesis_id": "H-101",
                    "stage": stage, "config_hash": "c",
                    "status": "completed", "run_id": f"r-{stage}"})
        seed_typed_verdict(
            led, "H-101", stage, status, source_trial_id=f"T-{stage}",
            source_run_id=f"r-{stage}")
        led.record_transition("H-101", status, "h", prereg_hash="pre")

    led.append({"trial_id": "T-S6-revise", "hypothesis_id": "H-101",
                "stage": "S6", "config_hash": "risk-revision",
                "status": "completed", "run_id": "r-S6-revise"})
    seed_typed_verdict(
        led, "H-101", "S6", "s3", source_trial_id="T-S6-revise",
        source_run_id="r-S6-revise")
    led.record_transition("H-101", "s3", "new-risk", prereg_hash="pre")
    with pytest.raises(LedgerError, match="typed verdict"):
        led.record_transition("H-101", "s4", "new-risk",
                              prereg_hash="pre")
    led.append({"trial_id": "T-S4-new", "hypothesis_id": "H-101",
                "stage": "S4", "config_hash": "new",
                "status": "completed", "run_id": "r-S4-new"})
    seed_typed_verdict(
        led, "H-101", "S4", "s4", source_trial_id="T-S4-new",
        source_run_id="r-S4-new")
    led.record_transition("H-101", "s4", "new-risk", prereg_hash="pre")


def test_holdout_unlock_once_rejected_at_ledger_layer(tmp_path):
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-101", "s4")
    row = led.unlock_holdout("H-101")
    assert row["status"] == "holdout_unlocked"
    assert led.has_holdout_unlock("H-101")
    with pytest.raises(LedgerError, match="只能解锁一次"):
        led.unlock_holdout("H-101")            # 重复解锁在 ledger 层拒绝
    seed_status(led, "H-102", "s4")
    led.unlock_holdout("H-102")                # 其他 hypothesis 不受影响
    # 链上可审计：两条 holdout 行
    assert sum(1 for e in led.entries()
               if e["status"] == "holdout_unlocked") == 2


# ---------- transition 工具（文件镜像） ----------

def test_transition_writes_mirror_and_rejects_illegal(tmp_path, monkeypatch):
    repo = tmp_path
    (repo / "symbols").mkdir()
    real = Path(__file__).resolve().parents[1] / "symbols" / "XAUUSD.yaml"
    (repo / "symbols" / "XAUUSD.yaml").write_bytes(real.read_bytes())
    p = _hyp_file(repo)
    # 模板本身是占位符——s1 必须被校验器打回（S1 晋级条件就是 schema 校验）
    led = TrialLedger(repo / "ledger" / "trials.jsonl")
    from engine.pipeline.hypothesis import HypothesisError
    with pytest.raises(HypothesisError):
        transition(repo_root=repo, ledger=led, hypothesis_id="H-101",
                   to_status="s1")
    assert led.pipeline_status("H-101") is None      # 不落账

    # 填好必填面后 s1 通过，文件镜像被改写
    filled = p.read_text().replace("applicable_breaks: []   # 必填：声明适用的 regime break（registry 中已声明的 id）",
                                   "applicable_breaks: [lbma_electronic]")
    filled = filled.replace('cell: "<Edge 矩阵单元格，如 SF·T>"', "cell: SF·T")
    for ph, txt in (("<一句话可检验命题：谁、在什么时点、因什么被迫交易，价格因此如何偏离。>", "PM 定盘前有可预测漂移。"),
                    ("<必填。对手方是谁、为什么他们接受这个成本。填不出来就不要写这个策略。>", "被迫在定盘价交易的商业套保盘。"),
                    ("<若假设为真，数据必须呈现什么；呈现什么则假设被证伪。>", "定盘前 30 分钟收益均值显著非零。"),
                    ("<针对 applicable_breaks 中每个断点的前后对比方案。>", "2015-03-20 前后分段对比效应方向与幅度。")):
        filled = filled.replace(ph, txt)
    filled = filled.replace("- S2 每组样本量下限：",
                            "- S2 每组样本量下限：500")
    filled = filled.replace("- S2 效应方向：<positive|negative>",
                            "- S2 效应方向：positive")
    filled = filled.replace("- S2 显著性阈值：",
                            "- S2 显著性阈值：0.01")
    filled = filled.replace("- S2 置换次数：<至少 200>",
                            "- S2 置换次数：500")
    filled = filled.replace("- S2 随机种子：<uint32>",
                            "- S2 随机种子：42")
    filled = filled.replace("- S3 最少成交信号数：",
                            "- S3 最少成交信号数：100")
    filled = filled.replace("- 参数搜索空间大小：", "- 参数搜索空间大小：4")
    filled = filled.replace(
        "- walk-forward 方案：<scheme=anchored; folds=5; "
        "purge_ms=14400000; embargo_trading_days=1>",
        "- walk-forward 方案：scheme=anchored; folds=5; "
        "purge_ms=14400000; embargo_trading_days=1")
    filled = filled.replace("- S4 walk-forward efficiency 下限：",
                            "- S4 walk-forward efficiency 下限：0.5")
    filled = filled.replace("- S5 holdout 最少成交数：",
                            "- S5 holdout 最少成交数：30")
    filled = filled.replace("- S5 holdout 衰减允许值：",
                            "- S5 holdout 衰减允许值：0.5")
    filled = filled.replace("- S6 联合通过率下限：",
                            "- S6 联合通过率下限：0.1")
    filled = filled.replace("- S6 爆仓率上限：",
                            "- S6 爆仓率上限：0.5")
    filled = filled.replace("- 提前终止条件：", "- 提前终止条件：样本不足即停")
    p.write_text(filled, encoding="utf-8")
    row = transition(repo_root=repo, ledger=led, hypothesis_id="H-101",
                     to_status="s1")
    assert row["stage"] == "s1"
    assert "status: s1" in p.read_text()
    assert led.pipeline_status("H-101") == "s1"

    # 非法跳级（工具层早失败，ledger 不落账）
    from engine.pipeline.state import IllegalTransition
    with pytest.raises(IllegalTransition):
        transition(repo_root=repo, ledger=led, hypothesis_id="H-101",
                   to_status="s3")
    # 手改镜像不影响权威状态；--sync 拉回
    p.write_text(p.read_text().replace("status: s1", "status: s4"),
                 encoding="utf-8")
    assert sync_status_mirror(repo_root=repo, ledger=led,
                              hypothesis_id="H-101") == "s1"
    assert "status: s1" in p.read_text()

    # S1 后判定标准冻结：事后改阈值不能借已有 S2 run 晋级；结论/status
    # 仍是合法可变镜像面。
    led.append({"trial_id": "T-s2", "hypothesis_id": "H-101", "stage": "S2",
                "config_hash": "c", "status": "completed", "run_id": "r-s2"})
    p.write_text(p.read_text().replace(
        "S2 每组样本量下限：500", "S2 每组样本量下限：501"))
    with pytest.raises(TransitionError, match="预注册内容在 S1 后被改动"):
        transition(repo_root=repo, ledger=led, hypothesis_id="H-101",
                   to_status="s2")
    p.write_text(p.read_text().replace(
        "S2 每组样本量下限：501", "S2 每组样本量下限：500"))
    seed_typed_verdict(
        led, "H-101", "S2", "s2", source_trial_id="T-s2",
        source_run_id="r-s2", prereg_hash=led.preregistration_hash("H-101"),
        runs_dir=repo / "runs")
    transition(repo_root=repo, ledger=led, hypothesis_id="H-101",
               to_status="s2")
    p.write_text(p.read_text().replace(
        "<由 run_id 支撑。被证伪时记录证据与日期，不要删除。>",
        "run_id: r-s2；S2 条件分布符合预注册方向。"))
    assert sync_status_mirror(repo_root=repo, ledger=led,
                              hypothesis_id="H-101") == "s2"


def test_sync_requires_transition_record(tmp_path):
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    _hyp_file(tmp_path, hid="H-102")
    with pytest.raises(TransitionError, match="无迁移记录"):
        sync_status_mirror(repo_root=tmp_path, ledger=led,
                           hypothesis_id="H-102")


def test_seed_status_helper_matches_engine_query(tmp_path):
    led = TrialLedger(tmp_path / "ledger" / "trials.jsonl")
    seed_status(led, "H-103", "s2")
    assert led.pipeline_status("H-103") == "s2"
