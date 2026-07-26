"""run 协议的阶段准入闸门（m5-backlog 第 1 项，start_run 内强制）。

三层，全部 fail-closed：

1. **状态机查询**：stage 必须是产物阶段，且该 hypothesis 的 ledger 权威
   状态恰好允许此阶段（不可跳级——例如 S4 要求 status == s3）。
2. **阶段前置证据**：
   - S3：同 trial 的向量化筛选证据（vector_screen，ledger 绑定内容哈希）
   - S4：该策略的 paranoid 通过报告（绑定当前 git_sha 与 run config_hash
     ——代码或配置一变即失效，须重跑 paranoid）
3. **S5 holdout**：必须已有该 hypothesis 的 holdout 解锁 ledger 行
   （解锁本身每 hypothesis 仅一次，在 ledger 层拒绝重复）。

holdout 数据锁（§8.3 的另一半）：非 S5 阶段触碰 manifest 声明的锁定
分区 → 拒绝（engine/stats/holdout.py 提供判定）。
"""

from __future__ import annotations

import json
from pathlib import Path

from engine.ledger import TrialLedger
from engine.pipeline import state as pstate
from engine.pipeline.evidence import EvidenceError, load_verified_evidence


class GateRejected(Exception):
    pass


def check_stage_entry(*, stage: str, hypothesis_id: str, trial_id: str,
                      ledger: TrialLedger, runs_dir: Path,
                      git_sha: str, config_hash: str,
                      data_manifest_hash: str, partitions: list[str],
                      run_seed_key: str) -> dict:
    """全部闸门；通过返回 meta 附加信息（holdout 解锁引用等）。"""
    extra: dict = {}

    # 1) 状态机查询（替代旧的字符串集合白名单）
    try:
        required = pstate.required_status_for_stage(stage)
    except pstate.IllegalTransition as e:
        raise GateRejected(str(e)) from e
    status = ledger.pipeline_status(hypothesis_id)
    if status is None:
        raise GateRejected(
            f"{hypothesis_id} 无状态迁移记录（未进入 S1）——唯一入口是 S1，"
            "先 `crucible stage` 建档（§4）")
    if status != required:
        raise GateRejected(
            f"{hypothesis_id} 当前状态 {status!r} 不允许 {stage} run"
            f"（需要 {required!r}）——不可跳级（§4 / m5-backlog 1）")

    # 2) 阶段前置证据
    if stage == "S3":
        try:
            ev = load_verified_evidence(runs_dir=runs_dir, ledger=ledger,
                                        trial_id=trial_id, stage="S3",
                                        kind="vector_screen",
                                        hypothesis_id=hypothesis_id)
        except EvidenceError as e:
            raise GateRejected(
                f"S3 run 需要同 trial 的向量化筛选证据: {e}"
                "（先 `crucible vector-screen`）") from e
        if ev.get("net_expectation_positive") is not True:
            raise GateRejected(
                "向量化筛选在悲观成本下净期望不为正——不得进入 S3")
        if ev.get("run_config_hash") != config_hash:
            raise GateRejected(
                "向量化筛选证据绑定的 run config_hash 与本次 run 不符——"
                "不得用其他策略/参数的筛选结果放行")
        _check_data_binding(ev, data_manifest_hash=data_manifest_hash,
                            partitions=partitions, label="向量化筛选",
                            tick_partitions_only=True)
        extra["vector_screen_evidence"] = ev["_verified_content_hash"]
    elif stage == "S4":
        try:
            ev = load_verified_evidence(runs_dir=runs_dir, ledger=ledger,
                                        trial_id=trial_id, stage="S4",
                                        kind="paranoid",
                                        hypothesis_id=hypothesis_id)
        except EvidenceError as e:
            raise GateRejected(
                f"S4 run 需要该策略的 paranoid 通过报告: {e}"
                "（经 `crucible run --stage S4` 自动前置，或先 "
                "`crucible paranoid`）") from e
        if (ev.get("passed") is not True
                or ev.get("deterministic") is not True
                or not isinstance(ev.get("n_probes"), int)
                or ev["n_probes"] < 1
                or ev.get("violations") not in ([], ())):
            raise GateRejected("paranoid 报告为不通过——S4 拒绝运行（铁律 2）")
        if ev.get("git_sha") != git_sha:
            raise GateRejected(
                f"paranoid 报告绑定的 git_sha {str(ev.get('git_sha'))[:10]} "
                f"≠ 当前 HEAD {git_sha[:10]}——代码已变，重跑 paranoid")
        if ev.get("run_config_hash") != config_hash:
            raise GateRejected(
                "paranoid 报告绑定的 config_hash 与本次 run 不符——"
                "配置已变，重跑 paranoid")
        _check_data_binding(ev, data_manifest_hash=data_manifest_hash,
                            partitions=partitions, label="paranoid",
                            tick_partitions_only=False)
        if ev.get("run_seed_key") != run_seed_key:
            raise GateRejected(
                "paranoid 报告的随机种子身份与本次 run_id 不符——"
                "数据/环境/种子已变，重跑 paranoid")
        extra["paranoid_evidence"] = ev["_verified_content_hash"]
    elif stage == "S5":
        try:
            adversary = load_verified_evidence(
                runs_dir=runs_dir, ledger=ledger, trial_id=trial_id,
                stage="S5", kind="adversary",
                hypothesis_id=hypothesis_id)
        except EvidenceError as e:
            raise GateRejected(
                f"S5 run 前必须完成 adversary 审查: {e}") from e
        if adversary.get("fatal_objection") is not False:
            raise GateRejected(
                "adversary 已提出成立的致命反驳——必须直接 rejected_s5，"
                "不得解锁或读取 holdout")
        from engine.pipeline.verdict import (_supporting_run_for_status,
                                             run_artifact_hash)
        try:
            supporting = _supporting_run_for_status(
                ledger, hypothesis_id, "s4")
            if supporting.get("config_hash") != config_hash:
                raise GateRejected(
                    "S5 config_hash 必须与当前 s4 支撑 run 完全一致——"
                    "holdout 解锁后不得换策略/成本/风险参数")
            if adversary.get("source_run_id") != supporting.get("run_id"):
                raise GateRejected(
                    "adversary 报告未绑定当前 s4 的支撑 run")
            source_dir = Path(runs_dir) / supporting["run_id"]
            if run_artifact_hash(source_dir) != adversary.get(
                    "source_artifact_hash"):
                raise GateRejected(
                    "adversary 审查后的 S4 source run 已被改动")
        except GateRejected:
            raise
        except Exception as e:
            raise GateRejected(f"adversary source 复验失败: {e}") from e
        row = ledger.holdout_unlock_entry(hypothesis_id)
        if row is None:
            raise GateRejected(
                f"S5 run 必须引用 {hypothesis_id} 的 holdout 解锁 ledger 记录"
                "——先 `crucible unlock-holdout`（§8.3；每 hypothesis 仅一次）")
        used = ledger.holdout_use_entry(hypothesis_id)
        if used is not None:
            raise GateRejected(
                f"{hypothesis_id} 的单次 holdout 使用权已由 "
                f"trial {used['trial_id']!r} 消费——不得重复 S5")
        extra["holdout_unlock_ts"] = row.get("ts")
        extra["adversary_evidence"] = adversary["_verified_content_hash"]

    return extra


