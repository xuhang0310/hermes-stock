# 量化选股（L1–L7）现状和规矩

写于 2026-11-18。页面在“选股”里的“分层打分（未验证）”标签（旧地址 `/quant-selection` 会跳过去），代码在 `backend/app/quant/layered_selection.py`、`market_regime.py`、`layered_selection_api.py`、`skills/quant_selection.py`。这套代码是 2026-11-18 由另一个 AI（Gemini）写的，同一天按下面的规矩改过一次。

## 它做什么

- L1 大盘环境：看站上均线的股票比例、两市成交额分位、沪深 300 和中证 1000 的趋势，分进攻、中性、防守，给出总仓位上限 90%、60%、30%。
- L2–L6 分层打分：行业、基本面、预期差、时机（模型排名占一部分）、事件，按波段、长线、事件三套权重合成总分，分“高分/中等/低分或排除”（原来叫“动手/观察/放弃”，没有回测，不该说买不买；代码值仍是 action/watch/pass）。
- 排雷：立案调查、退市风险、财务造假、ST 直接排除；全市场公告每天入库（`stock_event_signals`）。
- 每天收盘后跟在自动选股后面算一遍，存 `stock_selection_daily_snapshot`，历史每天的结论都留着。

## 哪些验证过，哪些没有

| 部分 | 状态 |
|---|---|
| 模型排名（7 项量价特征） | 验证过，见 `docs/quant-order-plan.md` 第 4.10 节 |
| 买入模型的挂买价 | 验证过，见第 4.9 节 |
| 止损不能比 3 倍 ATR 更近 | 验证过，见第 0 节 |
| 排雷 | 常识性的风险排除，没有做收益回测 |
| L2–L6 的分层权重、各层里面的权重 | 没有回测，是人定的 |
| “高分”门槛（70 分）、覆盖率收缩 | 没有回测 |
| 波段的破位、阴跌否决 | 没有回测，而且和模型排名的偏好方向相反（模型偏爱 60 日线下方、离低点近的股票） |
| 时机层的按市值分组、趋势回踩分 | 没有回测；按市值分组后已经不是验证过的那个模型排名 |
| L1 总仓位上限 | 没有回测。`quant/research_layered_selection.py` 已在 2026-12-06 与线上 `market_regime.py` 对齐沪深 300 / 中证 1000 指数趋势和经验分位口径，并补齐事前标准（`docs/quant-selection-v2-plan.md`）与 `final` 一次性独占锁，待研究数据目录拉齐后运行 |

## 和操作计划统一的三处（2026-11-18）

页面、数字人和操作计划原来各算各的，会给出两个价、两个股数。现在都用操作计划那一套代码：

1. **挂买价**：只来自买入模型（`order_engine.model_buy_price`，昨收和 ATR 用 `plan_orders` 算，和 `plans/quant_orders.model_buys` 一样）。模型说不挂、当天没有信号或者价低于跌停，都不给买价。原来的统计表买价（没跑赢简单基线）和“昨收减 0.5 倍 ATR”兜底都去掉了。
2. **止损**：只给下限，用 `plan_orders(...).stop`，也就是昨收减 3 倍 ATR（不低于跌停价）。原来是 2 倍 ATR，回测里这么近的止损把年化打成负数。页面上写成“止损不高于”，可以不设。
3. **股数**：`shadow/rules.target_shares` + `plans/quant_sizes.budget_for` × `rank_tilt`，和计划的量化股数同一个公式。计划里的资金只算已有持仓的市值；这里是新开仓，用账户预算代替，验证过的股数规则不开新仓，所以只作参考。已经持有的股票不另算，以操作计划为准。不再看 L1 仓位上限（没验证），用户也不能自己选风险比例。

数字人技能（`skills/quant_selection.py`）改成只查信息：引用分层得分和结论时要说明没有回测；写计划时买价、止损和股数以计划提示里系统算好的为准。

## 和自动选股合并（2026-11-18）

- 菜单只留一个“选股”（原“自动选股”页），里面多了“分层打分（未验证）”标签，就是原来的量化选股页面（`QuantSelectionView` 以 `embedded` 嵌入）。旧地址 `/quant-selection`、站内信链接、行业页的“按行业选股”都打开这个标签。
- 分层打分的波段总分接进自动选股，作为挑战者 `layered-swing-30`（“分层打分前 30（挑战者，未验证）”，`repository.ensure_layered_strategy` 幂等创建一次）。特征 `layered_swing` 读当天的快照，被排雷或否决排除的股票没有分（`layered_score_missing`）；当天还没算快照就先算，算不出来时合格股票不够、被门禁拦下。除了特征，选股池、每 10 个交易日换仓、前 60 名不换都和模型排名前 30 一样，两者的历史战绩可以直接比。运行记录里存当天用的打分版本（`layered_score_version`，即 `layered_selection.SCORE_VERSION`），改打分逻辑要改这个版本号。
- 分层快照现在在排名之前算（分层挑战者要用），排名后的 `_refresh_layered_snapshots` 只在当天还没算时补算，两边用同一份。
- 去掉了页面上的“前瞻净值对比”：它按前一天收盘价买入、每天换仓、不扣费，偏乐观，里面的 `model-rank-30` 也不是自动选股里那个。接口 `/api/quant/selection/shadow-nav` 和每天的写入都去掉了，`selection_shadow_nav` 表和旧数据留着。成绩看自动选股的前瞻评估（次日开盘价起算、扣佣金和滑点、和当天合格股票平均比）。
- “重算截面”（`POST /api/quant/selection/rebuild`）会重算全市场、拉 TuShare，改成要 `schedule:manage` 权限，页面上没有这个权限就不显示按钮。

## 还没做的

1. 跑离线实证验证：事前标准已于 2026-12-06 写入 `docs/quant-selection-v2-plan.md`，`quant/research_panel.py` 已接入按真实披露日（`ann_date <= trade_date`）构建的季频 VIP 财报 PIT 矩阵，`quant/research_selection_v2.py`（行业分散 + PIT 排雷 + `limit_hits_20` 二期模型）与对齐后的 `quant/research_layered_selection.py` 已就绪。在独立研究目录拉齐 `research_data` 后依次运行 `dev`（`<=2018`）与一次性 `final`（`>=2019`），结果原样写入文档。
2. 单只股票的对账：每天的结论已经存在快照表里，可以加一个自动对账，“高分”和“低分或排除”到期后和全市场平均比，攒 2 到 3 个月再看。前提是这期间不改权重、不回头重算旧日期。挑战者的整体成绩已经在自动选股的历史战绩里了。
