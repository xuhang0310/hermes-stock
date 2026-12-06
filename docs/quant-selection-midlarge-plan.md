# 中大盘专属选股研究事前注册

登记日期：**2026-12-06**。本文件在实现和读取实证结果前写定。只做离线研究、盯盘与复盘，不接券商、不下单。本次尚无回测结果，不构成已验证策略；不得输出“买入”“动手”结论。

## 1. 候选池与数据口径

- 沪深非 ST 在册 A 股；离线累计至少 120 根有效 K 线，线上按用户指定对应为上市满 180 自然日且至少 60 根有效 K 线。有效 K 线要求 OHLC 正且有限、成交量与成交额为正，当日也须有效。代码使用 research_panel.A_SHARE，历史 ST 使用 namechange，上市/退市日期使用 stock_basic 的历史日期。
- 在上述基础池、**应用流动性与风险排除之前**，对当日正且有限的 `total_mv` 做横截面平均秩分位（Pandas `rank(method='average', pct=True)`）。仅保留 `mv_pct >= 0.60`，即前 40% 中大盘范围，彻底剔除下部小微盘；边界并列与离散分位按这个固定公式处理，不另凑人数。当前约 85 亿元以上、组合中位数约 150–250 亿元是背景量级，不是另一个金额阈值，也不是结果保证。
- `ADV20 >= 50_000` 千元，即 5,000 万元；20 个交易日窗口，至少 20 个有限成交额观测，停牌零成交额计零。不使用 ADV20 做预测特征。
- 财报以 `ann_date <= trade_date`（有 `f_ann_date` 时取较晚披露日期）及最新 `(end_date, ann_date)` 为准。剔除 `debt_to_assets > 85.0 and roe < 0`；离线剔除最新预告披露后 90 自然日内的首亏/续亏，使用现有 `forecast_pit_array`。线上对应近 30 日重大利空公告，调用方必须提供逐股明确的 `major_negative_30d` 布尔标志，不得缺省为“无风险”。缺财报保留 NaN，并记录覆盖率。
- 市值、流动性、PIT 风险、特征秩转换和推理共用本模块函数；上述上市资历和公告代理为用户指定的线上替代口径，**不是历史逐股名单完全相同的保证**。线上不得先筛成持仓/自选/预选名单再计算分位，必须传完整在册股票截面。
- `total_mv` / `circ_mv` 原单位万元，转亿元 **除以 10_000**；成交额千元转亿元除以 100_000。
- 历史行业必须来自 `sw_industry_pit.tsv.gz`，不允许用现今静态行业回填；未知行业为共同限额桶。行业披露区间使用既有 `industry_pit_matrix` 的左闭右开规则。

## 2. 四个且仅四个候选

所有候选 Top-30、前 60 名缓冲留仓、单行业最多 4 只（`max_per_industry=4`）。所有特征只在当日最终中大盘可选池内分位化，缺失保留 NaN。**严禁将 `amount_20` 放入任何候选特征、分数或模型文件。**

`ML1` 的 8 项特征固定为：

```text
turnover_f, vp_corr_20, size_resid_ret20, ma_gap_60,
dist_low_20, dist_low_120, rv_20, on_id_div_20
```

`ML2` / `ML3` 增加以下 5 项，共 13 项：

```text
ep, bp, pit_roe, pit_ocf_yoy, pit_profit_accel
```

| 候选 | 方式 | 标签 | 换仓及起点 |
|---|---|---|---|
| ML1 | 8 特征低换手反转回归树 | 10 日收益在中大盘池内的分位 | 每 10 日，0..9 |
| ML2 | 13 特征量价、估值与质量回归树 | 10 日收益分位 | 每 10 日，0..9 |
| ML3 | 与 ML2 相同的 13 特征树 | 20 日收益分位 | 每 20 日，0..19 |
| ML4 | 7 信号透明等权复合分 | 不训练 | 每 20 日，0..19 |

树参数：200 棵、31 叶、learning_rate=0.05、min_data_in_leaf=300、每日训练样本总权重 1（每条 `1/N_t`）、seed=20261206、4 线程。沿用固定 bagging_fraction=0.8、bagging_freq=1、feature_fraction=0.8、lambda_l2=1.0，回归目标；deterministic/force_col_wise=true，zero_as_missing/linear_tree=false。沿用研究器每隔 5 个交易日采样训练，训练起点 2012-07-01，逐年扩展，10 日 gap=11，20 日 gap=21，不调参。

标签沿用 `forward_return`：T+1 开盘进入、T+horizon 收盘收益，进入日不可成交则无标签；训练标签退出日在测试年开始前。年度样本外分数只来自该年以前训练的数据。

