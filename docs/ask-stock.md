# 问股功能设计与数据表映射

本功能参考 `daily_stock_analysis` 的 `/chat` 问股链路，在 SixRabbits Stock 中采用同一类核心模式：

```text
Vue 问股页面 -> POST /api/agent/chat(chat_mode=stock) -> 流式 ReAct Agent
-> LLM Tool Calling -> TuShare/Tavily 工具 -> 工具结果回填模型 -> SSE 返回前端
```

## daily_stock_analysis 表结构分析

`daily_stock_analysis/data/stock_analysis.db` 当前包含 31 张业务表，可以按能力分为这些组：

| 分组 | 表 | 用途 |
| --- | --- | --- |
| 行情分析 | `stock_daily`, `analysis_history`, `fundamental_snapshot` | 日线、分析报告、基本面快照 |
| 问股会话 | `conversation_messages`, `conversation_summaries`, `agent_provider_turns`, `llm_usage` | 多轮消息、上下文压缩、模型调用轨迹、用量统计 |
| 新闻情报 | `news_intel`, `intelligence_items`, `intelligence_sources` | 搜索结果、资讯源、情报条目 |
| 决策信号 | `decision_signals`, `decision_signal_feedback`, `decision_signal_outcomes` | 交易观察信号、反馈和事后评估 |
| 回测 | `backtest_results`, `backtest_summaries` | 分析建议的后验评估 |
| 组合 | `portfolio_accounts`, `portfolio_positions`, `portfolio_trades`, `portfolio_position_lots`, `portfolio_daily_snapshots`, `portfolio_cash_ledger`, `portfolio_fx_rates`, `portfolio_corporate_actions` | 账户、持仓、交易、快照和汇率 |
| 告警 | `alert_rules`, `alert_triggers`, `alert_notifications`, `alert_cooldowns` | 告警规则、触发、通知和冷却 |
| 迁移 | `schema_migrations` | 数据库迁移记录 |

SixRabbits Stock 已有可承接的表：

| DSA 表 | SixRabbits Stock 对应表 | 当前处理 |
| --- | --- | --- |
| `stock_daily` | `daily_bars` | TuShare 日线会写入 `daily_bars` |
| `news_intel` / `intelligence_items` | `documents` | Tavily 搜索结果会尽量写入 `documents` |
| `conversation_messages` | `ai_chat_messages` | 问股会话复用现有 AI 聊天消息表 |
| `agent_provider_turns` | 暂无 | 后续可补模型调用轨迹表 |
| `llm_usage` | 暂无 | 后续可补用量统计表 |
| `analysis_history` | `agent_reports` | 后续可把高价值问股结论沉淀为报告 |

## 本次落地范围

后端新增股票工具：

```text
resolve_stock        股票代码/名称解析
get_tushare_daily    获取 TuShare 日线并缓存 daily_bars
get_pro_bar          通过官方 tushare SDK 获取复权/多周期/均线/换手量比综合行情（桥接后台数据源网关）
list_tushare_apis    按分类、范围检索 TuShare 接口及参数
tushare_query        通用白名单透传（含 pro_bar SDK 路由、*_vip 季度批量、外汇/期货/美韩宏观等）
analyze_daily_bars   计算 MA、量比、支撑压力、回撤和风险点
search_stock_news    使用 Tavily Search 搜索消息面
```

前端新增“问股”页面：

```text
frontend/src/views/AskStockView.vue
```

它复用现有 SSE 事件：

```text
model_selected
reasoning_delta
content_delta
content_end
action
observation
error
done
```

## 2026-12-15 海外 AI 产业链、融资融券统计和期权品种

问股和数字人都可以用 `list_tushare_apis` 查目录，再用 `tushare_query` 按需取数。管理端的 `GET /api/tushare/catalog` 读取同一目录。以下六个只读接口沿用项目已有的数据源配置和审计，没有新增定时下载、持久化表或选股规则。

