## 变更概述

<!-- 简明说明本次 PR 解决了什么问题、改了什么，以及为什么要这样改。 -->

## 关联议题

<!-- 如有关联 Issue，请填写 Closes #123 或 Related to #123。 -->

## 变更类型

- [ ] 问题修复（Bug fix）
- [ ] 新功能或插件（Feature / Plugin）
- [ ] 重构或性能优化（Refactor / Performance）
- [ ] 文档或配置改进（Docs / Config）

## 验证清单

- [ ] 已运行测试：`uv run python -m pytest -q`（Windows 下请设置 `LITELLM_LOCAL_MODEL_COST_MAP=True`）
- [ ] 已通过静态检查：`uv run ruff check src tests examples scripts` 与 `uv run ruff format --check src tests examples scripts`
- [ ] 已通过类型检查：`uv run pyright`
- [ ] 如有前端改动，已通过 `npm run typecheck`、`npm test`、`npm run build`
- [ ] 如有配置或公开能力变化，已同步更新对应文档与示例

## 补充说明

<!-- 破坏性变更、迁移注意事项、截图或实机验证结果（如适用）。 -->