`ep=1/pe_ttm` 只对正 PE 有效，`bp=1/pb` 只对正 PB 有效，其余 NaN；质量特征复用 `financial_pit_arrays`，`profit_accel` 为已披露本期季度利润同比（缺失时净利润同比）减此前最新报告的同口径增长，绝不以 delta_roe 替代。线上接受历史披露记录并复用相同计算，不能只传最新一季而声称获得了加速度。既有 `compute_v3_features` 的量价定义复用，size_resid_ret20 在本中大盘池内按当时行业去均值后回归流通市值对数；不使用小盘样本估计残差。`rv_20` 复用既有 20 日标准差（至少 10 个观测）。

ML4 固定对 `(-turnover_f, -vp_corr_20, -size_resid_ret20, -rv_20, +ep, +pit_roe, +pit_profit_accel)` **先乘方向再做分位**，7 项等权，逐股在有效项内求均值，至少 5 项有效。缺失项不填零；复杂模型不能赢则选透明复合分。

## 3. 模拟、比较与两关硬门槛

T 日收盘决策、T+1 开盘成交。停牌、零成交、一字涨跌停不可成交；无法卖出的持仓继续占用席位和行业额度。新席位按 T 日排名确定，T+1 无法成交的席位留现金，不用未来 OHLC 挑替补。缓冲区外或掉出候选池在下一换仓卖出。固定持仓不每日再平衡；新席位等额，20 日方案单席位最多组合权益的 1/30。费用买 0.08%、卖 0.13%，另跑双倍费用。

唯一考核基准：**同一批中大盘可选股票**每天等权、以前一天成员计算当日收益、不扣基准费用。不得按模型缺特征与否进一步缩小基准。额外记录 `000300.SH` 年化收益及模型相对它的年化超额，仅供参考，不进入过关或胜出选择。缺指数记录则明确标缺，不能把缺数据当零收益。

年化 244 个交易日，Sharpe 无风险收益取零，IR 使用模型每日收益减同池基准每日收益。核心指标取全部换仓起点的中位数，年度超额逐年取起点中位数；最差起点取全部起点最小值。最大回撤以负数记录，允许的回撤差为 0.05。逐起点保留基准及双倍手续费完整年度、风险指标，报告不保存庞大日频数组。

### 第一关 dev

评估 **2015-01-01..2018-12-28**；仅加载 `<=2018-12-31` 的日频文件，所有标签也在此内。未来日期文件不打开；季频文件先按文件报告期上限过滤，再按披露日过滤，混合文件未来行不进入计算与指纹；预告未来报告期文件保守不读。静态元数据混合历史区间只投影到截止日期，不能使用未来行业、未来 ST 或未来财报。

五项必须同时成立：

1. 相对同池基准净年化超额 `>=0.05`。
2. `IR>=0.50`。
3. 完整的 2015–2018 四年里至少 3 年超额 `>0`；缺年不得通过。
4. 全部 10/20 个起点最差净超额 `>0`，双倍成本中位净超额 `>0`。
5. 模型最大回撤 `>= 基准最大回撤 - 0.05`。

通过者中只选 Sharpe 最高的一个。与最高 Sharpe 差距 `<=0.02` 的候选按 **ML4 > ML3 > ML1 > ML2** 优先。全部失败则 `winner=null`，禁止 final。不得因结果失败改变参数或标准。

### 第二关 final

**2019-01-01..数据末日**，仅评估 dev 唯一 winner，逐年扩展训练 `first_year=2019`。在打开任何 2019+ 面板以前独占 `open(midlarge_selection_final.json, 'x')`，运行中、异常、中断、完成都永久占用这一次机会。文件存在立即抛 `FileExistsError`，无 force/reset 参数，也禁止再跑 dev。

六项必须同时成立：

1. 相对同池基准净年化超额 `>=0.03`。
2. `IR>=0.50`。
3. 至少 `ceil(0.60 * 年份数)` 年超额 `>0`，8 年至少 5 年；末年部分年度明确标注。
4. 模型最大回撤 `>= 基准最大回撤 - 0.05`。
5. 全部起点最差净超额 `>0`。
6. 双倍成本中位净超额 `>0`。

数据有效性前置要求：历史行业文件存在，2015–2018 的日历完整；final 覆盖从 2019 年起的连续年份，历史完整年日历无缺口。财报与预告源存在且评估期有有效覆盖。缺关键数据时失败或拒绝评估，不能获得通过结论。输入数组、行业、PIT、日期及指数指纹与 dev/final 绑定；规范哈希覆盖新模块、本标准第 1–4 节及冻结 V3 规范哈希，变更后旧报告不可用于导出。

## 4. 工程交付与执行计划

唯一新增实现 `backend/app/quant/research_midlarge_selection.py`；复用 Panel、特征、PIT 行业/财报、walk_forward、成交模拟、指标与 NumPy 树推理。八个冻结文件逐字节不改。数据为 research_dir 内的 gzip TSV，使用独立派生缓存，绝不导入数据库/调用数据下载。

