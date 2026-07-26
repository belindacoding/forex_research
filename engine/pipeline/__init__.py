"""S1–S8 假设流水线（PROJECT_SPEC.md §4/§10 M5，docs/m5-backlog.md）。

子模块：
- state           状态机（合法迁移、run 阶段准入查询）
- hypothesis      三类 hypothesis schema 的模板与校验器（§7.7）
- transitions     状态迁移的 ledger 落账与文件镜像
- evidence        引擎产的证据工件 + ledger 内容哈希绑定
- gates           run 协议的阶段准入闸门（状态机查询 + 证据核验）
- verdict         S2–S6 typed evaluator verdict
- statistics      从 S4 run 重算 DSR/WFE
- challenge       S6 FTMO Monte Carlo 原子 run
- contract_check  策略编写契约的静态检查（随机性施种源等）
- runner          统一策略 runner（特征重建、S4 paranoid 前置、S2 screen）
- paranoid_worker 子进程隔离的 paranoid 重跑入口
"""

from engine.pipeline.state import (  # noqa: F401
    PIPELINE_VERSION,
    IllegalTransition,
    is_legal_transition,
    required_status_for_stage,
    run_stage_allowed,
)