def check_evidence_production_entry(
        *, stage: str, hypothesis_id: str, trial_id: str,
        ledger: TrialLedger, config_hash: str | None = None) -> dict:
    """证据计算也属于试验：执行前必须已有当前阶段的待消费登记。

    vector screen 与 paranoid 都可能被反复试到“碰巧通过”；若只在成功后
    登记，DSR 的 N 会被系统性低报。这里不消费登记（正式 run 才消费），
    但把每次证据尝试绑定到唯一 trial；写证据层另禁止同 trial 重试。
    """
    try:
        required = pstate.required_status_for_stage(stage)
    except pstate.IllegalTransition as e:
        raise GateRejected(str(e)) from e
    status = ledger.pipeline_status(hypothesis_id)
    if status != required:
        raise GateRejected(
            f"{stage} 证据要求 {hypothesis_id} 当前状态为 {required!r}，"
            f"实际为 {status or 'backlog'!r}")
    row = ledger.latest(trial_id)
    if (row is None or row.get("status") != "registered"
            or row.get("hypothesis_id") != hypothesis_id
            or row.get("stage") != stage):
        raise GateRejected(
            f"证据计算前必须先登记待消费的 {hypothesis_id}/{stage} "
            f"trial {trial_id!r}（铁律 4）")
    if config_hash is not None and row.get("config_hash") != config_hash:
        raise GateRejected(
            f"trial {trial_id!r} 的登记 config_hash 与证据配置不符")
    if ledger.evidence_entry(trial_id, stage, (
            "vector_screen" if stage == "S3" else "paranoid")) is not None:
        raise GateRejected(
            f"trial {trial_id!r} 已产生过 {stage} 证据——"
            "重试或换参数必须新登记 trial")
    return row


