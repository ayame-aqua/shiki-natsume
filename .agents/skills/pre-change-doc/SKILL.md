---
name: pre-change-doc
description: >-
  Drafts the versioned pre-change development document in docs/变更/v0.x.md
  before editing any source or config files. Use before starting any feature,
  bugfix, refactor, or optimization in this repository.
---

# 修改前撰写开发文档（Doc-First）

在修改任何源码、配置或前端文件之前执行本流程，确保每次改动都有清晰的版本号、目标、边界与验收标准。

## 执行步骤

1. **确定下一版本号**
   - 运行 `git tag --sort=v:refname`，取最新 `v0.x`，将小版本 `+1` 作为本轮版本号（例如 `v0.67` -> `v0.68`）。
   - 只增不改旧 tag。

2. **创建开发文档 `docs/变更/<版本>.md`**
   - 按下方模板在动代码前落盘，明确改动范围与「未做」边界（防止范围蔓延或越阶段开发）。

3. **确认合规边界**
   - 核对 `.cursor/rules/natsume.mdc`：不越过硬依赖阶段（如 P5 未验收不接 QQ/微信登录）、不引入密钥/权重/未授权资源。

4. **开始实现**
   - 文档创建完毕后再编辑源码与测试。
   - 代码改完后，进入 `ci-and-release` 技能：回填实际改动清单与验证结果，并跑 CI 与推送。

## 文档模板（`docs/变更/v0.x.md`）

```markdown
# v0.x 开发文档

| 项 | 内容 |
| --- | --- |
| 版本 | v0.x |
| 日期 | YYYY-MM-DD |
| Git tag | `v0.x` |
| 前序 | [v0.prev](v0.prev.md) |
| 类型 | 功能 / 优化 / 修复 / 规范 — 简短标题 |

## 做什么

一句话到一段话说明本轮要达成的具体效果。

## 为什么

说明背景、痛点或实测发现的问题。

## 改动计划（完成后回填实际改动）

- `path/to/file`：做了什么改动
- `tests/test_xxx.py`：新增或更新了哪些验证

## 验证标准

- `ruff check src tests` 与 `ruff format --check src tests` 通过
- `pytest` 全绿（含本轮新增单测）
- `node --test desktop/window_bounds.test.js` 通过
- `python -m compileall -q src` 通过

## 未做

- 明确列出本轮刻意不做的事项
```
