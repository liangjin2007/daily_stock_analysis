# learning/ — 沪市 A 股 / ETF 推荐：可学习的最小逻辑

这个目录不是第二个运行时，而是**从主仓库抽离出来的教学副本**：只保留做沪市 A 股 / ETF 推荐真正需要的判断逻辑，去掉 Web、桌面、推送、调度、数据库、多 LLM 路由等外围代码。主仓库仍然负责生产运行；这里负责「看懂并改得动」。

- `learningA.py`：可离线运行的纯逻辑（双动量 ETF 轮动 + 简化个股打分），只看代码就能读懂每一步。
- 本文：功能地图、约束分析、逐步学习路线。

## 1. 主仓库现在做了什么（与推荐相关）

| 能力 | 入口 | 核心文件 | 是否依赖 LLM |
| --- | --- | --- | --- |
| 沪市 A 股个股分析 | `python main.py --stocks 600519,...` | `src/core/pipeline.py:400`、`src/analyzer.py:2286`、`src/services/analyzer_service.py:32` | 是 |
| ETF 轮动推荐 | `python main.py --etf-rotation` | `src/core/etf_rotation.py:57`（纯逻辑）、`src/services/etf_rotation_service.py:600` | **否**（纯规则） |
| 选股 / 排名打分 | `SCREENING_ENABLED=true` + 服务调用 | `src/services/screening/scorer.py:92`、`ranker.py:75` | 打分否，LLM 复排是 |
| 大盘复盘 | `--market-review` | `src/core/market_review.py:178`、`src/market_analyzer.py:237` | 是 |
| 买卖点 / 决策信号 | 分析报告后处理 | `src/utils/sniper_points.py:11`、`src/services/decision_signal_extractor.py:43` | 来自 LLM 文本 |

关键点：**沪市没有单独模块**。`60xxxx` / `68xxxx` 走的就是通用个股管线；真正的「推荐」只有两块是可复现的纯规则——ETF 轮动（`src/core/etf_rotation.py`）和选股打分（`src/services/screening/scorer.py`）。`learningA.py` 抽的就是这两块。

## 2. 数据源（零配置即可用）

`data_provider/base.py:1852 _init_default_fetchers()` 按 priority 从小到大尝试（数字越小越先）：

`Efinance(0) → AkShare(1) → Pytdx(2) → Baostock(3) → Yfinance(4) → Tencent(5)`

配置 key 后才启用：TickPlus(0)、Tushare(2)、TickFlow(2)、Longbridge(5)、Futu(2，需 OpenD)。

**ETF 轮动是例外**：`src/services/etf_rotation_service.py:175` 只用 TickPlus / Efinance / AkShare / Baostock / `forward` 模式的 TickFlow，且**必须前复权**，不允许未复权数据兜底。学习副本沿用这条约束：输入必须是前复权收盘价，否则动量会失真。

## 3. 你的两个约束怎么落地

### 3.1 平安证券（券商对接）

仓库**不支持平安证券**。全仓的「平安」都是股票名（中国平安 601318、平安银行 000001），没有它的 CSV parser 或持仓接口。

- 持仓 CSV 导入只支持：`huatai`（华泰）、`citic`（中信）、`cmb`（招商），见 `src/services/portfolio_import_service.py:37`。
- 唯一券商级持仓直连是 Futu OpenD（`src/brokers/futu/portfolio.py:460`，`--portfolio futu`），需要本地 OpenD 和 futu-api，与平安证券无关。

可行做法（按成本从低到高）：

1. **手工维护股票池**：把平安证券里的持仓/自选代码抄成 `STOCK_LIST=600519,510300,...`。零依赖，最稳，也最适合学习阶段。
2. **平安证券导出 CSV → 自己转成通用 columns 再喂给 `parse_import_from_bytes()`**（`src/services/import_parser.py:129`）；需要写一个小转换脚本，属于后续阶段。
3. 不换券商的前提下不要指望自动同步持仓；先把「推荐逻辑」学明白，再补数据入口。

### 3.2 只有 opencode go 账号的 API key

仓库没有 `OPENCODE_API_KEY` 这种 provider，也没有 `opencode go` 专用接入。有两条路：

- **A. `opencode_cli` 后端**（`src/llm/backend_registry.py:14`、`docs/llm-providers.md:23`）：设 `GENERATION_BACKEND=opencode_cli`，它调用**本机已安装的 `opencode` CLI**，凭据由 CLI 自己管理，DSA 不接收也不管理 API key。适合你本机已登录 opencode go 的情况，但**不是 API key 直连**。
- **B. OpenAI 兼容端点（推荐先确认）**：如果这个 opencode go 账号提供 OpenAI Chat Completions 兼容的 base_url，就能用通用通道：

```bash
# 方式一：通用自定义通道（模型名要写 openai/<model>）
LLM_CHANNELS=opencodego
LLM_OPENCODEGO_BASE_URL=https://<你的-endpoint>/v1
LLM_OPENCODEGO_PROTOCOL=openai
LLM_OPENCODEGO_API_KEY=<你的-key>
LLM_OPENCODEGO_MODELS=openai/<model-name>
LITELLM_MODEL=openai/<model-name>
```