1. 先写本带日期标准；在 `tests/test_research_midlarge_selection.py` 写合成失败测试，覆盖池边界/单位/缺失/PIT/未来哨兵/行业限额/单次锁/导出门禁/纯 NumPy 推理，再实现。
2. `run_dev(out)` 输出 `midlarge_selection_dev.json`，含四方案、全部起点与年度、风险与市值画像、数据覆盖、spec_hash/dev_hash；已有不同证据拒绝覆盖。
3. `run_final(out)` 输出唯一 `midlarge_selection_final.json`，校验 dev、数据与唯一胜者，锁文件先于未来数据。异常记录 aborted 并保留锁。
4. `export_model(out, target=...)` 仅允许 status=complete 且 passed=true 并复算门槛成立的终测。ML1/2/3 用全部成熟训练样本重新训练，并对面板中**所有候选样本**分批检验 LightGBM 与 tree_model 误差严格 `<1e-5`；ML4 导出确定性方向/分位/缺失配置。默认 `backend/app/quant/midlarge_rank_model.json`，原子替换并写模型及证据哈希。
5. `score_midlarge_live(panel, basic_today, pit_today, industries_today, model_doc)` 仅用 NumPy/Pandas，返回按 panel.codes 对齐的一维分数（不合格为 NaN）。basic_today 为含 ts_code/symbol、trade_date、list_date、total_mv/circ_mv/turnover_rate_f/pe_ttm/pb、major_negative_30d 的 DataFrame 或记录列表；PIT 为披露历史记录列表/DataFrame；行业为 code→行业名称映射或含 ts_code/symbol、industry 的 DataFrame。有效日频窗口用原始 OHLCV+千元 amount；历史 daily_basic 可全缺。未来 basic 拒绝、未来财报忽略，不修改传入 Panel。
6. 矩阵向量化、共享四方案特征、训练采样和 4 线程；目标暖缓存 4 核 dev 3–6 分钟。冷缓存构建与全样本导出校验另外计时，本地合成测试不能证明服务器耗时，服务器须原样记录实际用时。
7. 测试必须设置 `$env:PYTHONPATH='E:\workspace\hermes-stock\.collab\offline_guard'`，真实训练用 `skipUnless(HAS_LIGHTGBM)`。包含 V3 固定哈希 `80a8c9331e2755ee29428566ffb8b523bf800872826e4cc79c7fb7846794713f`；清理 mmap。同步 CLAUDE.md、docs/quant-selection.md 和 .collab/backend_report.md。

CLI：`python -m backend.app.quant.research_midlarge_selection {dev|final|export} --out <research_dir>`。本任务交付管线与合成验证；真实 dev/final 由服务器按标准运行，不在开发机消耗终测。

## 5. 实证回测结果与线上观察（2026-12-06）

服务器 `/opt/hermes-stock-research` 已完成开发集及唯一一次终测。以下仅归档提供的证据，不重新计算回测，不改参数或门槛。`midlarge_selection_final.json` 永久锁定；终测 `passed=false`，不导出 `midlarge_rank_model.json`。

证据来源：`.collab/midlarge_empirical_summary.json`，检测为 UTF-16 LE BOM。下文表格完整展开摘要字段，末尾保留解码后的 JSON 原文（数值、字段及顺序不改）。摘要文件字节 SHA-256：`6e8d32f6353ad8fa92b37da051f35d56f29de48228fe8a8d74c98ff2228eccec`。

| 项目 | 原始值 |
|---|---|
| spec_hash | `"9aac89923d654754c3bf5ad9bc0bab8eef859a6176a9210f3f0ee2e57404d2ca"` |
| dev_hash | `"a52e956ce2b80d87f1f61587b2f4cd5d31738d9884afa5373b7ffee5d1eff863"` |
| final_hash | `"b25c96ca6c287e1bdb9129aef752019157d16d01a9e1ed226a4d874193c1f0b5"` |
| dev_range | `["20150101", "20181228"]` |
| dev_winner | `"ML2"` |
| dev_passed | `true` |
| final_range | `["20190101", "20261204"]` |
| final_winner | `"ML2"` |
| final_passed | `false` |

冻结 V3 `spec_hash()`：`80a8c9331e2755ee29428566ffb8b523bf800872826e4cc79c7fb7846794713f`。上述 dev/final 哈希按所供摘要记录；本机未读取服务器原始结果文件复算哈希。

### 5.1 开发集 2015–2018：全量指标

