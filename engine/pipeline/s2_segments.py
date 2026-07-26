"""S1-bound segmentation plans for S2 typed verdicts.

The screen implementation and its config are strategy-side inputs.  They may
describe a segmentation plan, but the evaluator must derive the authoritative
plan from the frozen hypothesis and the symbol registry instead.
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from blake3 import blake3

from engine.backtest.run import canonical_json_bytes
from engine.pipeline.hypothesis import Hypothesis
from engine.registry import load_symbol

S2_SEGMENT_PLAN_VERSION = "s2-segment-plan-1.0.0"


class S2SegmentPlanError(Exception):
    pass


_PLAN_SPECS = {
    "H-009": {
        "break_id": "covid_liquidity",
        "protocol": "bounded_exclusion",
        "labels": {
            "before": "pre_covid",
            "during": "covid_liquidity",
            "after": "post_covid",
        },
        "primary_segments": ["pre_covid", "post_covid"],
        "required_sample_segments": ["pre_covid", "post_covid"],
        "required_direction_segments": ["pre_covid", "post_covid"],
        "descriptive_segments": ["covid_liquidity"],
        "required_artifact_segments": [],
        "required_phrases": [
            "作为压力段单独报告且不并入主检验",
            "断点前非压力段",
            "断点后非压力段",
        ],
    },
    "H-010": {
        "break_id": "covid_liquidity",
        "protocol": "bounded_exclusion",
        "labels": {
            "before": "pre_covid",
            "during": "covid_liquidity",
            "after": "post_covid",
        },
        "primary_segments": ["pre_covid", "post_covid"],
        "required_sample_segments": ["pre_covid", "post_covid"],
        "required_direction_segments": ["pre_covid", "post_covid"],
        "descriptive_segments": ["covid_liquidity"],
        "required_artifact_segments": [],
        "required_phrases": [
            "作为压力段单独报告且不并入主检验",
            "断点前非压力段",
            "断点后非压力段",
        ],
    },
    "H-001": {
        "break_id": "lbma_electronic",
        "protocol": "point_break",
        "labels": {
            "before": "old_fix",
            "after": "electronic_auction",
        },
        "primary_segments": ["electronic_auction"],
        "required_sample_segments": [],
        "required_direction_segments": [],
        "descriptive_segments": ["old_fix"],
        "required_artifact_segments": ["old_fix", "electronic_auction"],
        "required_phrases": [
            "强制机制断点",
            "电子拍卖段是晋级主样本",
            "旧机制段只用于断点归因",
        ],
    },
}


def preregistered_s2_segment_plan(
        hyp: Hypothesis, *, repo_root: Path, prereg_hash: str) -> dict | None:
    """Return the authoritative segmented-verdict plan, if one is required.

    Only the hypotheses named in the approved ECR opt into this protocol.
    Dates come from the registry but must also occur in the frozen structural
    break section, so a later registry edit cannot silently rewrite S1
    semantics.
    """
    spec = _PLAN_SPECS.get(hyp.id)
    if spec is None:
        return None
    spec = deepcopy(spec)
    break_id = spec["break_id"]
    if hyp.front.get("applicable_breaks") != [break_id]:
        raise S2SegmentPlanError(
            f"{hyp.id} segmented S2 要求 applicable_breaks 恰为 "
            f"[{break_id}]")

    symbol = hyp.front.get("symbol")
    symbol_path = Path(repo_root) / "symbols" / f"{symbol}.yaml"
    try:
        registry = load_symbol(symbol_path)
    except Exception as e:
        raise S2SegmentPlanError(
            f"{hyp.id} 无法读取 symbol registry: {e}") from e
    matches = [item for item in registry.regime_breaks
               if item.id == break_id]
    if len(matches) != 1:
        raise S2SegmentPlanError(
            f"{hyp.id} registry 必须恰含一个 {break_id} 断点")
    boundary = matches[0]

    structural = hyp.sections.get("结构断点检验", "")
    required_text = [break_id, str(boundary.start), *spec["required_phrases"]]
    if boundary.end is not None:
        required_text.append(str(boundary.end))
    missing = [text for text in required_text if text not in structural]
    if missing:
        raise S2SegmentPlanError(
            f"{hyp.id} S1 冻结的结构断点语义不完整: {missing}")

    plan = {
        "plan_version": S2_SEGMENT_PLAN_VERSION,
        **spec,
        "break_start": str(boundary.start),
        "break_end": (
            None if boundary.end is None else str(boundary.end)),
        "prereg_hash": prereg_hash,
    }
    plan["binding_hash"] = blake3(
        canonical_json_bytes(plan)).hexdigest()
    return plan
