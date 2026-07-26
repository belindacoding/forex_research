"""M5：三类 hypothesis schema 模板与校验器（§7.7）。"""

from pathlib import Path

import pytest

from engine.pipeline.hypothesis import (HypothesisError, parse_hypothesis,
                                        render_template, validate_hypothesis)

REPO = Path(__file__).resolve().parents[1]


def _write(tmp_path: Path, hid: str, text: str) -> Path:
    p = tmp_path / f"{hid}.md"
    p.write_text(text, encoding="utf-8")
    return p


def _filled_market_edge(hid="H-201") -> str:
    t = render_template("market_edge", hid, "XAUUSD")
    t = t.replace('cell: "<Edge 矩阵单元格，如 SF·T>"', "cell: SF·T")
    t = t.replace("applicable_breaks: []   # 必填：声明适用的 regime break（registry 中已声明的 id）",
                  "applicable_breaks: [lbma_electronic]")
    for ph, txt in (("<一句话可检验命题：谁、在什么时点、因什么被迫交易，价格因此如何偏离。>", "内容 A"),
                    ("<必填。对手方是谁、为什么他们接受这个成本。填不出来就不要写这个策略。>", "定盘参与的套保盘。"),
                    ("<若假设为真，数据必须呈现什么；呈现什么则假设被证伪。>", "内容 B"),
                    ("<针对 applicable_breaks 中每个断点的前后对比方案。>", "断点前后对比。")):
        t = t.replace(ph, txt)
    t = t.replace("- 样本量下限：", "- 样本量下限：500")
    t = t.replace("- 显著性阈值（含多重检验修正后）：", "- 显著性阈值（含多重检验修正后）：0.01")
    t = t.replace("- 参数搜索空间大小：", "- 参数搜索空间大小：4")
    t = t.replace("- walk-forward 方案（anchored/rolling、purge、embargo）：",
                  "- walk-forward 方案（anchored/rolling、purge、embargo）：anchored")
    t = t.replace("- holdout 衰减允许值：", "- holdout 衰减允许值：50%")
    t = t.replace("- 提前终止条件：", "- 提前终止条件：n<下限即停")
    return t


def test_template_skeleton_fails_validation(tmp_path):
    """模板本身全是占位符——必须被打回（防"生成即通过"）。"""
    p = _write(tmp_path, "H-201", render_template("market_edge", "H-201", "XAUUSD"))
    with pytest.raises(HypothesisError, match="占位符|缺"):
        validate_hypothesis(p)


def test_filled_market_edge_passes_with_registry_crosscheck(tmp_path):
    p = _write(tmp_path, "H-201", _filled_market_edge())
    hyp = validate_hypothesis(p, repo_root=REPO)   # 真 registry 交叉核验
    assert hyp.kind == "market_edge" and hyp.status == "backlog"


def test_who_loses_money_is_mandatory(tmp_path):
    text = _filled_market_edge().replace("定盘参与的套保盘。", "")
    p = _write(tmp_path, "H-201", text)
    with pytest.raises(HypothesisError, match="谁在亏钱"):
        validate_hypothesis(p)


def test_unknown_regime_break_rejected(tmp_path):
    text = _filled_market_edge().replace("[lbma_electronic]", "[made_up_break]")
    p = _write(tmp_path, "H-201", text)
    with pytest.raises(HypothesisError, match="未声明的断点"):
        validate_hypothesis(p, repo_root=REPO)


def test_prereg_fields_required(tmp_path):
    text = _filled_market_edge().replace("- holdout 衰减允许值：50%", "")
    p = _write(tmp_path, "H-201", text)
    with pytest.raises(HypothesisError, match="holdout 衰减允许值"):
        validate_hypothesis(p)


def test_prereg_fields_cannot_be_blank(tmp_path):
    text = _filled_market_edge().replace("- 样本量下限：500", "- 样本量下限：")
    p = _write(tmp_path, "H-201", text)
    with pytest.raises(HypothesisError, match="未填写.*样本量下限"):
        validate_hypothesis(p)


def test_id_filename_mismatch_and_bad_status(tmp_path):
    p = _write(tmp_path, "H-999", _filled_market_edge("H-201"))
    with pytest.raises(HypothesisError, match="不符"):
        validate_hypothesis(p)
    text = _filled_market_edge().replace("status: backlog", "status: s99")
    p2 = _write(tmp_path, "H-201", text)
    with pytest.raises(HypothesisError, match="状态词汇"):
        validate_hypothesis(p2)


def test_execution_diagnostic_and_risk_control_schemas(tmp_path):
    """另两类：data_source 必须指向 data/personal/；必填章节各自不同。"""
    t = render_template("execution_diagnostic", "H-301", "XAUUSD")
    t = t.replace("data/personal/<导入的 MT5 成交记录>", "data/personal/mt5_2027.csv")
    for ph, txt in (("<哪个执行环节可能在漏钱：滑点、时段、重报价、部分成交……>", "滑点分层"),
                    ("<用什么统计量、在哪份成交记录上、如何分层。>", "p50/p90 按时段"),
                    ("<度量结果满足什么条件时，转化为 EA 的什么执行规则。>", "偏差>30% 则避开该时段")):
        t = t.replace(ph, txt)
    p = _write(tmp_path, "H-301", t)
    assert validate_hypothesis(p).kind == "execution_diagnostic"

    bad = t.replace("data/personal/mt5_2027.csv", "data/curated/ticks/x.parquet")
    with pytest.raises(HypothesisError, match="data/personal"):
        validate_hypothesis(_write(tmp_path, "H-301", bad))

    r = render_template("risk_control", "H-302", "XAUUSD")
    r = r.replace("data/personal/<导入的 MT5 成交记录>", "data/personal/mt5_2027.csv")
    for ph, txt in (("<要约束什么风险路径（连败、日内回撤、频率……），为什么。>", "连败风险"),
                    ("<约束触发条件的统计定义与数据来源。>", "连亏 3 笔"),
                    ("<该规则错杀好交易的成本如何度量（如频率上限的期望收益损失）。>", "对照无约束路径期望差")):
        r = r.replace(ph, txt)
    assert validate_hypothesis(_write(tmp_path, "H-302", r)).kind == "risk_control"


def test_parse_rejects_no_frontmatter(tmp_path):
    p = _write(tmp_path, "H-201", "# 没有 frontmatter\n")
    with pytest.raises(HypothesisError, match="frontmatter"):
        parse_hypothesis(p)
