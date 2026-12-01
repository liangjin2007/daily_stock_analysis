# AGENTS.md

本仓库 AI 协作规则的唯一真源。与代码/脚本/工作流冲突时以可执行内容为准，并顺手修正本文档。路径细则见 `.github/copilot-instructions.md` 与 `.github/instructions/*.instructions.md`。

## 目录边界与入口
- 后端 `src/`、`data_provider/`、`api/`、`bot/`；Web `apps/dsa-web/`（Vite+React）；桌面 `apps/dsa-desktop/`（Electron）；文档站 `apps/dsa-site/`；流水线/部署 `scripts/`、`.github/workflows/`、`docker/`。改动留在边界内，复用现有 service/repository/schema 与 fallback，不建平行实现。
- 入口：`main.py`（CLI/分析）、`server.py` / `api.app:app`（FastAPI）。常用 flag：`--debug|--dry-run|--stocks|--portfolio|--schedule|--market-review|--backtest|--etf-rotation|--doctor|--serve|--serve-only|--webui|--webui-only`；`--portfolio` 覆盖 `--stocks`，`--doctor` 独立运行并忽略其它 flag。
- `learning/` 是教学副本，不是第二个运行时：`learningA.py` 保留沪市 A 股 / ETF 推荐的最小纯逻辑（抽自 `src/core/etf_rotation.py` 与 `src/services/screening/scorer.py`）；默认全市场模式免费抓所有 `60xxxx` 与 ETF 日线、仅为规则短名单补基本面，再调本机 `opencode` CLI 用 `.opencode/skills/` 研究次日候选（`--demo` 为离线演示），`learning/README.md` 记录能力地图与学习路线。改生产逻辑仍改 `src/`，并同步这两份；不要在这里复制 Web/推送/调度/多 LLM 路由。ETF 轮动是纯规则、不调 LLM；只在前复权价上算动量。仓库不支持平安证券作为券商，opencode go 的 API key 不是内置 provider（通用 OpenAI 兼容通道或 `opencode_cli`）。
- `.opencode/skills/` 是用户本地新增的金融研究技能，不是仓库治理技能，也不是生产入口：`china-stock-research-orchestrator` 为总入口，按 `references/routing-matrix.md` 路由六个核心模块（`strategy-business-transition`、`business-decomposition-order-quality`、`financial-health`、`industry-competition-moat`、`risk-warning-catalysts`、`valuation-investment-strategy`），共享引用/模板在 `shared/`，另有 `jingshui`。输出默认简体中文，关键事实须附可访问来源，严格区分 `事实`/`解读`/`待验证问题`；与 `.agents/skills/` 的 `analyze-pr` 等不是一回事。
- 这些本地技能未纳入 `scripts/check_ai_assets.py` 治理校验，也不保证其它 checkout 存在；其目录内的 `.py` 仍会被根目录 flake8 critical 扫描（`setup.cfg` 未排除 `.opencode`）。

## 命令
```bash
python main.py --dry-run                 # 仅取数不分析
python main.py --stocks 600519,hk00700,AAPL
uvicorn server:app --reload --host 0.0.0.0 --port 8000
python -m pytest -m "not network"        # 离线默认；标记 unit/integration/network
./scripts/ci_gate.sh                     # all；可分阶段 syntax|flake8|deterministic|offline-tests
python -m py_compile <changed_py_files>
python scripts/check_ai_assets.py        # 改治理资产后必跑
python learning/learningA.py --demo      # 学习副本：零配置离线演示
cd apps/dsa-web && npm ci && npm run lint && npm test && npm run build
cd apps/dsa-desktop && npm install && npm test && npm run build   # 先构建 Web
```
- Windows 跑 `ci_gate.sh` 需 Git Bash/WSL；源码安装用短路径。CI 后端测试用 `PYTEST_SPLITS=3` / `PYTEST_GROUP` 分片。
- 格式：black/isort/flake8 行宽 120；pytest `testpaths=tests`，跳过 `.claude`/`.agents`/`node_modules` 等。