ML1 纯量价未通过（年化 -4.24%）。ML2、ML3、ML4 全部通过开发集；ML2 夏普最高（0.4830），成为唯一 winner。ML2 年化 +9.97%、同池超额 +17.01%、沪深 300 超额 +14.62%，4/4 年跑赢。ML3 同池超额 +12.70%；透明 ML4 年化 +6.53%、同池超额 +13.57%，回撤 -34.91% vs 基准 -64.54%，4/4 年跑赢。

下表收益与回撤均为原始小数，乘 100 得百分数；超额乘 100 得百分点。turnover 保留研究输出原单位。

| 指标 | ML1 | ML2 | ML3 | ML4 |
|---|---|---|---|---|
| annual | `-0.04241413478998113` | `0.09966924403531496` | `0.05662959351482588` | `0.06530197466692023` |
| bench_annual | `-0.07038902851933904` | `-0.07038902851933904` | `-0.07038902851933904` | `-0.07038902851933904` |
| bench_drawdown | `-0.6454461306065169` | `-0.6454461306065169` | `-0.6454461306065169` | `-0.6454461306065169` |
| data_valid | `true` | `true` | `true` | `true` |
| drawdown | `-0.6128875140310863` | `-0.387294306989031` | `-0.46473752979457483` | `-0.34906271547169077` |
| excess | `0.027974893729357908` | `0.170058272554654` | `0.12701862203416492` | `0.13569100318625926` |
| hs300_annual | `-0.046542188213678504` | `-0.046542188213678504` | `-0.046542188213678504` | `-0.046542188213678504` |
| hs300_excess | `0.004128053423697375` | `0.14621143224899347` | `0.10317178172850439` | `0.11184416288059873` |
| hs300_status | `"complete"` | `"complete"` | `"complete"` | `"complete"` |
| information_ratio | `0.1425685975038471` | `1.3359155559066638` | `1.0091528417507163` | `0.6437623964897033` |
| passed | `false` | `true` | `true` | `true` |
| sharpe | `-0.0015607557539713975` | `0.4830016611691538` | `0.3372972136432867` | `0.38843046880541543` |
| stress_excess | `-0.004737337590548785` | `0.139477471228873` | `0.10897887089000136` | `0.11822746912423276` |
| turnover | `16.245394638955354` | `13.312352610872882` | `8.16808845524083` | `7.729156546615171` |
| worst_start_excess | `0.002028533763705598` | `0.14134657985755317` | `0.0952209165269261` | `0.11153724841411494` |
| years | `4` | `4` | `4` | `4` |
| years_ahead | `3` | `4` | `4` | `4` |
| criteria.all_starts_and_double_cost | `false` | `true` | `true` | `true` |
| criteria.drawdown | `true` | `true` | `true` | `true` |
| criteria.excess | `false` | `true` | `true` | `true` |
| criteria.information_ratio | `false` | `true` | `true` | `true` |
| criteria.years_ahead | `true` | `true` | `true` | `true` |
| holding_profile.median_adv20_yi | `1.5134214162826538` | `1.6428025960922241` | `1.6235353350639343` | `1.600959837436676` |
| holding_profile.median_circ_mv_yi | `132.05194854736328` | `127.2106819152832` | `139.66468048095703` | `307.3169403076172` |
| holding_profile.median_total_mv_yi | `181.6695327758789` | `170.24242401123047` | `191.4454574584961` | `390.4766387939453` |
| excess_by_year.2015 | `0.003382608716466562` | `0.430793270557315` | `0.23421385366240932` | `0.16783241255558057` |
| excess_by_year.2016 | `0.043401152156283096` | `0.17535242206140084` | `0.14340215913072601` | `0.15581670328680164` |
| excess_by_year.2017 | `-0.04202339311333281` | `0.06795124248293283` | `0.03456877638235911` | `0.2022127108738806` |
| excess_by_year.2018 | `0.07496353288982655` | `0.10981664028061466` | `0.1357479675869228` | `0.07252849325610461` |

| 候选 | year | first_test | gap | last_label_exit | last_training_decision | samples |
|---|---|---|---|---|---|---|
| ML1 | 2015 | 20150105 | 11 | 20141226 | 20141212 | 67465 |
| ML1 | 2016 | 20160104 | 11 | 20151229 | 20151215 | 103044 |
| ML1 | 2017 | 20170103 | 11 | 20161229 | 20161215 | 145430 |
| ML1 | 2018 | 20180102 | 11 | 20171222 | 20171208 | 188907 |
| ML2 | 2015 | 20150105 | 11 | 20141226 | 20141212 | 67465 |
| ML2 | 2016 | 20160104 | 11 | 20151229 | 20151215 | 103044 |
| ML2 | 2017 | 20170103 | 11 | 20161229 | 20161215 | 145430 |
| ML2 | 2018 | 20180102 | 11 | 20171222 | 20171208 | 188907 |
| ML3 | 2015 | 20150105 | 21 | 20141226 | 20141128 | 65913 |
| ML3 | 2016 | 20160104 | 21 | 20151229 | 20151201 | 101372 |
| ML3 | 2017 | 20170103 | 21 | 20161229 | 20161201 | 143583 |
| ML3 | 2018 | 20180102 | 21 | 20171222 | 20171124 | 186959 |
| ML4 | 无训练（folds=[]） | — | — | — | — | — |

