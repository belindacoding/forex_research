"""引擎产证据工件（m5-backlog 第 1 项的 S3/S4 前置证据）。

证据 = `runs/evidence/<hypothesis_id>/<kind>-<trial_id>.json`（runtime 独占
路径）+ ledger `evidence` 行（config_hash = 文件内容 blake3）。闸门核验时
重算文件哈希对照 ledger 行——证据文件被事后改写/伪造，要么哈希对不上，
要么需要篡改哈希链（铁律 4 暴露）。

证据 kind：
- vector_screen   S3 前置：同 trial 的向量化筛选结论（vec 层版本、信号
                  数、悲观成本参数、净期望）
- paranoid        S4 前置：该策略在**子进程隔离**下的 paranoid 通过报告
                  （绑定 git_sha 与 run config_hash——代码或配置一变即失效）
- adversary       S5 前置：对 S4 run 的结构化反驳报告
- stage_stats     S4 后置：从 run artifact 重算的 DSR/WFE
- challenge       S6：路径级 FTMO Monte Carlo 报告
- verdict         evaluator 从上述不可变产物计算的 typed 晋级结论
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from blake3 import blake3

from engine.ledger import TrialLedger

EVIDENCE_VERSION = "evd-1.3.0"  # 1.3: typed verdict / adversary / challenge

KINDS = ("vector_screen", "paranoid", "stage_stats", "adversary",
         "challenge", "verdict")


class EvidenceError(Exception):
    pass


_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def evidence_path(runs_dir: Path, hypothesis_id: str, kind: str,
                  trial_id: str) -> Path:
    if not _SAFE_ID.fullmatch(trial_id):
        raise EvidenceError(
            f"trial_id 含不安全路径字符或过长: {trial_id!r}")
    if not _SAFE_ID.fullmatch(hypothesis_id):
        raise EvidenceError(
            f"hypothesis_id 含不安全路径字符或过长: {hypothesis_id!r}")
    return Path(runs_dir) / "evidence" / hypothesis_id / f"{kind}-{trial_id}.json"


def write_evidence(*, runs_dir: Path, ledger: TrialLedger, trial_id: str,
                   hypothesis_id: str, stage: str, kind: str,
                   payload: dict, ledger_bindings: dict | None = None) -> Path:
    """落盘证据工件并登记 ledger evidence 行。payload 必须可规范化序列化。"""
    if kind not in KINDS:
        raise EvidenceError(f"未知证据类型 {kind!r}（支持 {KINDS}）")
    reserved = {"evidence_version", "kind", "trial_id",
                "hypothesis_id", "stage"}
    overlap = reserved & set(payload)
    if overlap:
        raise EvidenceError(
            f"payload 不得覆盖证据身份字段: {sorted(overlap)}")
    if ledger_bindings is not None:
        mismatch = [k for k, value in ledger_bindings.items()
                    if payload.get(k) != value]
        if mismatch:
            raise EvidenceError(
                f"证据文件与 ledger bindings 不一致: {sorted(mismatch)}")
    from engine.backtest.run import canonical_json_bytes
    doc = {"evidence_version": EVIDENCE_VERSION, "kind": kind,
           "trial_id": trial_id, "hypothesis_id": hypothesis_id,
           "stage": stage, **payload}
    raw = canonical_json_bytes(doc) + b"\n"
    p = evidence_path(runs_dir, hypothesis_id, kind, trial_id)
    if ledger.evidence_entry(trial_id, stage, kind) is not None:
        raise EvidenceError(
            f"trial {trial_id!r} 已有 {stage}/{kind} 证据——"
            "同一登记不得重复试验")
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        # 固定路径配 O_EXCL：并发证据生产不能互相覆盖后再争 ledger 行。
        with p.open("xb") as f:
            f.write(raw)
        ledger.record_evidence(
            trial_id=trial_id, hypothesis_id=hypothesis_id, stage=stage,
            kind=kind, path=str(p.relative_to(Path(runs_dir))),
            content_hash=blake3(raw).hexdigest(), bindings=ledger_bindings)
    except FileExistsError as e:
        raise EvidenceError(
            f"证据路径已存在，拒绝覆盖: {p}——请使用新 trial_id") from e
    except BaseException:
        # ledger 追加失败时本次文件不是有效证据，清理后允许修复账本再重试。
        p.unlink(missing_ok=True)
        raise
    return p


def load_verified_evidence(*, runs_dir: Path, ledger: TrialLedger,
                           trial_id: str, stage: str, kind: str,
                           hypothesis_id: str) -> dict:
    """核验并读取证据：ledger 行存在 + 文件存在 + 内容哈希一致。
    任一不满足抛 EvidenceError（fail-closed）。"""
    row = ledger.evidence_entry(trial_id, stage, kind)
    if row is None:
        raise EvidenceError(
            f"trial {trial_id!r} 在 {stage} 阶段没有 {kind} 证据登记")
    if row.get("hypothesis_id") != hypothesis_id:
        raise EvidenceError(
            f"证据 ledger 行属于 {row.get('hypothesis_id')!r}，"
            f"不能用于 {hypothesis_id!r}")
    root = Path(runs_dir).resolve()
    p = (root / row["evidence_path"]).resolve()
    if not p.is_relative_to(root):
        raise EvidenceError(
            f"证据路径越出 runs_dir: {row['evidence_path']!r}")
    if not p.is_file():
        raise EvidenceError(f"证据文件缺失: {p}")
    raw = p.read_bytes()
    if blake3(raw).hexdigest() != row["config_hash"]:
        raise EvidenceError(
            f"证据文件 {p} 内容与 ledger 登记哈希不符——文件被改动")
    doc = json.loads(raw)
    if (doc.get("trial_id") != trial_id or doc.get("kind") != kind
            or doc.get("stage") != stage
            or doc.get("hypothesis_id") != hypothesis_id):
        raise EvidenceError(f"证据文件 {p} 身份字段与查询不符")
    doc["_verified_content_hash"] = row["config_hash"]
    return doc