## CI / 验证（阻断项）
- 必过：`ai-governance`、`backend-gate`、`docker-build`、`web-gate`、`desktop-tests`、`site-gate`、`desktop-futu-package-windows`、`desktop-futu-package-macos`、`ci-gate`；变更检测与 `backend-tests (1/3)`..`(3/3)` 触发时必过。
- 非阻断：`network-smoke`（`pytest -m network`）、`pr-review`（只读 AI 审查）。`release` 由 tag/手动触发。
- `docs/*.md` 与 `tests/fixtures/**` 是离线测试消费的契约资产：纯文档改动也会触发 `docs-contract-tests`，别当作「只是改文档」。
- 按改动面验证：后端优先 `ci_gate.sh`，最低 `py_compile` + 最近的确定性测试；API/Schema/认证改动要评估 Web/Desktop 兼容并构建受影响客户端；网络/三方依赖先离线验证 timeout/retry/fallback，未在线验证须写明。

## 硬规则
- 未经确认不执行 `git commit`/`tag`/`push`、`gh pr create|merge|close`；commit 用英文且不加 `Co-Authored-By`。PR 标题建议 `<fix|feat|refactor|docs|chore|test|ci>: ...`，不加 `[codex]`/`copilot` 等工具前缀。
- 不写死密钥、账号、路径、模型名、端口与环境差异逻辑；新配置同步 `.env.example` + 文档，并评估本地/Docker/Actions/API/Web/Desktop；默认「不配置可运行，配置后增强」，避免互斥开关。
- `README.md` 只放首页级信息，细则进 `docs/*.md`；`docs/CHANGELOG.md` 由发版流程汇总，常规 PR 不手写；双语文档改一份时评估另一份，未同步须说明。
- 改报告格式/渲染或 Web UI：PR 描述附受影响页面/报告截图（前后对比优先），一次性验收截图不入库。
- 运行日志用简洁英文（`scripts/check_english_logs.py` 校验）；用户可见报告、通知、机器人回复、Web UI 保留多语言（`REPORT_LANGUAGE`）。
- 稳定性：单一数据源/通知渠道失败不得拖垮主流程；API/Schema/报告载荷改动优先追加字段、保留旧字段；`data_provider/` 改动保持 provider 优先级、归一化、timeout/retry 与降级语义。
- 修改 `src/services/image_stock_extractor.py` 的 `EXTRACT_PROMPT` 时，PR 描述须附完整最新 prompt。自动 tag 默认 opt-in（commit title 含 `#patch`/`#minor`/`#major`），手动 tag 用 annotated tag。

## PR / Issue 工作流
- 分析或审查前先刷新基线：`git status --short` + `git fetch --all --prune`；仅当工作区干净且当前分支可 fast-forward 时 `git pull --ff-only`，否则用已 fetch 的 refs/PR head，不切分支/stash/reset。
- 技能真源 `.agents/skills/`（`analyze-pr`/`analyze-issue`/`fix-issue`），`.claude/skills/` 为同步副本，`CLAUDE.md` 指向 `AGENTS.md`；PR 审查按 `analyze-pr/SKILL.md`（文件覆盖账本 + 14 维影响面 + 因果链 + 描述/diff 核对）。本地审查产物默认只在对话输出，仅用户要求时写入 `.reviews/`（gitignored）。
- 合入硬阻断仅限：正确性/安全问题、阻断型 CI 未过、描述与 diff 实质矛盾、不可逆变更未写恢复路径、反复未收敛的契约漂移/补丁堆叠/验证失真。「做减法/必要性评估」是给维护者的取舍建议，不是硬阻断；正常 bug 修复、稳定性、文档纠偏不应被机械拦截。
- 收到 review 反馈须逐条列根因，排查同一语义的全部入口（runtime/API/Web/CLI/docs/workflow/tests）并补回归测试，不打局部补丁。
- 交付说明按「改了什么（`path:line`）/ 行为变化 / 影响面 / 验证与未验证项 / 不可逆变更」组织，避免空泛套话。
