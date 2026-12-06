---
description: 四季夏目仓库强制开发纪律：改前先写开发文档，改完必过 CI 并 git push
---

# 四季夏目（shiki-natsume）项目工作流规则

本仓库所有代码、配置或架构改动必须严格遵守以下两道门禁，不得跳过：

## 门禁 1：修改前先写开发文档（Doc-First）

动任何业务代码或配置前，必须先激活并执行 `.agents/skills/pre-change-doc/SKILL.md`：

1. 运行 `git tag --sort=v:refname` 取最新 `v0.x`，小版本 `+1` 作为本轮版本号（只增不改旧 tag）。
2. 新建 `docs/变更/<版本>.md`，先写清：**做什么、为什么、计划改哪些文件、验证标准、明确不做**。
3. 确认边界符合 `.cursor/rules/natsume.mdc` 与阶段纪律（不越阶段开发、不引入密钥/未授权资源）。
4. 只有本轮开发文档落盘后，才开始编辑源码。

## 门禁 2：开发完必过 CI 并 `git push`（CI + Release）

代码与测试修改完成后，必须激活并执行 `.agents/skills/ci-and-release/SKILL.md`：

1. 回填 `docs/变更/<版本>.md` 的实际改动清单与验证结果，并同步更新：
   - `docs/变更/README.md`（追加本版本索引）
   - `docs/开发计划/开发文档.md`（头部版本号）
   - `pyproject.toml`（`version = "0.x.0"`）
   - `README.md`（当前版本号，如适用）
2. 本地完整通过与 `.github/workflows/ci.yml` 等价的全量 CI 检查，有失败必须修到全绿：
   - `ruff check src tests`
   - `ruff format --check src tests`
   - `pytest`
   - `node --test desktop/window_bounds.test.js`
   - `python -m compileall -q src`
3. 检查 `git status` / `git diff`，确保无 `.env`、密钥、`data/`、权重、官方拆包资源。
4. **禁止修改 `git config`**。使用仓库约定作者信息提交并打 annotated tag：
   - `git -c user.name="ayame-aqua" -c user.email="ayameaqua.lewis.tang@gmail.com" commit -m "<版本>: <简述>"`
   - `git -c user.name="ayame-aqua" -c user.email="ayameaqua.lewis.tang@gmail.com" tag -a <版本> -m "<版本>: <简述>"`
5. 推送主分支与标签：`git push origin main` 与 `git push origin <版本>`；若远端 CI 失败，修复后发**下一小版本**，严禁强推或改旧 tag。

## 编码底线

- 遵守 `.cursor/rules/natsume.mdc`、`.cursor/rules/alibaba-handbook.mdc` 与 `.cursor/rules/python.mdc`。
- 角色固定为 **四季夏目**（`characters/natsume.md`），不写成通用助手，不写成亚托莉。