开发集持仓总市值中位数分别为 ML1 181.67 亿、ML2 170.24 亿、ML3 191.45 亿、ML4 390.48 亿；流通市值和日均成交额中位数的原始值均在表中（单位亿元）。

### 5.2 ML2 唯一终测：2019-01-01 至 2026-12-04

**结论：未通过（passed=false）。** 六条门槛通过五条，仅信息比未达到预定的 0.50。年化 +10.33%，沪深 300 +3.88%（超额 +6.46 个百分点），中大盘等权基准 +6.31%（同池超额 +4.02 个百分点）；回撤 -29.74%，比同池基准 -42.89% 浅 13.15 个百分点。最差起点超额 +0.99%，双倍成本超额 +0.39%。

5/8 年同池超额为正：2020 +4.65%、2022 +8.19%、2023 +2.52%、2024 +11.21%、2026 +15.66%。2019 -1.50%、2021 -3.28%、2025 -14.34%；2026 仅截至 12 月 4 日，属于部分年度。完整原始年度值如下。

持仓总市值中位数 234.62 亿元、流通市值中位数 197.65 亿元、日均成交额中位数 1.93 亿元。

| 指标 | ML2 |
|---|---|
| annual | `0.10331375502101292` |
| bench_annual | `0.06313867688702501` |
| bench_drawdown | `-0.42890088941714477` |
| data_valid | `true` |
| drawdown | `-0.29743076254849077` |
| excess | `0.04017507813398791` |
| hs300_annual | `0.038752805677458646` |
| hs300_excess | `0.06456094934355427` |
| hs300_status | `"complete"` |
| information_ratio | `0.2788445026366154` |
| passed | `false` |
| sharpe | `0.5699574063900777` |
| stress_excess | `0.003867530058235147` |
| turnover | `15.871918129993801` |
| worst_start_excess | `0.009939804770580984` |
| years | `8` |
| years_ahead | `5` |
| criteria.double_cost | `true` |
| criteria.drawdown | `true` |
| criteria.excess | `true` |
| criteria.information_ratio | `false` |
| criteria.worst_start | `true` |
| criteria.years_ahead | `true` |
| holding_profile.median_adv20_yi | `1.9324362874031067` |
| holding_profile.median_circ_mv_yi | `197.6477279663086` |
| holding_profile.median_total_mv_yi | `234.61701202392578` |
| excess_by_year.2019 | `-0.014990975734839096` |
| excess_by_year.2020 | `0.046484528318729734` |
| excess_by_year.2021 | `-0.03282774668104893` |
| excess_by_year.2022 | `0.0819114412001285` |
| excess_by_year.2023 | `0.025192834598472935` |
| excess_by_year.2024 | `0.11205815990098589` |
| excess_by_year.2025 | `-0.14337155453226913` |
| excess_by_year.2026 | `0.1565971261844457` |

| 候选 | year | first_test | gap | last_label_exit | last_training_decision | samples |
|---|---|---|---|---|---|---|
| ML2 | 2019 | 20190102 | 11 | 20181225 | 20181211 | 232476 |
| ML2 | 2020 | 20200102 | 11 | 20191227 | 20191213 | 283501 |
| ML2 | 2021 | 20210104 | 11 | 20201224 | 20201210 | 341979 |
| ML2 | 2022 | 20220104 | 11 | 20211228 | 20211214 | 409725 |
| ML2 | 2023 | 20230103 | 11 | 20221223 | 20221209 | 483947 |
| ML2 | 2024 | 20240102 | 11 | 20231227 | 20231213 | 562726 |
| ML2 | 2025 | 20250102 | 11 | 20241225 | 20241211 | 643839 |
| ML2 | 2026 | 20260105 | 11 | 20251229 | 20251215 | 732679 |

### 5.3 失败解释与证据边界

`information_ratio=0.2788445026366154`，即约 `0.279 < 0.50`。虽然累计收益、同池超额、回撤和压力测试满足其余门槛，年度超额并不稳定，尤其 2025 年 -14.34% 是明显的负贡献。IR 按日度超额波动计算，摘要没有日序列，不能据此量化 2025 年对 IR 的单独因果贡献；不得删掉该年、用沪深 300 替代同池基准或放宽 IR 门槛来宣称通过。

