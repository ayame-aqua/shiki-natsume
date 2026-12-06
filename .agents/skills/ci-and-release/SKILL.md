---
name: ci-and-release
description: >-
  Runs all local CI checks matching .github/workflows/ci.yml, updates version
  metadata and changelog records, creates a compliant commit and annotated tag,
  and pushes main and the version tag to origin. Use after finishing any code,
  config, rule, or doc change in this repository.
---

# 开发后全量 CI 验证与发版推送

所有改动完成后，按本清单逐项通过再交付。**禁止跳过本地 CI，禁止修改 `git config`，禁止覆盖已发布旧 tag。**

## 清单

```text
- [ ] 1. 回填 docs/变更/<版本>.md 并同步版本号
- [ ] 2. 运行全量本地 CI（lint / format / compile / node test / pytest）
- [ ] 3. 审查 git status 与 git diff（确保无敏感文件）
- [ ] 4. 提交并打 annotated tag
- [ ] 5. 推送 main 与 tag 到 origin
```

## 1. 回填文档与版本元数据

- 更新 `docs/变更/<版本>.md` 中的实际改动文件列表与验证结果。
- 追加一行到 `docs/变更/README.md`。
- 更新以下版本号至本轮版本：
  - `docs/开发计划/开发文档.md` 顶部表格的 `版本` 字段
  - `pyproject.toml` 中的 `version = "0.x.0"`
  - `README.md` 中的当前版本描述（如有）

## 2. 本地全量 CI（Windows PowerShell 5.1 兼容）

逐条执行并检查 `$LASTEXITCODE` 为 `0`；若 `ruff format --check` 失败，先执行 `.\.venv\Scripts\ruff format src tests` 后重跑全部检查：

```powershell
.\.venv\Scripts\ruff check src tests; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
.\.venv\Scripts\ruff format --check src tests; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
.\.venv\Scripts\python -m compileall -q src; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
node --check web/app.js; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
node --check desktop/main.js; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
node --test desktop/window_bounds.test.js; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
.\.venv\Scripts\pytest -q; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
```

## 3. 安全与 diff 自查

执行 `git status -s` 与 `git diff --stat`，确认**绝对不包含**：
- `.env` 或任何 API Key / Token
- `data/`、数据库、向量索引、TTS 缓存、截屏
- 模型权重、参考 wav、官方拆包资源

## 4. 提交与打 Tag

禁止执行 `git config`。始终使用 `-c` 传入仓库约定作者：

```powershell
git add -A
git -c user.name="ayame-aqua" -c user.email="ayameaqua.lewis.tang@gmail.com" commit -m "v0.x: <简明英文或中文摘要>"
git -c user.name="ayame-aqua" -c user.email="ayameaqua.lewis.tang@gmail.com" tag -a v0.x -m "v0.x: <简明摘要>"
```

## 5. 推送并确认远端状态

```powershell
git push origin main
git push origin v0.x
```

若推送后 `.github/workflows/ci.yml` 变红，修复问题并按流程发**下一小版本**（`v0.(x+1)`），不要改写旧 tag。
