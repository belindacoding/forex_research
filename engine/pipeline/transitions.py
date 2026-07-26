"""状态迁移工具（§4：status 由校验工具写入，不得手改）。

权威状态在 ledger（transition 行，哈希链保护）；hypothesis 文件的
frontmatter `status` 只是人类可读镜像。迁移顺序：先落账（锁内验证
合法性 + 阶段 run 佐证），后改写文件镜像——中途失败时以 ledger 为准，
`sync_status_mirror` 可随时把文件拉回一致。

进入 s1 前强制通过 hypothesis 校验器（S1 的晋级条件就是 schema 校验，
§4 表第一行）。
"""

from __future__ import annotations

import re
from pathlib import Path

from blake3 import blake3

from engine.ledger import TrialLedger
from engine.pipeline.hypothesis import (preregistration_hash,
                                        validate_hypothesis)
from engine.pipeline.state import check_transition, verdict_stage_for_transition

_STATUS_LINE = re.compile(r"^status:\s*\S+.*$", re.MULTILINE)


class TransitionError(Exception):
    pass


def hypothesis_file(repo_root: Path, hypothesis_id: str) -> Path:
    return Path(repo_root) / "hypotheses" / f"{hypothesis_id}.md"


def _rewrite_status(path: Path, to_status: str) -> bytes:
    text = path.read_text(encoding="utf-8")
    m = re.match(r"\A---\n(.*?)\n---\n", text, re.DOTALL)
    if not m:
        raise TransitionError(f"{path}: 缺少 frontmatter，无法写 status")
    front = m.group(1)
    if not _STATUS_LINE.search(front):
        raise TransitionError(f"{path}: frontmatter 无 status 字段")
    new_front = _STATUS_LINE.sub(f"status: {to_status}", front, count=1)
    new_text = text[:4] + new_front + text[len("---\n") + len(front):]
    return new_text.encode("utf-8")


def transition(*, repo_root: Path, ledger: TrialLedger, hypothesis_id: str,
               to_status: str) -> dict:
    """执行一次状态迁移：合法性由 ledger 锁内验证；backlog→s1 另需
    hypothesis 校验器通过。返回落账的 ledger 行。"""
    path = hypothesis_file(repo_root, hypothesis_id)
    if not path.is_file():
        raise TransitionError(f"hypothesis 文件不存在: {path}")

    current = ledger.pipeline_status(hypothesis_id) or "backlog"
    current_prereg = preregistration_hash(path)
    if current != "backlog":
        frozen = ledger.preregistration_hash(hypothesis_id)
        if frozen is None:
            raise TransitionError(
                f"{hypothesis_id} 的 S1 ledger 行缺 prereg_hash——"
                "无法证明预注册内容未被事后改写")
        if current_prereg != frozen:
            raise TransitionError(
                f"{hypothesis_id} 的预注册内容在 S1 后被改动——"
                "判定标准、假设与结构断点方案均已冻结；仅 status/结论可变")
    check_transition(current, to_status)          # 早失败（友好报错）；权威判定仍在 ledger 锁内
    if to_status == "s1":
        validate_hypothesis(path, repo_root=repo_root)   # 不过直接抛，不落账
    verdict_stage = verdict_stage_for_transition(current, to_status)
    if verdict_stage is not None:
        from engine.pipeline.verdict import (VerdictError,
                                             verify_transition_verdict)
        try:
            verify_transition_verdict(
                runs_dir=Path(repo_root) / "runs", ledger=ledger,
                hypothesis_id=hypothesis_id, stage=verdict_stage,
                current_status=current, target_status=to_status,
                prereg_hash=current_prereg)
        except VerdictError as e:
            raise TransitionError(
                f"{hypothesis_id} 无法迁移到 {to_status}: {e}") from e

    new_bytes = _rewrite_status(path, to_status)
    row = ledger.record_transition(
        hypothesis_id, to_status, blake3(new_bytes).hexdigest(),
        prereg_hash=current_prereg)
    path.write_bytes(new_bytes)                   # 落账成功后写镜像
    return row


def sync_status_mirror(*, repo_root: Path, ledger: TrialLedger,
                       hypothesis_id: str) -> str:
    """把文件镜像同步到 ledger 权威状态（迁移中途失败后的修复通道），
    返回权威状态。"""
    status = ledger.pipeline_status(hypothesis_id)
    if status is None:
        raise TransitionError(f"{hypothesis_id} 无迁移记录（仍在 backlog）")
    path = hypothesis_file(repo_root, hypothesis_id)
    path.write_bytes(_rewrite_status(path, status))
    return status