本节完整归档的是收到的摘要。摘要没有逐起点明细、逐股持仓、环境版本和实际耗时，不补造这些数值；最差起点、双倍成本和持仓画像保留摘要原值。历史已被研究过程接触，终测不能替代未来真实前瞻观察。

### 5.4 独立线上挑战者 midlarge-quality-30（2026-12-06）

新增“中大盘价值低波前 30（挑战者，未验证）”，采用与 ML4 同源的七项透明分位均值，不加载 ML2 树，不导出任何中大盘模型，不继承 ML2 的终测成绩。ML4 仅有开发集结果，没有消耗终测；线上代理口径也有差异，保持 unvalidated。

- 先在完整当日在册、非 ST 沪深 A 股的有限正 total_mv 上计算平均秩 pct=True，严格保留 >=0.60。边界值恰等于 0.60 和并列秩按公式处理；不为凑足人数改边界。随后才检查上市 180 自然日、至少 60 根有效日线、ADV20>=50,000 千元及风险。该线上市值分母先于资历/行情过滤，与冻结研究的基础池分母存在明确差异。
- 复用本地 130 交易日日线、当日 daily_basic 和 Instrument.industry；禁止未来/陈旧 basic 混入。近 30 自然日 VETO_POLARITY 公告和最新已披露 PIT 财报 debt_to_assets>85 且 roe<0 排除。季度财报缺失的标的才使用有日期约束的 TuShare roe_ttm/debt_asset_ratio 兜底，固定比率单位换算；不伪造利润加速度。源表异常则本挑战者无分，不能默认无风险，其他策略继续。
- 七项为 -turnover_f、-vp_corr_20、-size_resid_ret20、-rv_20、+ep、+pit_roe、+pit_profit_accel。共用冻结模块 compute_features/composite_scores；先乘方向再在最终中大盘池内排名，至少五项有限才取有效项均值；非正 PE 的 ep 缺失，不对 PE/PB 进行一刀切资格排除。
- 透明综合分接入现有标准化排名、Top-30、单行业最多 4 只、每 20 交易日更新及前 60 名持有带。沿用原始日线/昨收链式复权特征计算；通用候选检查和前瞻评估仍要求逐日 StockAdjFactor。非换仓日不补空位，若旧成员已不合格则从观察名单移除。
- 行业取目标日目录中冻结的 Instrument.industry，规模残差与行业限额使用同一份证据。持有日行业重新分类导致超过 4 只时，仅保留排名靠前的旧成员且不补位，此分支只作用于新挑战者。ST 判断共用风险前缀规则；数据源失败与不足 60 根有效日线分别记录 midlarge_source_unavailable / midlarge_history_insufficient，不冒充不足五项指标。
- quality 仅 min_eligible_count 改为 400，其余覆盖率门槛沿用默认；防止空数据，同时适配中大盘窄池。不改变已有四个策略配置哈希、评分版本 forward-selection-v5 或默认展示 model-rank-30。
- 页面只给观察说明、独立前瞻成绩和完整研究失败说明，validation_status=unvalidated，regime_cap=null；不修改 frontend/。新增策略由既有入库与排名入口幂等注册，人工停用后不自动恢复。

### 5.5 提供摘要的完整原文

