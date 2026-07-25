# GitHub 受保护分支配置清单（M0 · 人工执行）

> 铁律 1 的真正执行层。本地 pre-commit hook 只是提示，做完本清单之前，
> "engine/ 只读"没有机制保障。

## 1. 创建远端仓库

- GitHub 上新建 **私有**仓库（名字随意，如 `crucible`）
- 本地关联并推送：
  ```bash
  git remote add origin git@github.com:<你的用户名>/<仓库名>.git
  git push -u origin main
  ```

## 2. 替换 CODEOWNERS 占位符

- 把 `.github/CODEOWNERS` 中所有 `@GITHUB-OWNER` 替换为你的 GitHub 用户名并提交

## 3. 分支保护规则（Settings → Branches → Add branch ruleset / protection rule）

对 `main` 分支启用：

- [x] **Require a pull request before merging** —— 禁止直接 push 到 main
- [x] **Require review from Code Owners** —— 触及受保护路径的 PR 必须 code owner 批准
- [x] **Require status checks to pass**，勾选 `check`（CI 的 make check 任务）
- [x] **Do not allow bypassing the above settings**（含管理员）
  - 注意：勾了这条你自己也要走 PR。若嫌麻烦可以不勾，但要清楚
    这意味着"人可以绕过，agent 不能"——取决于你信任边界画在哪
- [x] **Block force pushes**

## 4. 验收（对应 PROJECT_SPEC.md M0）

```bash
# 1) 直接 push 到 main 被拒
echo x >> README.md && git add README.md && git commit -m test && git push
# 期望：remote rejected（protected branch）

# 2) 触及 engine/ 的 PR 被标记
# 开一个修改 engine/ 下任意文件的 PR，期望：
#   - CI 的 protected-paths job 在 summary 中输出 ⛔ 标记
#   - PR 显示 "Review required from code owners"
```

完成后在本文件末尾记录日期，M0 才算验收通过。

---

配置完成日期：＿＿＿＿＿＿（待填）