| 官方接口 | 目录分类 | 查询参数示例 | 口径 |
|---|---|---|---|
| [aichain_ind](https://tushare.pro/document/2?doc_id=550) | 海外AI产业链 | `ind_name="OpenAI"` | 返回指标代码、分类、模块、频度、单位和来源。也可传 `cat_name` |
| [aichain_data](https://tushare.pro/document/2?doc_id=551) | 海外AI产业链 | `ts_code="arr.openai", start_date="20260101"` | 保留指标代码的大小写，取值同时查看预测标记 |
| [margin_mkt_d](https://tushare.pro/document/2?doc_id=539) | 两融及转融通 | `trade_date="20261116"` | 沪深全市场日统计，支持 `start_date`、`end_date`。维持担保比例 `maintenance_ratio` 按小数返回 |
| [margin_mkt_m](https://tushare.pro/document/2?doc_id=540) | 两融及转融通 | `month="202611"` | 月度区间用 `start_month`、`end_month`，格式 YYYYMM。月度 `avg_maint_ratio` 按百分数返回 |
| [margin_coll](https://tushare.pro/document/2?doc_id=541) | 两融及转融通 | `ts_code="000001.SZ", trade_date="20261116"` | 担保券数量以万股计，市值以亿元计。以实测可用的接口名为准，文档示例中的 `mrg_guar_stk` 会报错 |
| [opt_undl](https://tushare.pro/document/2?doc_id=542) | 期权数据 | `exchange="SSE", opt_status="L"` | 查询期权品种层面的标的和规则。逐份合约仍查 `opt_basic`。单次最多 100 条 |

[海外 AI 产业链专题](https://tushare.pro/document/2?doc_id=549) 的 `obs_date` 表示业务日期。月、季、年频可能用期间首日，不能用作已公开日期。数值 `ind_value` 随附 `is_fcst`，即使显式筛选数值字段也保留该标记。1 表示预测，0 表示实际或未标注。缺失数据不补零。

工具顶层 `limit` 控制展示条数，最多 300 条。查询当日担保券截面或分页浏览 AI 指标目录时，在 `params` 里同时传 `limit` 和 `offset`。下面的第二页从第 101 条开始。每次递增一页，直到返回的行数小于请求页长。顶层 `truncated` 仅表示本次返回在工具层被截断，不能据此推断上游已无下一页。

```python
tushare_query("aichain_ind", {"ind_name": "OpenAI"})
tushare_query("aichain_data", {"ts_code": "arr.openai", "start_date": "20260101"})
tushare_query("margin_coll", {"trade_date": "20261116", "limit": 100, "offset": 100},
              fields="ts_code,trade_date,qty,guar_ratio")
```

## 环境变量

问股和数字人新会话的模型选项是「跟随系统默认」。持仓文字录入、自选录入、飞书消息和定时任务也优先使用「设置 → 模型配置」里标为默认的模型。管理员切换默认模型后，下一次跟随默认的请求就会使用新配置。已在网页会话里手动选过模型的用户，可以在下拉框切回「跟随系统默认」。

网页聊天接口中，`model_config_id` 传数字表示指定模型，传 `null` 表示跟随当前默认。继续旧会话时省略这个字段会沿用会话保存的选择。跟随默认时遇到模型故障，本次运行可以使用备用模型，下次请求仍从默认模型开始。持仓截图优先使用支持识图的所选模型或默认模型，必要时切换到已启用的视觉模型。

在 `backend/.env` 中配置：

```text
STOCK_TUSHARE_TOKEN=你的 TuShare Token
STOCK_TAVILY_API_KEY=你的 Tavily API Key
```

模型仍复用现有配置：

```text
STOCK_LLM_BASE_URL=
STOCK_LLM_API_KEY=
STOCK_LLM_MODEL=
STOCK_AGENT_MAX_STEPS=6
STOCK_AGENT_LOOP_MAX_ITERATIONS=50
STOCK_AGENT_LOOP_DUPLICATE_TOOL_LIMIT=3
```

`STOCK_AGENT_MAX_STEPS` 保留给旧版运行时；AgentScope 使用独立的
`STOCK_AGENT_LOOP_MAX_ITERATIONS`。50 是复杂任务可用的最大预算，模型输出最终
答案时会提前结束，不会强制执行满 50 轮。相同只读工具和参数重复达到阈值后会自动熔断。