或简化的旧路径：`OPENAI_BASE_URL` + `OPENAI_API_KEY` + `OPENAI_MODEL`。解析位置 `src/config.py:2603-2836`，文档 `docs/llm-providers.md:93-104`。

**未验证项**：仓库无法确认你的 opencode go 账号是否真的提供 OpenAI 兼容端点、具体 URL 和可用 model 名。请先向服务方确认；确认前不要盲填。**ETF 轮动完全不需要 LLM**，所以学习阶段可以先零 key 跑通规则部分。

## 4. learningA.py 抽出来的逻辑

### ETF 轮动（双动量，4 条规则）

1. **打分**：`score = close_t / close_{t-L} - 1`（`L` 默认 60 交易日）；可选 `vol_adjusted`（除以 20 日年化波动，下限 5%）或 `composite`（0.4 短 + 0.4 中 + 0.2 长）。
2. **绝对动量闸门**：得分 ≤ 0 的标的不入选；没选满的仓位给防守 ETF（`511880` 货币 ETF）或现金。
3. **换仓缓冲**：已持有标的只要仍合格且分数在阈值内就保留，减少无意义换手。
4. **防未来函数**：信号在周/月最后一个交易日收盘算出，**下一交易日收盘执行**，`learningA.py` 回测里权重从执行日的后一天才开始生效。

### 个股打分（简化）

`screen_score` 默认权重：价值 0.275、流动性 0.1375、稳定性 0.1375、动量 0.2475、活跃度 0.2025（对应 `tech_weight=0.45`，与 `scorer.py:118 normalized_factor_weights()` 一致）。这里只做加权求和；主仓库里更复杂的 reversal / theme_heat / RSI 等分项和 LLM 复排暂时不抽。

## 5. 怎么跑

```bash
# 零配置：合成数据演示（不需要网络、不需要 API key）
python learning/learningA.py --demo

# 用你自己的前复权日线 CSV：第一列 date，每列一个代码
python learning/learningA.py --csv your_forward_adjusted.csv --top-n 2 --lookback 60

# 只看最新信号，不跑回测
python learning/learningA.py --csv your_forward_adjusted.csv --no-backtest

# 默认（不加 --demo/--csv）：全市场模式
python learning/learningA.py
python learning/learningA.py --prompt-only          # 只生成研究简报，不调 opencode
python learning/learningA.py --top-per-side 3 --picks 5 --refresh

# 长期持有模式（熊市防守，只用 jingshui 技能）
python learning/learningA.py --strategy long-term --max-stocks 2000 --max-etfs 0 --long-term-candidates 60 --picks 10
```

`--strategy long-term` 不再看 60 日动量，而是按区间收益、年化波动、最大回撤、距区间高点、是否站上长期均线做长期稳健打分；研究简报只指定 `.opencode/skills/jingshui`（不使用 china-stock-research-orchestrator），按静水的“长线股权红利 / 被错杀优质蓝筹”框架分析，报告写到 `long_term_prompt_<日期>.md` 与 `long_term_picks_<日期>.md`。

全市场模式流程：用 AkShare 当前上市列表拉 `60xxxx` 股票（不含退市），用同花顺/新浪 ETF 列表拉 ETF（剔除未上市/LOF 垃圾代码）→ 代码表缓存 12 小时 → `DataFetcherManager` 并发抓日线（成功缓存 12 小时、失败缓存 1 小时）→ 规则各取前 N → 仅为短名单抓免费基本面（A 股走 AkShare，ETF 跳过）→ 写研究简报并调用本机 `opencode --pure run --format json --file`（`OPENCODE_BIN` 可改路径），在 prompt 中指定 `.opencode/skills/` 的金融 skill 研究次日候选 → 输出 ID / 原因 / 预估涨幅区间并保存到 `learning/reports/`。数据源日志默认静默，加 `--verbose` 才显示逐条 WARNING；`--refresh` 同时刷新代码表与日线缓存。预估涨幅是规则基线 + LLM 情景假设，不是收益承诺。

## 6. 逐步学习路线

- **第 1 步（已完成）**：读懂 ETF 双动量 + 换仓缓冲，跑通 `--demo`。
- **第 2 步**：接真实前复权 ETF 日线，对比 `python main.py --etf-rotation --no-notify` 的输出，逐字段对齐。
- **第 3 步**：把平安证券持仓抄成股票池，接入 `score_a_share()`，先看规则打分，再决定要不要上 LLM 复排。
- **第 4 步**：确认 opencode go 的 OpenAI 兼容端点后，只把 LLM 用在「解释为什么选它」和个股复排，不碰规则核心。
- **第 5 步**：回测加成本、滑点、参数平原检验，再谈实盘。**任何一步都不要跳过前复权校验。**

## 7. 边界

- 这里的代码是教学副本，不是生产入口；改生产逻辑请改 `src/core/etf_rotation.py` 并同步本目录。
- 回测不代表未来收益，不构成投资建议。
- 主仓库的硬约束仍然适用，见根目录 `AGENTS.md`（数据源优先级 / fallback、English 日志、配置同步、CI 门禁）。