def _check_data_binding(ev: dict, *, data_manifest_hash: str,
                        partitions: list[str], label: str,
                        tick_partitions_only: bool) -> None:
    if ev.get("data_manifest_hash") != data_manifest_hash:
        raise GateRejected(
            f"{label}证据绑定的 data_manifest_hash 与本次 run 不符")
    expected = list(partitions)
    actual = list(ev.get("partitions_read") or ())
    if tick_partitions_only:
        prefix = "curated/ticks/"
        expected = [p for p in expected if p.startswith(prefix)]
        actual = [p for p in actual if p.startswith(prefix)]
    if sorted(actual) != sorted(expected):
        raise GateRejected(
            f"{label}证据绑定的 partitions_read 与本次 run 不符——"
            "不得用其他样本窗口的证据放行")


def check_holdout_partitions(*, stage: str, partitions: list[str],
                             manifest: dict, hypothesis_id: str,
                             ledger: TrialLedger) -> None:
    """holdout 数据锁。

    非 S5 不得触碰锁定 tick；S5 则必须读取非空且**纯 holdout** 的 tick
    分区集，不能用样本内窗口冒充 OOS，也不能混入样本内稀释衰减。
    """
    from engine.stats.holdout import effective_holdout_blocks

    locked: set[str] = set()
    for block in effective_holdout_blocks(manifest).values():
        locked.update(block["locked_partitions"])
    tick_parts = {p for p in partitions if p.startswith("curated/ticks/")}
    hit = locked & tick_parts
    if stage == "S5":
        if not tick_parts or not hit:
            raise GateRejected(
                "S5 必须读取 manifest 锁定的 holdout tick 分区——"
                "样本内窗口不能冒充 OOS")
        outside = tick_parts - locked
        if outside:
            raise GateRejected(
                f"S5 tick 输入只能来自 holdout；发现样本内分区 "
                f"{sorted(outside)}")
        if not ledger.has_holdout_unlock(hypothesis_id):
            raise GateRejected(
                f"S5 读取 holdout 分区 {sorted(hit)} 前必须先解锁（§8.3）")
        return
    if hit:
        raise GateRejected(
            f"分区 {sorted(hit)} 在 holdout 锁定集内——非 S5 阶段不得读取"
            "（§8.3：holdout 单次解锁，防参数选择后重复使用样本外数据）")


def authorize_data_access(*, repo_root: Path, stage: str,
                          partitions: list[str], hypothesis_id: str,
                          ledger: TrialLedger) -> None:
    """在读取任何数据字节之前执行 holdout 授权。

    ``start_run`` 仍会在消费登记前复验；runner/screen 调用本函数是为了
    封住“先读取/执行 holdout，随后正式 run 才拒绝”的时序漏洞。
    """
    manifest_path = Path(repo_root) / "data" / "manifest.json"
    if not manifest_path.exists():
        raise GateRejected("data/manifest.json 不存在——数据未登记不得读取")
    try:
        manifest = json.loads(manifest_path.read_text())
        check_holdout_partitions(
            stage=stage, partitions=list(partitions), manifest=manifest,
            hypothesis_id=hypothesis_id, ledger=ledger)
    except GateRejected:
        raise
    except Exception as e:
        raise GateRejected(f"holdout manifest 校验失败: {e}") from e
