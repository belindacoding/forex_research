# GitHub 分支保护 — 已应用配置与信任模型（M0）

> 铁律 1 的真正执行层。本地 pre-commit hook 只是提示层。

## 仓库

`https://github.com/belindacoding/forex_research`（私有）

## 目标 main 分支保护配置（待 GitHub Pro 升级后经 gh api 应用）

> **状态 2026-07-25**：仓库已 push，但分支保护被 GitHub 免费版拒绝
> （私有仓库需 Pro）。已决定升级 Pro；升级完成前，服务端保护**未生效**，
> 铁律 1 暂时只有本地 hook + ECR 纪律支撑。升级后按下表重新应用并验收。

| 设置 | 值 | 效果 |
|---|---|---|
| Required status checks | `check`（strict） | 任何进入 main 的 commit 必须先通过 CI 的 make check；**直接 push 会因缺少状态检查被拒** |
| Enforce admins | ✅ | 管理员（账号本人）同样不能直接 push main |
| Require PR reviews | ❌（见下） | — |
| Force push / 删除分支 | ❌ 禁止 | 历史不可改写，append-only 目录可信 |

## 为什么没有强制 code owner review

这是单账号仓库，且 agent 使用的就是账号本人的凭证——**服务端无法区分
"你"和"agent"**。GitHub 不允许 approve 自己的 PR：

- 若要求 1 个 approve + enforce admins → 所有 PR 永远无法合并（死锁）
- 若允许管理员绕过 → agent 持有同一身份，同样能绕过（保护失效）

因此当前的机制边界是：**没有任何身份能把未过 CI 的代码送进 main，
所有变更必须走 PR + CI**；但"人工批准 engine/ 变更"这一环节暂时靠
工作流纪律（agent 的 ECR 流程 + 本地 hook），不是服务端强制。

## 可选加固：agent 机器账号（建议在 M3 引擎成型前完成）

1. 注册第二个 GitHub 账号（如 `belinda-crucible-bot`），邀请为仓库 collaborator（Write 权限）
2. agent 侧改用 bot 账号的凭证（`gh auth login` 或 deploy key）
3. 分支保护追加：Require pull request reviews（1 个 approve）+
   Require review from Code Owners
4. 效果：agent（bot）提交的 PR 触及受保护路径时，必须由你（code owner）
   批准才能合并——铁律 1 至此完全机制化

## 验收记录

- [ ] GitHub Pro 升级完成，保护配置 API 应用成功
- [ ] 直接 push main 被远端拒绝（required status check 缺失）
- [ ] CI `check` 任务在 push/PR 上运行
- [ ] 首个触及 engine/ 的 PR 验证 protected-paths 标记（待 M1 首个 PR）
