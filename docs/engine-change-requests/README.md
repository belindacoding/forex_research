# 引擎变更请求

strategy-agent 无权修改 `engine/`、`symbols/`、`mql5/include/Crucible/`、`tools/`。
需要引擎变更时，在本目录创建 `ECR-<编号>-<短名>.md`，然后**停下来等人工审批**。

模板：

```markdown
# ECR-001: <一句话标题>

- 提出者角色: strategy-agent
- 日期: YYYY-MM-DD
- 关联假设: H-xxx（如适用）

## 需要什么变更
<具体到接口/行为，不是"改进一下"。>

## 为什么现有引擎无法满足
<引用现有接口的具体限制。>

## 不改的代价
<阻塞了哪个阶段（S1–S8）的哪一步。>

## 审批
- [ ] 人工批准（批准后由 engine-maintainer 角色实现，走 PR）
```