```json
{
  "spec_hash": "9aac89923d654754c3bf5ad9bc0bab8eef859a6176a9210f3f0ee2e57404d2ca",
  "dev_hash": "a52e956ce2b80d87f1f61587b2f4cd5d31738d9884afa5373b7ffee5d1eff863",
  "final_hash": "b25c96ca6c287e1bdb9129aef752019157d16d01a9e1ed226a4d874193c1f0b5",
  "dev_range": [
    "20150101",
    "20181228"
  ],
  "dev_winner": "ML2",
  "dev_passed": true,
  "dev_results": {
    "ML1": {
      "annual": -0.04241413478998113,
      "bench_annual": -0.07038902851933904,
      "bench_drawdown": -0.6454461306065169,
      "criteria": {
        "all_starts_and_double_cost": false,
        "drawdown": true,
        "excess": false,
        "information_ratio": false,
        "years_ahead": true
      },
      "data_valid": true,
      "drawdown": -0.6128875140310863,
      "excess": 0.027974893729357908,
      "excess_by_year": {
        "2015": 0.003382608716466562,
        "2016": 0.043401152156283096,
        "2017": -0.04202339311333281,
        "2018": 0.07496353288982655
      },
      "folds": [
        {
          "first_test": "20150105",
          "gap": 11,
          "last_label_exit": "20141226",
          "last_training_decision": "20141212",
          "samples": 67465,
          "year": 2015
        },
        {
          "first_test": "20160104",
          "gap": 11,
          "last_label_exit": "20151229",
          "last_training_decision": "20151215",
          "samples": 103044,
          "year": 2016
        },
        {
          "first_test": "20170103",
          "gap": 11,
          "last_label_exit": "20161229",
          "last_training_decision": "20161215",
          "samples": 145430,
          "year": 2017
        },
        {
          "first_test": "20180102",
          "gap": 11,
          "last_label_exit": "20171222",
          "last_training_decision": "20171208",
          "samples": 188907,
          "year": 2018
        }
      ],
      "holding_profile": {
        "median_adv20_yi": 1.5134214162826538,
        "median_circ_mv_yi": 132.05194854736328,
        "median_total_mv_yi": 181.6695327758789
      },
      "hs300_annual": -0.046542188213678504,
      "hs300_excess": 0.004128053423697375,
      "hs300_status": "complete",
      "information_ratio": 0.1425685975038471,
      "passed": false,
      "sharpe": -0.0015607557539713975,
      "stress_excess": -0.004737337590548785,
      "turnover": 16.245394638955354,
      "worst_start_excess": 0.002028533763705598,
      "years": 4,
      "years_ahead": 3
    },
    "ML2": {
      "annual": 0.09966924403531496,
      "bench_annual": -0.07038902851933904,
      "bench_drawdown": -0.6454461306065169,
      "criteria": {
        "all_starts_and_double_cost": true,
        "drawdown": true,
        "excess": true,
        "information_ratio": true,
        "years_ahead": true
      },
      "data_valid": true,
      "drawdown": -0.387294306989031,
      "excess": 0.170058272554654,
      "excess_by_year": {
        "2015": 0.430793270557315,
        "2016": 0.17535242206140084,
        "2017": 0.06795124248293283,
        "2018": 0.10981664028061466
      },
      "folds": [
        {
          "first_test": "20150105",
          "gap": 11,
          "last_label_exit": "20141226",
          "last_training_decision": "20141212",
          "samples": 67465,
          "year": 2015
        },
        {
          "first_test": "20160104",
          "gap": 11,
          "last_label_exit": "20151229",
          "last_training_decision": "20151215",
          "samples": 103044,
          "year": 2016
        },
        {
          "first_test": "20170103",
          "gap": 11,
          "last_label_exit": "20161229",
          "last_training_decision": "20161215",
          "samples": 145430,
          "year": 2017
        },
        {
          "first_test": "20180102",
          "gap": 11,
          "last_label_exit": "20171222",
          "last_training_decision": "20171208",
          "samples": 188907,
          "year": 2018
        }
      ],
      "holding_profile": {
        "median_adv20_yi": 1.6428025960922241,
        "median_circ_mv_yi": 127.2106819152832,
        "median_total_mv_yi": 170.24242401123047
      },
      "hs300_annual": -0.046542188213678504,
      "hs300_excess": 0.14621143224899347,
      "hs300_status": "complete",
      "information_ratio": 1.3359155559066638,
      "passed": true,
      "sharpe": 0.4830016611691538,
      "stress_excess": 0.139477471228873,
      "turnover": 13.312352610872882,
      "worst_start_excess": 0.14134657985755317,
      "years": 4,
      "years_ahead": 4
    },
    "ML3": {
      "annual": 0.05662959351482588,
      "bench_annual": -0.07038902851933904,
      "bench_drawdown": -0.6454461306065169,
      "criteria": {
        "all_starts_and_double_cost": true,
        "drawdown": true,
        "excess": true,
        "information_ratio": true,
        "years_ahead": true
      },
      "data_valid": true,
      "drawdown": -0.46473752979457483,
      "excess": 0.12701862203416492,
      "excess_by_year": {
        "2015": 0.23421385366240932,
        "2016": 0.14340215913072601,
        "2017": 0.03456877638235911,
        "2018": 0.1357479675869228
      },
      "folds": [
        {
          "first_test": "20150105",
          "gap": 21,
          "last_label_exit": "20141226",
          "last_training_decision": "20141128",
          "samples": 65913,
          "year": 2015
        },
        {
          "first_test": "20160104",
          "gap": 21,
          "last_label_exit": "20151229",
          "last_training_decision": "20151201",
          "samples": 101372,
          "year": 2016
        },
        {
          "first_test": "20170103",
          "gap": 21,
          "last_label_exit": "20161229",
          "last_training_decision": "20161201",
          "samples": 143583,
          "year": 2017
        },
        {
          "first_test": "20180102",
          "gap": 21,
          "last_label_exit": "20171222",
          "last_training_decision": "20171124",
          "samples": 186959,
          "year": 2018
        }
      ],
      "holding_profile": {
        "median_adv20_yi": 1.6235353350639343,
        "median_circ_mv_yi": 139.66468048095703,
        "median_total_mv_yi": 191.4454574584961
      },
      "hs300_annual": -0.046542188213678504,
      "hs300_excess": 0.10317178172850439,
      "hs300_status": "complete",
      "information_ratio": 1.0091528417507163,
      "passed": true,
      "sharpe": 0.3372972136432867,
      "stress_excess": 0.10897887089000136,
      "turnover": 8.16808845524083,
      "worst_start_excess": 0.0952209165269261,
      "years": 4,
      "years_ahead": 4
    },
    "ML4": {
      "annual": 0.06530197466692023,
      "bench_annual": -0.07038902851933904,
      "bench_drawdown": -0.6454461306065169,
      "criteria": {
        "all_starts_and_double_cost": true,
        "drawdown": true,
        "excess": true,
        "information_ratio": true,
        "years_ahead": true
      },
      "data_valid": true,
      "drawdown": -0.34906271547169077,
      "excess": 0.13569100318625926,
      "excess_by_year": {
        "2015": 0.16783241255558057,
        "2016": 0.15581670328680164,
        "2017": 0.2022127108738806,
        "2018": 0.07252849325610461
      },
      "folds": [],
      "holding_profile": {
        "median_adv20_yi": 1.600959837436676,
        "median_circ_mv_yi": 307.3169403076172,
        "median_total_mv_yi": 390.4766387939453
      },
      "hs300_annual": -0.046542188213678504,
      "hs300_excess": 0.11184416288059873,
      "hs300_status": "complete",
      "information_ratio": 0.6437623964897033,
      "passed": true,
      "sharpe": 0.38843046880541543,
      "stress_excess": 0.11822746912423276,
      "turnover": 7.729156546615171,
      "worst_start_excess": 0.11153724841411494,
      "years": 4,
      "years_ahead": 4
    }
  },
  "final_range": [
    "20190101",
    "20261204"
  ],
  "final_winner": "ML2",
  "final_passed": false,
  "final_results": {
    "ML2": {
      "annual": 0.10331375502101292,
      "bench_annual": 0.06313867688702501,
      "bench_drawdown": -0.42890088941714477,
      "criteria": {
        "double_cost": true,
        "drawdown": true,
        "excess": true,
        "information_ratio": false,
        "worst_start": true,
        "years_ahead": true
      },
      "data_valid": true,
      "drawdown": -0.29743076254849077,
      "excess": 0.04017507813398791,
      "excess_by_year": {
        "2019": -0.014990975734839096,
        "2020": 0.046484528318729734,
        "2021": -0.03282774668104893,
        "2022": 0.0819114412001285,
        "2023": 0.025192834598472935,
        "2024": 0.11205815990098589,
        "2025": -0.14337155453226913,
        "2026": 0.1565971261844457
      },
      "folds": [
        {
          "first_test": "20190102",
          "gap": 11,
          "last_label_exit": "20181225",
          "last_training_decision": "20181211",
          "samples": 232476,
          "year": 2019
        },
        {
          "first_test": "20200102",
          "gap": 11,
          "last_label_exit": "20191227",
          "last_training_decision": "20191213",
          "samples": 283501,
          "year": 2020
        },
        {
          "first_test": "20210104",
          "gap": 11,
          "last_label_exit": "20201224",
          "last_training_decision": "20201210",
          "samples": 341979,
          "year": 2021
        },
        {
          "first_test": "20220104",
          "gap": 11,
          "last_label_exit": "20211228",
          "last_training_decision": "20211214",
          "samples": 409725,
          "year": 2022
        },
        {
          "first_test": "20230103",
          "gap": 11,
          "last_label_exit": "20221223",
          "last_training_decision": "20221209",
          "samples": 483947,
          "year": 2023
        },
        {
          "first_test": "20240102",
          "gap": 11,
          "last_label_exit": "20231227",
          "last_training_decision": "20231213",
          "samples": 562726,
          "year": 2024
        },
        {
          "first_test": "20250102",
          "gap": 11,
          "last_label_exit": "20241225",
          "last_training_decision": "20241211",
          "samples": 643839,
          "year": 2025
        },
        {
          "first_test": "20260105",
          "gap": 11,
          "last_label_exit": "20251229",
          "last_training_decision": "20251215",
          "samples": 732679,
          "year": 2026
        }
      ],
      "holding_profile": {
        "median_adv20_yi": 1.9324362874031067,
        "median_circ_mv_yi": 197.6477279663086,
        "median_total_mv_yi": 234.61701202392578
      },
      "hs300_annual": 0.038752805677458646,
      "hs300_excess": 0.06456094934355427,
      "hs300_status": "complete",
      "information_ratio": 0.2788445026366154,
      "passed": false,
      "sharpe": 0.5699574063900777,
      "stress_excess": 0.003867530058235147,
      "turnover": 15.871918129993801,
      "worst_start_excess": 0.009939804770580984,
      "years": 8,
      "years_ahead": 5
    }
  }
}

```
