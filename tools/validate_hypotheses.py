#!/usr/bin/env python3
"""hypotheses/ 全量校验（make check 接入，M5）。

- 每份 H-*.md 过 schema 校验器（§7.7：三类 kind 各自的必填面）
- ledger 存在时另验 frontmatter status 镜像与 ledger 权威状态一致
  ——手改 status 或迁移中途失败在 CI 暴露（修复：crucible stage --sync）

目录为空 = 通过（M5 交付的是设施；实例由 strategy-agent 会话产生）。
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from engine.ledger import LedgerError, TrialLedger              # noqa: E402
from engine.pipeline.hypothesis import (HypothesisError,        # noqa: E402
                                        parse_hypothesis,
                                        validate_hypothesis)


def main() -> int:
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO / "hypotheses"
    files = sorted(root.glob("H-*.md"))
    if not files:
        print(f"✓ {root} 无 hypothesis 文件（空 backlog 合法）")
        return 0
    ledger = TrialLedger(REPO / "ledger" / "trials.jsonl")
    try:
        ledger.verify_chain()
        ledger_ok = True
    except LedgerError as e:
        print(f"✗ ledger 校验失败（状态镜像检查跳过不了这个）: {e}")
        return 1
    problems = 0
    for f in files:
        try:
            validate_hypothesis(f, repo_root=REPO)
        except HypothesisError as e:
            print(f"✗ {e}")
            problems += 1
            continue
        if ledger_ok:
            hyp = parse_hypothesis(f)
            authoritative = ledger.pipeline_status(hyp.id) or "backlog"
            mirror = hyp.status
            # deferred 是 backlog 的引擎外标注（无迁移记录时允许）
            if mirror != authoritative and not (
                    authoritative == "backlog" and mirror == "deferred"):
                print(f"✗ {f.name}: frontmatter status={mirror!r} 与 ledger "
                      f"权威状态 {authoritative!r} 不一致——status 不得手改"
                      "（crucible stage --sync 可修复镜像）")
                problems += 1
                continue
        print(f"✓ {f.name}")
    if problems:
        print(f"✗ {problems} 份 hypothesis 未通过")
        return 1
    print(f"✓ 全部 {len(files)} 份 hypothesis 通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
