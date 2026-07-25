# GitHub 分支保护 — 决策记录（M0）

## 仓库

`https://github.com/belindacoding/forex_research`（私有，GitHub Free）

## 决策（2026-07-25）

GitHub 免费版私有仓库不支持分支保护。经权衡，决定**不升级 Pro、不转公开**，
接受"无服务端强制"作为已知风险运行。

这意味着 PROJECT_SPEC.md 铁律 1 的执行层降级：**"engine/ 对 strategy-agent
只读"目前是纪律性约束，不是服务端机制**。任何持有本仓库写权限凭证的会话
（人或 agent）技术上都能直接 push main。

## 实际生效的防线（由强到弱）

1. **引擎侧拒绝**（M3 起，机制性）：未登记 ledger 的回测拒跑、dirty tree
   拒跑、ledger 哈希链 CI 校验——**这是本项目真正的核心防线**，与分支
   保护无关，按 spec 原计划交付。
2. **本地 pre-commit hook**（提示层）：按 CRUCIBLE_ROLE 拦截越权路径提交。
3. **本地 pre-push hook**（提示层）：拦截 force push；push 含受保护路径
   变更时打印摘要，留人工反悔窗口。
4. **CI 可见性**：每次 push/PR 跑 make check + 受保护路径标记，事后可审计
   （git log + Actions 历史），但不能阻止合并。

## 已放弃 / 推迟的项

- ~~直接 push main 被远端拒绝~~（M0 原验收项，以本地 hook 演示替代，
  spec §10 M0 已同步注记）
- ~~Require review from Code Owners~~（单账号本就死锁，见 CODEOWNERS 注释）

## 若将来重新评估

任一条件变化即可重启：升级 Pro（$4/月，配置命令在 git 历史
`docs/github-branch-protection.md@b24929e` 中）；或为 agent 建独立
机器账号 + Pro，实现完整的"agent 提交、人批准"机制。
**建议最晚在 M3 引擎成型、开始跑真实回测前重新评估一次。**

## 验收记录

- [x] 2026-07-25 本地 pre-commit hook 拦截越权路径（演示通过）
- [x] 2026-07-25 CI `check` 在 push 上运行且通过
- [x] 2026-07-25 无服务端保护作为已知风险记录（本文件 + spec §14 风险表）
