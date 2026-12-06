# V3 选股事前注册标准

登记日期：**2026-12-06（Asia/Shanghai）**。状态：未验证挑战者；真实历史 dev/final 尚未运行。本规范与实现一同封存，结果不得反向修改参数。

## 1. 背景、范围与冻结清单

二期已见的 <=2018 消融：七特征基线年化 33.81%、夏普 1.0402、回撤 -46.10%；仅行业上限为 33.78%/1.0559/-46.02%；仅 PIT 排雷为 33.88%/1.0427/-46.03%；加入 limit_hits_20 后年化 12.57%、夏普 0.5352、2015 超额 -15.02%（原基线 +133.18%）。这些是既有发现，不是本次新实证。零膨胀计数的平均秩 `(n0+1)/(2N)` 随市场零值比例漂移；行业/PIT 小幅正贡献尚不足以证明显著性。V3 不纳入涨停次数。

用户提供的申万 SW2021 历史底座为 31 个一级行业、7,932 行、5,926 只股票、2,013 条退出记录、最早 1984 年；本机不重复声称核验了服务器数量。行业严格按 `in_date <= T < out_date`（空退出日为无穷）匹配，多条命中选最新 in_date，再取 l1_code 字典序最小者；同键再按名称稳定排序。未知归入同一个“未知行业”桶，最多四只。没有文件时读取 stock_basic 静态分类，报告 `industry_source=static_fallback`，只供探索，带行业约束的候选不得晋级。文件存在时为 `sw_industry_pit`。

候选总数固定为 12：G0–G4、M0–M4、F0–F1。G0 仅作基线，不晋级。另行同池 G0 对照、成本、起点和终值压力不是可供挑选的新策略。既有 V1、V2、L1、七特征筛选及已见消融属于开发重用；不重跑其 final、不改其常量。历史研究未完整记录，DSR 明确为“无法可靠估计”，不伪造选择校正概率。

本任务书覆盖原协作计划的三项提议：M 组全部在 G3 池/约束下比较；换手历史改为 DailyBar 成交量历史；final 使用逐年扩展训练，而非冻结 2018 树。其余防过拟合协议保持。

## 2. 数据、公式、候选与执行

仅沪深 A 股、非当时 ST、上市满 120 根有效 K 线、当日有正成交量/额。价格按 Panel 的 close/pre_close 因果后复权，成交额千元、市值万元。G/M 池 ADV20>=20,000 千元（与 V1 同口径，20 日至少 10 个有效值）；F 容量池 ADV20>=100,000 千元，circ_mv 不低于当日这个容量池有效市值中位数，且有相邻季度加速度。行业上限是组合约束，不把行业裁剪后的前 30 只当基准。

原七特征定义沿用 research_features：`amount_20=log1p(mean20(amount))`；`vp_corr_20=corr20(日收益, vol/vol.shift(1)-1)`（至少 10 对）；`turnover_f=当日 turnover_rate_f`；`ret_20=C*/C*.shift(20)-1`；`ma_gap_60=C*/mean60(C*)-1`；`dist_low_20/120=C*/min20/120(L*)-1`（至少半窗口）。所有树输入连续变量统一全截面非缺失平均秩分位 `rank(method=average,pct=True)`，NaN 保持缺失，float32；列顺序、池、窗口、缺失和行业残差算法记入 `preprocess_schema`。排名相同按股票代码升序。规模回归样本为当日合法基础池。

新增量价/规模特征只读 DailyBar 历史、当日 StockDailyBasic 和当日行业；不读历史换手或历史规模来计算当天特征：

| 特征 | 数学定义 |
|---|---|
| size_resid_ret20 | 当日 y=ret20、x=log(circ_mv)，先各自减所在 PIT 行业的均值，再全池 OLS `beta=sum(xc*yc)/sum(xc²)`，残差 `yc-beta*xc`；无行业时整个市场为一组。零方差 beta=0；缺规模/收益不参与 |
| on_id_div_20 | `sum20[log(O*/C*前收)-log(C*/O*)]`；停牌日跳过，至少 10 个有效交易且已满 20 日历交易日窗口。除权因果复权 |
| idio_rv_60 | 每日基础池等权收益（对每只股票剔除自身），过去 60 日配对回归含截距，`sqrt(max(var(r)-cov(r,m)²/var(m),0))`，ddof=0；满 60 日、至少 40 对；市场零方差视 beta=0 |
| vol_decay_5_20 | `log(mean5(vol)/mean20(vol))`，使用原始正成交量；分别至少 5/20 个有效值，缺窗口为 NaN |

PIT 财报/预告只使用 ann_date（有 f_ann_date 时取两者较晚者）<=T 的记录，收盘决策、下一开盘执行；无法证明历史更正版本完整的限制写入报告，不把报告期当可用日。同日重复精确去重，同股票/报告期/公告日冲突按规范化 JSON 字典序取最后一条，先归并再与上一个不同公告日比较，并报告冲突数。报告财务 roe/debt_to_assets 与有效预告类别在基础池的逐年覆盖；任一评估年份整源关键字段不可用则不晋级，个股缺值不新增一刀切过滤。单季加速度为最新已披露报告期 `q_profit_yoy(q)-q_profit_yoy(q-1)`，必须相邻标准季度；晚到旧期更正可以改变当日以后的差值，不改过去。缺单季值为 NaN，不退累计同比，不读 delta_roe。

预告修正仅用同股票同报告期先后两次披露区间中点：`(Pnew-Pold)/max(abs(Pold),abs(last_parent_net_new))`；两项分母信息均需有效、分母>0。同公告日不能伪造前后次序。只保留最新报告期当前修正，单条预告无前值为 NaN、排序中性 0.5，同时报告缺失率及真实修正对数；没有任何历史修正对时 F1 数据门失败。绝不读取未来快报补预告。

| ID | 固定实验 |
|---|---|
| G0 | 原七特征、原 MSE/每样本等权，无行业/PIT 约束；统一保守执行 |
| G1 | G0 + PIT 行业最多 4 只，未知桶也最多 4 |
| G2 | G0 + `(debt_to_assets>85 and roe<0)` 或近 90 日最新报告首亏/续亏预告否决；个股缺值不自动判高危，整源缺失阻止晋级 |
| G3 | G0 + 行业上限 + PIT 否决 |
| G4 | G3 + 排除 `ret20>0.30 and mean5(vol)/mean20(vol)>2.0`；比值缺失不进入可评估池 |
| M0 | G3 约束池，原七特征 MSE，训练样本权重 `1/Nt` |
| M1 | M0 的 ret20 换成 size_resid_ret20 |
| M2 | M1 + on_id_div_20、idio_rv_60、vol_decay_5_20 |
| M3 | M2 + `exp(-ln(2)*(Ttrain-t)/488)/Nt`，差值单位交易日 |
| M4 | M2 改 LightGBM lambdarank，按交易日 query，`floor(10*收益分位)` 截至 0..9，gain=0..9，truncation=40、NDCG@30，日期等权 |
| F0 | 20 日换仓，容量池、行业上限，加速度分位单因子 |
| F1 | 与 F0 相同池，`(加速度分位+预告修正分位或0.5+温和回踩)/3`；回踩仅 -0.10<=ret20<=0 时 `1-abs(ret20+0.05)/0.05`，其他为 0 |

G/M 10 日换仓；F 20 日换仓；均 Top-30、前 60 留仓。G/M 现金均分剩余 30 席位，不能成交的席位留现金；F 每次新增席位预算至多当时开盘权益的 1/30，空位留现金，不按实际入选数重新满仓。保留股不强制再平衡。

T 收盘决定，T+1 开盘模拟；停牌、零量/额、无有效 OHLC、一字涨跌停全部不能买卖。卖不掉的先占总席位及 T 日行业配额，再按排名检查可售旧股/补新股；拟新增席位按 T 排名和行业配额固定，买不成消耗本次拟新增席位、预算留现金，不用 T+1 可成交性选择更低名次。自然满足新批次 T+1。持仓按复权收盘估值。终值仍不可成交的持仓另做回收额为零压力，不用未来恢复交易情况筛选；零终值普通/双倍全部起点重新汇总相同收益、IR、分年、统一池、配对风险、Bootstrap及子段门槛。所有费用基准买 0.08%/卖 0.13%，双倍 0.16%/0.26%；另报单边 +10/30/50 bp 冲击情景，不用于挑参数。非实际税费复原、非开盘容量承诺。

G/M 固定跑 offset=0..9，F=0..19，全部普通/双倍费用结果保留。法定基准是 T-1 该候选实际可选池的日等权毛收益（无未来成员）；另报统一基础池及同候选池七特征 G0（同周期、同组合约束）的结果。年化 244 日、超额=CAGR策略-CAGR基准、IR=日主动均值/标准差*sqrt(244)、夏普零无风险；回撤差与 NAV策略/NAV基准 的超额回撤分别报告。

树配方固定 200 轮、31 叶、learning_rate=.05、min_data_in_leaf=500、bagging=.8/freq=1、feature_fraction=.8、L2=1、seed=20261105、4 线程、deterministic/force_col_wise，不调参/早停。训练每 5 日抽一天，标签为次日开盘至 T+h 收盘，入场不可成交则缺失；保留 V1 先全截面 target_rank、再筛训练样本的顺序。G 使用原 universe 训练；M 和其七特征配对对照均用 G3 纯净池训练。逐年 walk_forward，gap=h+1（10 日模型 11 日；20 日 IC 退出边界独立检查）。M 特征方向采用任务书允许的“每折无泄漏拟合”，不按后年 IC 翻转/删列；报告 2012-07..2014-12 早段及各年 IC/非重叠 ICIR 作为审计。

## 3. 开发集门槛与唯一胜出规则

`Panel.open(out,end="20181231")`；2012 预热、2012-07 起训练；2015–2018 OOF 评估。训练标签实际退出日不得跨折，所有磁盘日频文件按截止日筛选，混合季报先截公告日。缓存使用源内容签名失效，特征不复用旧缓存；报告绑定日期轴、股票轴、截断输入 data_hash、schema/源码/规范 spec_hash 及全报告 dev_hash。未来 2019+ 价格/财报极端哨兵不得改变 dev 报告或 hash。

完整年份用独立交易日期审计：优先 research_data 保存的 trade_cal.tsv.gz，旧目录回退 index_daily 的 000300.SH 文件仅 trade_date 列（不使用任何指数价格/收益）；公告/日期混年文件只保留 <=截止日的记录参与计算和哈希。参考日历与面板缺日、多日均列出，评估年从一月上旬覆盖到十二月下旬且逐日匹配才算完整，不以是否恰有 12 月 31 日判断。无日历证据时标 pending、不可晋级。

下列均为必要条件（各起点指标分别取中位数；分段超额、删年稳健与 Bootstrap 使用起点等权汇总的日收益；全起点要求则取最差）：

| 条件 | G/M | F |
|---|---|---|
| 收益/IR | 自身同池及统一基础池超额均>=5%，自身 IR>=0.60 | 自身同池超额>=5%，IR>=0.60；统一池完整披露 |
| 分年 | 必须有完整 2015–2018 四年且至少三年超额>0；2016–2018 子段超额>0；删除任一年剩余日主动均值>0 | 相同 |
| 起点/成本 | 全 10 起点普通/双倍成本超额>0 | 全 20 起点普通/双倍成本超额>0 |
| 增量风险 | 同池 G0 夏普至少+0.05，绝对回撤至少浅 .02，超额回撤不更深 | 比自身基准回撤至多深 .035 |
| 统计 | 60 日块 bootstrap、5000 次、seed=20261206、全 12 候选 max-stat 校正单侧 95% 下界>0 | 同一家族 |
| 完整性 | 必需 PIT/行业源存在、特征推理校验通过；零终值压力仍过共同收益/风险门 | 同左；F0 有可比季度；F1 有真实同报告期修正对 |

G4 还须 G3 本身通过、比 G3 夏普>=+.02、回撤不更深、超额保留>=95%。M1/M2/M4 相对父模型 M0/M1/M2 夏普>=+.02、回撤不更深。M3 相对 M2 至少 3/4 年超额不劣。F 两者还要求加速度 IC20>=.02、非重叠 ICIR20>=.30、2012–2018 至少 6/7 年正向（2012 部分年明确标记），同日净主动收益对 G0 相关<=.60、名单 Jaccard 中位数<=.25、持仓 ADV20 中位数>=G0 两倍。F1 比 F0 夏普>=+.02、回撤不更深。

“同池 G0”具体为：G 组以该候选池七特征、同周期/执行、无行业上限作配对；M 以相同 G3 池训练/选股且同 cap=4 的七特征每样本等权模型配对；F 另外报告同容量池/20日/cap=4 的七特征对照。G2 与其同池对照数学上完全相同，因此必然过不了正增量门，只保留消融证据；不偷换宽池标准让它晋级。G1/G3/G4 检验行业约束在相同池内的增量；所有候选同时报告对宽池 G0 的端到端差值。F 正交性持仓 Jaccard 采用各自 offset=0 的逐日实持名单中位数；画像为全部起点逐日实持市值/ADV中位数的中位数。

Bootstrap：各起点先等权汇总日主动收益；以相同随机起点抽取循环连续 60 日块，拼接截至原长度，所有候选共用日期抽样。每候选 bootstrap 均值的标准差 s 为标准误；`Zb,j=(mean_b,j-mean_j)/s_j`；临界值为 `max_j Zb,j` 的 95% 分位，下界 `mean_j-critical*s_j`。零方差列下界为其均值；短于 60 日不得过关。不能把起点当独立证据。已有未记录实验无法校正，报告限制。

winner_10d：只在通过全部门槛的 G1–G4/M0–M4 中，先找同池 G0 夏普增量最大值，保留差距<=.02 者，再按复杂度固定顺序 G1,G2,G3,G4,M0,M1,M2,M3,M4 选第一个（同复杂度按 ID）。winner_20d：F1 通过则取 F1，否则 F0 通过取 F0，否则空。两组最多各一名；全失败合法，不扩候选、不调阈值。已有 dev 文件只有内容完全一致才可重复写入，变更结果拒绝覆盖。

## 4. 唯一打包终测、导出与复现

2019-01-01..数据末日（本登记预期至 2026-12-04）属于已暴露历史上的一次锁定检验，不是全新样本外。读取并验证 dev/spec/data hash、重新核对确定性 winner；均空则拒绝。**读取任何 2019+ 行情前 `open(selection_v3_final.json,"x")` 独占创建**。路径存在永久抛 FileExistsError；异常写 aborted、保留锁，不能自动删除/重试/换目录。锁内逐年扩展训练 `first_year=2019,gap=11`，只评冻结 winner 与必要 G0/父对照，不追加候选；训练配方不使用终测结果选择。

所有必要条件：自身超额>=3%、IR>=.50；至少 60% 年份超额>0（2026 部分年注明）；回撤至多比自身基准深 .035；普通及双倍全部起点超额>0；三个预定子段 **2019–2021、2022–2024、2025–2026** 各自超额>0（采用原计划较严格的超额判据，不用可选风险改善替代）；每名按 Bonferroni 单侧 `1-.05/K` 块 bootstrap 下界>0，K 为 dev 冻结人数。G/M 另须同池 G0 夏普>=+.03、回撤严格更浅、统一基础池超额>0；F 保持正交与容量门；零终值压力仍须满足收益和回撤要求。失败项及全起点、逐日净值/主动收益、数据缺失、源码/数据/报告 hash 原样记录。

export 仅允许 10 日 winner 的 final verdict.passed=true 且为树模型；核对 final_hash、dev_hash、spec_hash、数据 hash 后按冻结配方对成熟全历史标签重训，输出独立 rank_model_v3.json，不覆盖 V1、不接线上选股。含 names/preprocess_schema/objective/trained_until/trees、模型及输入/终测绑定。全样本 raw_score 对 tree_model 误差严格<1e-5，逐日 Top-30/前60集合与顺序相同；测试另覆盖 NaN/阈值两侧/零/极值。predict_v3_ranks 只用 NumPy/Pandas，不依赖 LightGBM，不静默退回 V1。

命令：`python -m backend.app.quant.research_selection_v3 {dev|final|export} --out <research_dir>`。离线研究依赖用 `pip install -e ".[research]"` 安装（LightGBM 4.6.0），生产 NumPy 推理不需要该可选依赖。数据辅助 pull 使用 [TuShare SW2021 分类](https://tushare.pro/document/2?doc_id=181) 与 [index_member_all](https://tushare.pro/document/2?doc_id=335)，逐行业 Y/N 分页、精确去重、原子写入，已有文件幂等跳过。[LightGBM 参数语义](https://lightgbm.readthedocs.io/en/v4.6.0/Parameters.html)依固定训练版本记录。

运行效率：特征矩阵 float32、原始树分数 float64（避免额外舍入改变并列）、全截面/滚动运算 NumPy/Pandas、行业区间与稀疏公告仅事件级循环；G 共用一次 OOF、M 按年度训练、基准/排序和持仓估值复用。每个开发折固定等距抽取至多 2048 个训练样本及第一个有效 OOF 日全截面作推理冒烟校验；正式 export 仍检查全样本。4–8 核服务器 dev 目标 5–12 分钟，首次原始 TSV 建缓存的 I/O 与硬件须单独披露；在真实运行前不声称已达性能目标。纯合成离线测试启用 offline_guard，严禁真实 MySQL。通过仍为独立挑战者，未来至少 252 日/12 个不重叠20日窗口观察，不生成买入/动手结论。

## 5. 实证回测结果（2026-12-06 原样归档）

**V3 离线 dev 与唯一一次 final 已完成；M2 开发集唯一晋级，终测 `passed=false`。不改门槛、不重跑 final、不导出 `rank_model_v3.json`、不替换默认 `model-rank-30`。** 线上原七特征加行业分散、PIT/公告排雷的 `model-quality-30` 仍为 `unvalidated`，继续积累真实前瞻评估。

本节更新的是结果记录。第 5 节之前的事前登记文本（包括“尚未运行”的登记时状态）和七个冻结源码文件全部保持原字节；当前状态以本节为准。研究目录为 `/opt/hermes-stock-research`，本次仅转录已有证据，没有重新执行真实历史 dev/final/export。

### 5.1 来源、日期和完整性

来源为 `.collab/v3_empirical_summary.json`，末尾完整嵌入该文件原始 JSON，包含全部候选、全部配对对照、所有原始小数、布尔值与 null；阅读表只对百分比及部分风险指标作显示舍入。dev 为 `20150101–20181228`，final 为 `20190101–20261204`，2012 年起用于预热/训练；2026 是截至 12 月 4 日的部分年。行业来源据本次服务器交付为 `sw_industry_pit`。

`selection_v3_final.json` 状态 `complete`，永久锁定。以下 dev/final 哈希为交付摘要中的报告绑定值；本机没有以摘要替代完整报告重新计算这两个哈希。

| 字段 | 原始值 |
|---|---|
| spec_hash | `80a8c9331e2755ee29428566ffb8b523bf800872826e4cc79c7fb7846794713f` |
| dev_hash | `86796d3cffca4a92240ca22573cd40779b719e3143177ba52c5a80622f79f4d7` |
| final_hash | `93208dd3251c1f35afa1cbf080c17e38e61501812598e3a176205f1299c1fac6` |

交付摘要文件字节 SHA-256：`f3726c445097b7816a123a8b25f0d98b7ccad47a4ff0a4b4f173079fa27765fe`。

执行口径沿用冻结规范：次日开盘、停牌及一字板不能成交、扣手续费、候选实际可选池等权基准；另报统一宽池超额和同池七特征配对对照。年化 244 日，超额为策略 CAGR 减相应基准 CAGR。三个子段采用起点等权日收益汇总；普通及双倍成本的全部起点门取最差值。

### 5.2 新特征 2012–2018 IC/ICIR 证据状态

**当前交付摘要不包含 `feature_diagnostics`、IC、ICIR 或逐年 IC 数值。** 因而下表明确记录缺失，不能用收益率、旧 V2 IC 或合成测试填充。需只读提取已锁定 `selection_v3_dev.json` 的 `feature_diagnostics`，并核对报告绑定后补录，不能重算 dev/final。冻结源码中量价诊断分 `early`（2012-07–2014）与 `development`（2012-07–2018），财报加速度按 20 日标签诊断。

| 新特征 | 标签 | 2012–2018 IC | 非重叠 ICIR | 逐年 IC |
|---|---|---|---|---|
| size_resid_ret20 | 10 日 | 未提供 | 未提供 | 未提供 |
| on_id_div_20 | 10 日 | 未提供 | 未提供 | 未提供 |
| idio_rv_60 | 10 日 | 未提供 | 未提供 | 未提供 |
| vol_decay_5_20 | 10 日 | 未提供 | 未提供 | 未提供 |
| pit_q_profit_accel | 20 日 | 未提供 | 未提供 | 未提供 |

F0/F1 的原始判定均为 `ic20=false`、`ic_years=true`；这些布尔值不能反推出具体 IC/ICIR。缺失项不影响本节忠实记录已有 `passed=false` 结论。

### 5.3 开发集：2015–2018 全部 12 个候选

| 候选 | 年化 | 同池超额 | 宽池超额 | 夏普 | 信息比 | 最大回撤 | 配对夏普增量 | passed |
|---|---|---|---|---|---|---|---|---|
| G0 | +38.53% | +39.80% | +39.80% | 1.1372 | 2.8718 | -46.81% | +0.000000 | false |
| G1 | +38.04% | +39.31% | +39.31% | 1.1322 | 2.8172 | -46.51% | -0.004993 | false |
| G2 | +35.96% | +36.81% | +37.23% | 1.0942 | 2.6248 | -46.55% | +0.000000 | false |
| G3 | +36.80% | +37.65% | +38.07% | 1.1123 | 2.6950 | -46.14% | +0.018038 | false |
| G4 | +35.07% | +36.28% | +36.33% | 1.0864 | 2.6285 | -46.76% | +0.004646 | false |
| M0 | +25.88% | +26.73% | +27.15% | 0.8702 | 1.9039 | -48.93% | -0.097481 | false |
| M1 | +28.54% | +29.39% | +29.81% | 0.9326 | 2.1557 | -45.92% | -0.035107 | false |
| M2 | +32.19% | +33.04% | +33.46% | 1.0304 | 2.5798 | -44.42% | +0.062724 | true |
| M3 | +31.63% | +32.48% | +32.90% | 0.9832 | 2.8071 | -46.61% | +0.015572 | false |
| M4 | +23.21% | +24.06% | +24.47% | 0.7974 | 2.1004 | -45.44% | -0.170281 | false |
| F0 | -7.68% | -0.76% | -6.41% | -0.1150 | -0.1683 | -62.73% | -0.265454 | false |
| F1 | -9.31% | -2.38% | -8.04% | -0.2101 | -0.3851 | -67.98% | -0.360520 | false |

以下逐项保留所有 `criteria=false` 的键名；未列出的已有判据均为 true。完整指标（包括各年、删年、成本、终值、画像、正交性与所有配对对照）见第 5.7 节原始 JSON。

| 候选 | 全部未通过判据 |
|---|---|
| G0 | `baseline_only`、`paired_drawdown`、`paired_sharpe`、`terminal_zero_common_gates` |
| G1 | `paired_drawdown`、`paired_excess_drawdown`、`paired_sharpe`、`terminal_zero_common_gates` |
| G2 | `paired_drawdown`、`paired_sharpe`、`terminal_zero_common_gates` |
| G3 | `paired_drawdown`、`paired_sharpe`、`terminal_zero_common_gates` |
| G4 | `G3_passed`、`paired_drawdown`、`paired_excess_drawdown`、`paired_sharpe`、`parent_drawdown`、`parent_sharpe`、`terminal_zero_common_gates` |
| M0 | `paired_drawdown`、`paired_sharpe`、`terminal_zero_common_gates` |
| M1 | `paired_sharpe`、`terminal_zero_common_gates` |
| M2 | 无，全部通过 |
| M3 | `paired_sharpe`、`terminal_zero_common_gates` |
| M4 | `paired_sharpe`、`parent_drawdown`、`parent_sharpe`、`terminal_zero_common_gates` |
| F0 | `2016_2018`、`all_offsets`、`bootstrap`、`delete_any_year`、`double_cost_all_offsets`、`excess`、`ic20`、`ir`、`terminal_zero_common_gates`、`years` |
| F1 | `2016_2018`、`all_offsets`、`benchmark_drawdown`、`bootstrap`、`delete_any_year`、`double_cost_all_offsets`、`excess`、`ic20`、`ir`、`orthogonal_returns`、`parent_drawdown`、`parent_sharpe`、`terminal_zero_common_gates`、`years` |

`winner_10d="M2"`、`winner_20d=null`。M2 年化 +32.19%、同池超额 +33.04%、夏普 1.0304、最大回撤 -44.42%（12 候选中最浅）。M0→M1→M2 的夏普为 0.8701953500584017→0.9325698412049468→1.0304004529681023，反映规模/行业残差反转与三项新增量价特征的开发集消融结果。

**M0 与 `dev_paired_G0.M2` 必须分开**：M0 回撤 -48.931905353502225%、夏普 0.8701953500584017；实际七特征配对对照回撤 -49.1549110937303%、夏普 0.9676765479408171、年化 +30.17245498843335%。M2 的配对夏普增量为 +0.0627239050272852，回撤改善约 4.7313 个百分点，两者均达到冻结开发门槛。不能将 M0 的 -48.93% 写成该配对对照回撤。

G1–G4 年化虽有 +35.07% 至 +38.04%、夏普约 1.086–1.132，但均未同时达到同池夏普至少 +0.05、回撤至少改善 2 个百分点等晋级条件。G2 与其同池七特征无行业上限对照相同，正增量门不可能通过，只作消融证据。G4 还未通过父策略 G3 的前置与增量约束。G0 是基线，其 `baseline_only=false` 不代表重新判定线上 V1 历史验证状态。

F0/F1 年化 -7.68%/-9.31%，同池超额分别 -0.76%/-2.38%，收益、IC20 等门未过，开发集淘汰；没有 20 日胜出者，也没有 F 组终测。不能据旧 V2 的长周期假设宣称本次单季净利加速度有效。

### 5.4 唯一一次终测：G0、paired_G0 与 M2

下表的 `paired_G0` 专指 `final_paired_G0.M2`，即同 G3 纯净池训练/选股、单行业上限 4、PIT 财报/预告否决的原七特征对照；G0 是宽池基线。`excess` 各自相对自己的可选池，跨策略直接比较应同时看 `base_pool_excess`。

| 指标 | 宽池 G0 | 同池 paired_G0 | M2 |
|---|---|---|---|
| 年化收益 | +23.30% | +25.80% | +24.72% |
| 同池超额 | +13.15% | +14.93% | +13.84% |
| 统一宽池超额 | +13.15% | +15.65% | +14.57% |
| 同池基准年化 | +10.15% | +10.88% | +10.88% |
| 夏普 | 0.885009 | 0.970251 | 0.956983 |
| 信息比 | 1.012564 | 1.170780 | 1.121110 |
| 最大回撤 | -38.74% | -38.56% | -37.62% |
| 同池基准回撤 | -34.76% | -34.48% | -34.48% |
| 超额回撤 | -17.31% | -18.76% | -18.38% |
| 双倍成本超额 | +8.59% | +10.09% | +9.22% |
| 普通成本最差起点超额 | +9.87% | +11.74% | +11.94% |
| 双倍成本最差起点超额 | +5.62% | +7.13% | +7.33% |
| 零终值压力超额 | +11.66% | +14.33% | +13.81% |
| 零终值压力回撤 | -38.74% | -38.56% | -37.62% |
| 换手（原始值） | 16.864421326748527 | 17.606336956672674 | 17.508337319336963 |
| 跑赢年数（共 8 年） | 7 | 7 | 7 |
| 持仓流通市值中位数（亿元） | 17.974090 | 18.516835 | 22.270761 |
| 持仓 ADV20 中位数（万元） | 2668.226400 | 2495.163200 | 2672.117600 |

M2 块 Bootstrap 单侧下界原值为 `0.0002638477955966113`；G0 的该字段为 null，同池对照未提供该字段，不补造值。全部原始精度和字段见第 5.7 节。

#### 逐年同池超额

| 年份 | 宽池 G0 | 同池 paired_G0 | M2 |
|---|---|---|---|
| 2019 | +19.66% | +22.67% | +12.87% |
| 2020 | -0.89% | +14.01% | +23.27% |
| 2021 | +19.20% | +11.49% | +4.70% |
| 2022 | +15.24% | +24.57% | +26.66% |
| 2023 | +19.27% | +23.90% | +22.27% |
| 2024 | +6.16% | -2.56% | -3.88% |
| 2025 | +23.61% | +22.02% | +21.53% |
| 2026（截至 12-04） | +11.45% | +4.18% | +4.10% |

#### 三个预定子区间同池超额

| 区间 | 宽池 G0 | 同池 paired_G0 | M2 |
|---|---|---|---|
| 2019-2021 | +13.25% | +16.84% | +14.05% |
| 2022-2024 | +14.71% | +15.33% | +15.99% |
| 2025-2026 | +15.05% | +12.80% | +11.63% |

#### 终测逐项判定

| 原始判据 | M2 |
|---|---|
| all_offsets | true |
| base_pool | true |
| benchmark_drawdown | true |
| bootstrap | true |
| data | true |
| double_cost_all_offsets | true |
| excess | true |
| ir | true |
| paired_drawdown | true |
| paired_sharpe | false |
| subperiods | true |
| terminal_zero_common_gates | false |
| years | true |

原始对象有 13 个布尔项：12 个直接硬判据中 11 个通过，`paired_sharpe=false`；另一个汇总项 `terminal_zero_common_gates=false` 仍保留。交付说明将其归因于零终值压力中同一配对夏普约束；摘要没有该压力的完整子判据对象，因此本节不伪造其明细。最终 `passed=false`。

### 5.5 结果解释与线上状态

M2 对宽池 G0 的年化 +24.72% vs +23.30%、夏普 0.9569829072553917 vs 0.885009442277759（差 +0.07197346497763268）、最大回撤 -37.62% vs -38.74% 均改善；持仓流通市值中位数由 17.97409024 亿提升至 22.27076096 亿，约 +23.90%。M2 跑赢 7/8 年，三个预定子段均正超额，双倍成本最差起点仍 +7.33%，相对自身等权基准回撤只深约 3.1454 个百分点，低于 3.5 个百分点上限。但超额回撤、换手等指标并非全部改善，不能据主要收益风险指标概括为所有指标均占优。

未通过的关键是冻结的**同池增量门**。paired_G0 年化 +25.80244097722071%、夏普 0.97025093588457、信息比 1.1707801476490038、回撤 -38.56476831320179%；M2 的配对夏普差为 `-0.013268028629178308 < +0.03`。M2 回撤虽比同池对照更浅，仍不能替代夏普增量必要条件，更不能改用宽池 G0 的 +0.0720 来宣告通过。

按冻结规范，这次是在已暴露历史上的唯一锁定检验，不能称为完全未见的未来样本。G0 和 paired_G0 是必要对照，不能因 paired_G0 收益较强就事后选为新赢家，也不能借此提升线上模型优选的验证状态。V3 的 G3 纯净池对照与线上原七特征加行业上限、PIT/公告排雷结构相近，但训练、历史行业与公告执行口径并不等同于线上真实前瞻成绩。

合规处理：保持 `selection_v3_final.json` 永久锁；不修改任何门槛或冻结文件；不导出 `rank_model_v3.json`；默认展示仍为 `model-rank-30`；`model-quality-30` 保持 `unvalidated`，季频 StockFinancialPit 修通后继续按既有原七特征、单行业 <=4、PIT/公告排雷结构记录真实前瞻评估。本次仅更新说明和测试兼容性，没有接入新模型或新交易通道。

### 5.6 无 LightGBM 环境的离线测试约定

生产及默认本机 Python 不安装可选研究依赖。`tests/test_research_selection_v3.py` 用 `HAS_LIGHTGBM` 检测：四个真实训练测试缺依赖时明确跳过，存在 LightGBM 时完整执行原训练/导出校验；只验证锁机制的 fixture 缺依赖时仅 mock `v3.dependencies`，锁、失败拒绝导出等逻辑照常运行。磁盘 Panel fixture 清理先收集垃圾，允许异常 traceback 暂时持有 mmap，并在 unittest 记录异常后再次清理，避免 Windows WinError 32 掩盖原异常。

新增单测断言冻结 spec_hash 与服务器完全一致。离线回归统一启用 `.collab/offline_guard`；真实 MySQL 集成仍需独立测试库，不把跳过视为集成验收。测试结果与完整交付边界记录在 `.collab/backend_report.md`。

### 5.7 交付摘要原文（全部字段、未舍入）

以下为 `.collab/v3_empirical_summary.json` 的完整内容；原始文件本身未修改。没有摘要外的逐起点数组、逐日收益或 IC 数值，均不以推算代替。

```json
{
  "spec_hash": "80a8c9331e2755ee29428566ffb8b523bf800872826e4cc79c7fb7846794713f",
  "dev_hash": "86796d3cffca4a92240ca22573cd40779b719e3143177ba52c5a80622f79f4d7",
  "final_hash": "93208dd3251c1f35afa1cbf080c17e38e61501812598e3a176205f1299c1fac6",
  "dev_range": [
    "20150101",
    "20181228"
  ],
  "dev_winner_10d": "M2",
  "dev_winner_20d": null,
  "final_status": "complete",
  "final_range": [
    "20190101",
    "20261204"
  ],
  "final_verdict": {
    "M2": {
      "criteria": {
        "all_offsets": true,
        "base_pool": true,
        "benchmark_drawdown": true,
        "bootstrap": true,
        "data": true,
        "double_cost_all_offsets": true,
        "excess": true,
        "ir": true,
        "paired_drawdown": true,
        "paired_sharpe": false,
        "subperiods": true,
        "terminal_zero_common_gates": false,
        "years": true
      },
      "passed": false
    }
  },
  "dev_results": {
    "F0": {
      "annual": -0.07678181722564636,
      "base_pool_excess": -0.06414792503746525,
      "bench_annual": -0.06921639672012703,
      "bench_drawdown": -0.6289924585916803,
      "bootstrap_lower": -0.0005864779790470813,
      "criteria": {
        "2016_2018": false,
        "all_offsets": false,
        "benchmark_drawdown": true,
        "bootstrap": false,
        "capacity": true,
        "data": true,
        "delete_any_year": false,
        "double_cost_all_offsets": false,
        "excess": false,
        "ic20": false,
        "ic_years": true,
        "ir": false,
        "orthogonal_holdings": true,
        "orthogonal_returns": true,
        "terminal_zero_common_gates": false,
        "years": false
      },
      "data_ready": true,
      "drawdown": -0.627306164913004,
      "end_to_end_G0_sharpe_delta": -1.252214602912755,
      "excess": -0.007565420505519338,
      "excess_2016_2018": -0.01824105072707405,
      "excess_by_year": {
        "2015": -0.0011608400594147472,
        "2016": -0.01415857229829659,
        "2017": 0.0009565407001408399,
        "2018": -0.02319339399660969
      },
      "excess_drawdown": -0.20658702985091526,
      "information_ratio": -0.1683260794960264,
      "leave_one_year_active": {
        "2015": -8.344646819659076e-05,
        "2016": -0.00010669310601430317,
        "2017": -0.00014501093625601577,
        "2018": -6.643342635792327e-05
      },
      "median_adv20_yuan": 287077216.0,
      "median_circ_mv_yuan": 15523302400.0,
      "orthogonality": {
        "active_correlation": 0.4322047708954488,
        "adv_ratio": 9.407884032711491,
        "offset0_daily_jaccard_median": 0.0
      },
      "paired_sharpe_delta": -0.26545448502835534,
      "passed": false,
      "sharpe": -0.11498918767493635,
      "stress_excess": -0.01548976216868675,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 3.873663861414871,
      "worst_start_excess": -0.047573117284032684,
      "worst_stress_excess": -0.055270370972247185,
      "years": 4,
      "years_ahead": 1,
      "zero_terminal_drawdown": -0.627306164913004,
      "zero_terminal_excess": -0.0075654205055193935
    },
    "F1": {
      "annual": -0.09306089558277009,
      "base_pool_excess": -0.08042700339458897,
      "bench_annual": -0.06921639672012703,
      "bench_drawdown": -0.6289924585916803,
      "bootstrap_lower": -0.0005572863975817955,
      "criteria": {
        "2016_2018": false,
        "all_offsets": false,
        "benchmark_drawdown": false,
        "bootstrap": false,
        "capacity": true,
        "data": true,
        "delete_any_year": false,
        "double_cost_all_offsets": false,
        "excess": false,
        "ic20": false,
        "ic_years": true,
        "ir": false,
        "orthogonal_holdings": true,
        "orthogonal_returns": false,
        "parent_drawdown": false,
        "parent_sharpe": false,
        "terminal_zero_common_gates": false,
        "years": false
      },
      "data_ready": true,
      "drawdown": -0.6798357903264626,
      "end_to_end_G0_sharpe_delta": -1.3472801668309884,
      "excess": -0.02384449886264306,
      "excess_2016_2018": -0.03781603310481696,
      "excess_by_year": {
        "2015": 0.0908872204051584,
        "2016": -0.013632010869955358,
        "2017": -0.016700430856143922,
        "2018": -0.06367994023511303
      },
      "excess_drawdown": -0.31994943725868064,
      "information_ratio": -0.38514561344716547,
      "leave_one_year_active": {
        "2015": -0.00021562275813250345,
        "2016": -0.00019628256541259792,
        "2017": -0.00018156433822383197,
        "2018": -7.018195947539726e-05
      },
      "median_adv20_yuan": 238832984.0,
      "median_circ_mv_yuan": 18162895872.0,
      "orthogonality": {
        "active_correlation": 0.6005750435474326,
        "adv_ratio": 7.826859435122985,
        "offset0_daily_jaccard_median": 0.0
      },
      "paired_sharpe_delta": -0.3605200489465886,
      "passed": false,
      "sharpe": -0.2100547515931696,
      "stress_excess": -0.04110084999896013,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 8.9802764129797,
      "worst_start_excess": -0.08686628489447623,
      "worst_stress_excess": -0.10267104990994447,
      "years": 4,
      "years_ahead": 1,
      "zero_terminal_drawdown": -0.6798357903264626,
      "zero_terminal_excess": -0.03046117898216466
    },
    "G0": {
      "annual": 0.3853231545364413,
      "base_pool_excess": 0.3979570467246224,
      "bench_annual": -0.012633892188181117,
      "bench_drawdown": -0.6353848275179848,
      "bootstrap_lower": 0.0006304616664228731,
      "criteria": {
        "2016_2018": true,
        "all_offsets": true,
        "base_pool": true,
        "baseline_only": false,
        "bootstrap": true,
        "data": true,
        "delete_any_year": true,
        "double_cost_all_offsets": true,
        "excess": true,
        "ir": true,
        "paired_drawdown": false,
        "paired_excess_drawdown": true,
        "paired_sharpe": false,
        "terminal_zero_common_gates": false,
        "years": true
      },
      "data_ready": true,
      "drawdown": -0.46811324460178527,
      "end_to_end_G0_sharpe_delta": 0.0,
      "excess": 0.3979570467246224,
      "excess_2016_2018": 0.23141516834797926,
      "excess_by_year": {
        "2015": 1.5586907695086611,
        "2016": 0.4441448337976047,
        "2017": -0.0006386664133041231,
        "2018": 0.2895942522316609
      },
      "excess_drawdown": -0.13962764737726513,
      "information_ratio": 2.871788084590894,
      "leave_one_year_active": {
        "2015": 0.0010476370061468284,
        "2016": 0.0012346282599311682,
        "2017": 0.0017555416723212638,
        "2018": 0.001273874034601255
      },
      "median_adv20_yuan": 30514536.0,
      "median_circ_mv_yuan": 2120089344.0,
      "paired_sharpe_delta": 0.0,
      "passed": false,
      "sharpe": 1.1372254152378187,
      "stress_excess": 0.35599465378678796,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 15.058566520419628,
      "worst_start_excess": 0.3210074546281131,
      "worst_stress_excess": 0.28170762714891195,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.46811324460178527,
      "zero_terminal_excess": 0.3809639460742955
    },
    "G1": {
      "annual": 0.38043067677379727,
      "base_pool_excess": 0.3930645689619784,
      "bench_annual": -0.012633892188181117,
      "bench_drawdown": -0.6353848275179848,
      "bootstrap_lower": 0.0006393360344323571,
      "criteria": {
        "2016_2018": true,
        "all_offsets": true,
        "base_pool": true,
        "bootstrap": true,
        "data": true,
        "delete_any_year": true,
        "double_cost_all_offsets": true,
        "excess": true,
        "ir": true,
        "paired_drawdown": false,
        "paired_excess_drawdown": false,
        "paired_sharpe": false,
        "terminal_zero_common_gates": false,
        "years": true
      },
      "data_ready": true,
      "drawdown": -0.4650613955909579,
      "end_to_end_G0_sharpe_delta": -0.0049929512513791074,
      "excess": 0.3930645689619784,
      "excess_2016_2018": 0.23636735270545972,
      "excess_by_year": {
        "2015": 1.495319738091675,
        "2016": 0.4585652844949718,
        "2017": 0.016090634932784287,
        "2018": 0.2848734870788062
      },
      "excess_drawdown": -0.14502434827530236,
      "information_ratio": 2.817231406941421,
      "leave_one_year_active": {
        "2015": 0.0010653309801064578,
        "2016": 0.0012166359027464917,
        "2017": 0.0017570205430372436,
        "2018": 0.0012820130389936816
      },
      "median_adv20_yuan": 30790522.0,
      "median_circ_mv_yuan": 2182193152.0,
      "paired_sharpe_delta": -0.0049929512513791074,
      "passed": false,
      "sharpe": 1.1322324639864396,
      "stress_excess": 0.35038426996499594,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 15.284386896453766,
      "worst_start_excess": 0.3272796507919936,
      "worst_stress_excess": 0.28807402108255065,
      "years": 4,
      "years_ahead": 4,
      "zero_terminal_drawdown": -0.4650613955909579,
      "zero_terminal_excess": 0.38144244257831816
    },
    "G2": {
      "annual": 0.3596398835254223,
      "base_pool_excess": 0.3722737757136034,
      "bench_annual": -0.008467377405352638,
      "bench_drawdown": -0.6260684958860756,
      "bootstrap_lower": 0.0005721951617007979,
      "criteria": {
        "2016_2018": true,
        "all_offsets": true,
        "base_pool": true,
        "bootstrap": true,
        "data": true,
        "delete_any_year": true,
        "double_cost_all_offsets": true,
        "excess": true,
        "ir": true,
        "paired_drawdown": false,
        "paired_excess_drawdown": true,
        "paired_sharpe": false,
        "terminal_zero_common_gates": false,
        "years": true
      },
      "data_ready": true,
      "drawdown": -0.46554181803526673,
      "end_to_end_G0_sharpe_delta": -0.04299461803253313,
      "excess": 0.36810726093077495,
      "excess_2016_2018": 0.219571692593739,
      "excess_by_year": {
        "2015": 1.5320545741536284,
        "2016": 0.44446765541647726,
        "2017": -0.02178399500403011,
        "2018": 0.2764278609423639
      },
      "excess_drawdown": -0.1542317042333497,
      "information_ratio": 2.6248310999456175,
      "leave_one_year_active": {
        "2015": 0.0010008571076136148,
        "2016": 0.001165295643615252,
        "2017": 0.0017183396451048462,
        "2018": 0.0012212485326670746
      },
      "median_adv20_yuan": 30847164.0,
      "median_circ_mv_yuan": 2173821184.0,
      "paired_sharpe_delta": 0.0,
      "passed": false,
      "sharpe": 1.0942307972052856,
      "stress_excess": 0.32690554397555627,
      "structural_limit": "G2 equals the same-pool seven-feature uncapped control; incremental gate cannot pass. Ablation evidence only.",
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 15.00589793132263,
      "worst_start_excess": 0.3374026890425238,
      "worst_stress_excess": 0.2974746689667259,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.46554181803526673,
      "zero_terminal_excess": 0.36322616729335344
    },
    "G3": {
      "annual": 0.36802609644662077,
      "base_pool_excess": 0.3806599886348019,
      "bench_annual": -0.008467377405352638,
      "bench_drawdown": -0.6260684958860756,
      "bootstrap_lower": 0.0005753476319058729,
      "criteria": {
        "2016_2018": true,
        "all_offsets": true,
        "base_pool": true,
        "bootstrap": true,
        "data": true,
        "delete_any_year": true,
        "double_cost_all_offsets": true,
        "excess": true,
        "ir": true,
        "paired_drawdown": false,
        "paired_excess_drawdown": true,
        "paired_sharpe": false,
        "terminal_zero_common_gates": false,
        "years": true
      },
      "data_ready": true,
      "drawdown": -0.4614276820586753,
      "end_to_end_G0_sharpe_delta": -0.024956494914869287,
      "excess": 0.3764934738519734,
      "excess_2016_2018": 0.2263623331180391,
      "excess_by_year": {
        "2015": 1.4610825105089869,
        "2016": 0.4657095006249765,
        "2017": -0.0033130707258332004,
        "2018": 0.2750315128218775
      },
      "excess_drawdown": -0.1533747149777721,
      "information_ratio": 2.694992755026343,
      "leave_one_year_active": {
        "2015": 0.0010260725639207372,
        "2016": 0.001132621989618284,
        "2017": 0.0016961898632675792,
        "2018": 0.001212266596509678
      },
      "median_adv20_yuan": 31087758.0,
      "median_circ_mv_yuan": 2251157760.0,
      "paired_sharpe_delta": 0.01803812311766384,
      "passed": false,
      "sharpe": 1.1122689203229494,
      "stress_excess": 0.33417859408381845,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 15.195072170281062,
      "worst_start_excess": 0.3318533811936334,
      "worst_stress_excess": 0.2917424016330946,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.4614276820586753,
      "zero_terminal_excess": 0.3764934738519734
    },
    "G4": {
      "annual": 0.35070599434896477,
      "base_pool_excess": 0.3633398865371459,
      "bench_annual": -0.012074864857331002,
      "bench_drawdown": -0.6297082903726494,
      "bootstrap_lower": 0.0005615780453480442,
      "criteria": {
        "2016_2018": true,
        "G3_passed": false,
        "all_offsets": true,
        "base_pool": true,
        "bootstrap": true,
        "data": true,
        "delete_any_year": true,
        "double_cost_all_offsets": true,
        "excess": true,
        "ir": true,
        "paired_drawdown": false,
        "paired_excess_drawdown": false,
        "paired_sharpe": false,
        "parent_drawdown": false,
        "parent_sharpe": false,
        "retained_excess": true,
        "terminal_zero_common_gates": false,
        "years": true
      },
      "data_ready": true,
      "drawdown": -0.46760220962845095,
      "end_to_end_G0_sharpe_delta": -0.05082050024051066,
      "excess": 0.36278085920629577,
      "excess_2016_2018": 0.21564181611599498,
      "excess_by_year": {
        "2015": 1.4976137492923631,
        "2016": 0.44352532730275673,
        "2017": -0.003128064402733388,
        "2018": 0.25579980729345514
      },
      "excess_drawdown": -0.14325369642388575,
      "information_ratio": 2.6285377834080705,
      "leave_one_year_active": {
        "2015": 0.0009751547286945578,
        "2016": 0.0011462405474514503,
        "2017": 0.0016884780703443135,
        "2018": 0.0012339114157473902
      },
      "median_adv20_yuan": 31007486.0,
      "median_circ_mv_yuan": 2265291520.0,
      "paired_sharpe_delta": 0.0046464843329308,
      "passed": false,
      "sharpe": 1.086404914997308,
      "stress_excess": 0.3214376385433929,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 15.303800638458526,
      "worst_start_excess": 0.33404499468021065,
      "worst_stress_excess": 0.292499289690495,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.46760220962845095,
      "zero_terminal_excess": 0.3597167236294181
    },
    "M0": {
      "annual": 0.2588407931405252,
      "base_pool_excess": 0.27147468532870633,
      "bench_annual": -0.008467377405352638,
      "bench_drawdown": -0.6260684958860756,
      "bootstrap_lower": 0.0003726942274204021,
      "criteria": {
        "2016_2018": true,
        "all_offsets": true,
        "base_pool": true,
        "bootstrap": true,
        "data": true,
        "delete_any_year": true,
        "double_cost_all_offsets": true,
        "excess": true,
        "ir": true,
        "paired_drawdown": false,
        "paired_excess_drawdown": true,
        "paired_sharpe": false,
        "terminal_zero_common_gates": false,
        "years": true
      },
      "data_ready": true,
      "drawdown": -0.48931905353502225,
      "end_to_end_G0_sharpe_delta": -0.2670300651794171,
      "excess": 0.26730817054587785,
      "excess_2016_2018": 0.19436980480677524,
      "excess_by_year": {
        "2015": 0.6898313878010802,
        "2016": 0.3819910604740404,
        "2017": -0.024350658693130245,
        "2018": 0.22557565535270419
      },
      "excess_drawdown": -0.1692523460609286,
      "information_ratio": 1.9038933906438695,
      "leave_one_year_active": {
        "2015": 0.0008976472961423935,
        "2016": 0.0008211713408941281,
        "2017": 0.0013157796912859703,
        "2018": 0.0008701049464004132
      },
      "median_adv20_yuan": 34843504.0,
      "median_circ_mv_yuan": 2420164096.0,
      "paired_sharpe_delta": -0.0974811978824155,
      "passed": false,
      "sharpe": 0.8701953500584017,
      "stress_excess": 0.22566835606787028,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 16.143577166727177,
      "worst_start_excess": 0.21876191405543988,
      "worst_stress_excess": 0.18058680394766913,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.48931905353502225,
      "zero_terminal_excess": 0.26730817054587785
    },
    "M1": {
      "annual": 0.28543211572383276,
      "base_pool_excess": 0.2980660079120139,
      "bench_annual": -0.008467377405352638,
      "bench_drawdown": -0.6260684958860756,
      "bootstrap_lower": 0.0004739637051477309,
      "criteria": {
        "2016_2018": true,
        "all_offsets": true,
        "base_pool": true,
        "bootstrap": true,
        "data": true,
        "delete_any_year": true,
        "double_cost_all_offsets": true,
        "excess": true,
        "ir": true,
        "paired_drawdown": true,
        "paired_excess_drawdown": true,
        "paired_sharpe": false,
        "parent_drawdown": true,
        "parent_sharpe": true,
        "terminal_zero_common_gates": false,
        "years": true
      },
      "data_ready": true,
      "drawdown": -0.45924225212294273,
      "end_to_end_G0_sharpe_delta": -0.20465557403287193,
      "excess": 0.2938994931291854,
      "excess_2016_2018": 0.19444737794653333,
      "excess_by_year": {
        "2015": 1.0307365782847264,
        "2016": 0.39705548997670814,
        "2017": 0.0058922590277159514,
        "2018": 0.22178156953449996
      },
      "excess_drawdown": -0.16094169639285089,
      "information_ratio": 2.1556774570616657,
      "leave_one_year_active": {
        "2015": 0.0009005850147631885,
        "2016": 0.0009249942488146485,
        "2017": 0.0014118234250591103,
        "2018": 0.0010384156153268342
      },
      "median_adv20_yuan": 35240368.0,
      "median_circ_mv_yuan": 2490218752.0,
      "paired_sharpe_delta": -0.03510670673587035,
      "passed": false,
      "sharpe": 0.9325698412049468,
      "stress_excess": 0.24885552816784473,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 16.78345289594767,
      "worst_start_excess": 0.24875345117373915,
      "worst_stress_excess": 0.20474187517212028,
      "years": 4,
      "years_ahead": 4,
      "zero_terminal_drawdown": -0.45924225212294273,
      "zero_terminal_excess": 0.28901096146894933
    },
    "M2": {
      "annual": 0.3219358434240094,
      "base_pool_excess": 0.3345697356121905,
      "bench_annual": -0.008467377405352638,
      "bench_drawdown": -0.6260684958860756,
      "bootstrap_lower": 0.0005712910242648394,
      "criteria": {
        "2016_2018": true,
        "all_offsets": true,
        "base_pool": true,
        "bootstrap": true,
        "data": true,
        "delete_any_year": true,
        "double_cost_all_offsets": true,
        "excess": true,
        "ir": true,
        "paired_drawdown": true,
        "paired_excess_drawdown": true,
        "paired_sharpe": true,
        "parent_drawdown": true,
        "parent_sharpe": true,
        "terminal_zero_common_gates": true,
        "years": true
      },
      "data_ready": true,
      "drawdown": -0.4442364295930079,
      "end_to_end_G0_sharpe_delta": -0.10682496226971638,
      "excess": 0.330403220829362,
      "excess_2016_2018": 0.21098765686593146,
      "excess_by_year": {
        "2015": 1.1083631508073664,
        "2016": 0.43914832078775634,
        "2017": 0.00856867952626078,
        "2018": 0.19936454103078666
      },
      "excess_drawdown": -0.148940440874882,
      "information_ratio": 2.579785368864102,
      "leave_one_year_active": {
        "2015": 0.0009593691520026124,
        "2016": 0.0009591454302402077,
        "2017": 0.0014989863468973137,
        "2018": 0.001154984997110736
      },
      "median_adv20_yuan": 37493780.0,
      "median_circ_mv_yuan": 2885769472.0,
      "paired_sharpe_delta": 0.0627239050272852,
      "passed": true,
      "sharpe": 1.0304004529681023,
      "stress_excess": 0.2861609911186853,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 16.4851075510047,
      "worst_start_excess": 0.2970460426744158,
      "worst_stress_excess": 0.25223330796479704,
      "years": 4,
      "years_ahead": 4,
      "zero_terminal_drawdown": -0.4442364295930079,
      "zero_terminal_excess": 0.330403220829362
    },
    "M3": {
      "annual": 0.31633964015955474,
      "base_pool_excess": 0.32897353234773585,
      "bench_annual": -0.008467377405352638,
      "bench_drawdown": -0.6260684958860756,
      "bootstrap_lower": 0.000540307151882918,
      "criteria": {
        "2016_2018": true,
        "all_offsets": true,
        "base_pool": true,
        "bootstrap": true,
        "data": true,
        "delete_any_year": true,
        "double_cost_all_offsets": true,
        "excess": true,
        "ir": true,
        "paired_drawdown": true,
        "paired_excess_drawdown": true,
        "paired_sharpe": false,
        "terminal_zero_common_gates": false,
        "three_years_not_worse_M2": true,
        "years": true
      },
      "data_ready": true,
      "drawdown": -0.46606286343970876,
      "end_to_end_G0_sharpe_delta": -0.153976843495933,
      "excess": 0.3248070175649074,
      "excess_2016_2018": 0.19843057445995194,
      "excess_by_year": {
        "2015": 1.127522864651866,
        "2016": 0.44118727595390306,
        "2017": -0.010981390015534165,
        "2018": 0.20470699995243918
      },
      "excess_drawdown": -0.12082891869400036,
      "information_ratio": 2.8070733183968084,
      "leave_one_year_active": {
        "2015": 0.0009098107904455955,
        "2016": 0.0009222984168055951,
        "2017": 0.0014811401712383704,
        "2018": 0.0011089789429125192
      },
      "median_adv20_yuan": 37588180.0,
      "median_circ_mv_yuan": 3051301632.0,
      "paired_sharpe_delta": 0.01557202380106859,
      "passed": false,
      "sharpe": 0.9832485717418857,
      "stress_excess": 0.2793307440616897,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 16.59232589380295,
      "worst_start_excess": 0.2747949803618356,
      "worst_stress_excess": 0.23135329897745727,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.46606286343970876,
      "zero_terminal_excess": 0.3248070175649074
    },
    "M4": {
      "annual": 0.23209392455061684,
      "base_pool_excess": 0.24472781673879795,
      "bench_annual": -0.008467377405352638,
      "bench_drawdown": -0.6260684958860756,
      "bootstrap_lower": 0.00038352846320831703,
      "criteria": {
        "2016_2018": true,
        "all_offsets": true,
        "base_pool": true,
        "bootstrap": true,
        "data": true,
        "delete_any_year": true,
        "double_cost_all_offsets": true,
        "excess": true,
        "ir": true,
        "paired_drawdown": true,
        "paired_excess_drawdown": true,
        "paired_sharpe": false,
        "parent_drawdown": false,
        "parent_sharpe": false,
        "terminal_zero_common_gates": false,
        "years": true
      },
      "data_ready": true,
      "drawdown": -0.4544043230897825,
      "end_to_end_G0_sharpe_delta": -0.3398297677913409,
      "excess": 0.24056130195596948,
      "excess_2016_2018": 0.1371520167612862,
      "excess_by_year": {
        "2015": 0.966580365699939,
        "2016": 0.30859197775056635,
        "2017": -0.013119944856164412,
        "2018": 0.12370851521415288
      },
      "excess_drawdown": -0.12490260451893581,
      "information_ratio": 2.100432384429307,
      "leave_one_year_active": {
        "2015": 0.0006432842773770292,
        "2016": 0.0007309726960871515,
        "2017": 0.0011474016055066944,
        "2018": 0.0008787890840237859
      },
      "median_adv20_yuan": 47663268.0,
      "median_circ_mv_yuan": 3730806016.0,
      "paired_sharpe_delta": -0.1702809004943393,
      "passed": false,
      "sharpe": 0.7973956474464778,
      "stress_excess": 0.1953673716878529,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 18.030366289983377,
      "worst_start_excess": 0.21220235829704726,
      "worst_stress_excess": 0.1678928698246146,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.4544043230897825,
      "zero_terminal_excess": 0.24056130195596948
    }
  },
  "dev_paired_G0": {
    "F0": {
      "annual": -0.0013852998122245719,
      "base_pool_excess": 0.011248592375956545,
      "bench_annual": -0.06921639672012703,
      "bench_drawdown": -0.6289924585916803,
      "drawdown": -0.5449370427963284,
      "excess": 0.06783109690790246,
      "excess_2016_2018": 0.030453494634036682,
      "excess_by_year": {
        "2015": 0.29550412489906286,
        "2016": 0.06396009544572645,
        "2017": -0.07038112330277163,
        "2018": 0.06941846588183409
      },
      "excess_drawdown": -0.16280330452035902,
      "information_ratio": 0.5464741635611619,
      "leave_one_year_active": {
        "2015": 0.0001444854426592426,
        "2016": 0.0002470527345758182,
        "2017": 0.00045702728981434146,
        "2018": 0.00024353394810827658
      },
      "median_adv20_yuan": 148374944.0,
      "median_circ_mv_yuan": 12930631168.0,
      "sharpe": 0.15046529735341901,
      "stress_excess": 0.04954251055733094,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 8.618990444163693,
      "worst_start_excess": 0.051462746648017754,
      "worst_stress_excess": 0.03373145434823133,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.5449370427963284,
      "zero_terminal_excess": 0.06783109690790246
    },
    "F1": {
      "annual": -0.0013852998122245719,
      "base_pool_excess": 0.011248592375956545,
      "bench_annual": -0.06921639672012703,
      "bench_drawdown": -0.6289924585916803,
      "drawdown": -0.5449370427963284,
      "excess": 0.06783109690790246,
      "excess_2016_2018": 0.030453494634036682,
      "excess_by_year": {
        "2015": 0.29550412489906286,
        "2016": 0.06396009544572645,
        "2017": -0.07038112330277163,
        "2018": 0.06941846588183409
      },
      "excess_drawdown": -0.16280330452035902,
      "information_ratio": 0.5464741635611619,
      "leave_one_year_active": {
        "2015": 0.0001444854426592426,
        "2016": 0.0002470527345758182,
        "2017": 0.00045702728981434146,
        "2018": 0.00024353394810827658
      },
      "median_adv20_yuan": 148374944.0,
      "median_circ_mv_yuan": 12930631168.0,
      "sharpe": 0.15046529735341901,
      "stress_excess": 0.04954251055733094,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 8.618990444163693,
      "worst_start_excess": 0.051462746648017754,
      "worst_stress_excess": 0.03373145434823133,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.5449370427963284,
      "zero_terminal_excess": 0.06783109690790246
    },
    "G0": {
      "annual": 0.3853231545364413,
      "base_pool_excess": 0.3979570467246224,
      "bench_annual": -0.012633892188181117,
      "bench_drawdown": -0.6353848275179848,
      "bootstrap_lower": 0.0006304616664228731,
      "criteria": {
        "2016_2018": true,
        "all_offsets": true,
        "base_pool": true,
        "baseline_only": false,
        "bootstrap": true,
        "data": true,
        "delete_any_year": true,
        "double_cost_all_offsets": true,
        "excess": true,
        "ir": true,
        "paired_drawdown": false,
        "paired_excess_drawdown": true,
        "paired_sharpe": false,
        "terminal_zero_common_gates": false,
        "years": true
      },
      "data_ready": true,
      "drawdown": -0.46811324460178527,
      "end_to_end_G0_sharpe_delta": 0.0,
      "excess": 0.3979570467246224,
      "excess_2016_2018": 0.23141516834797926,
      "excess_by_year": {
        "2015": 1.5586907695086611,
        "2016": 0.4441448337976047,
        "2017": -0.0006386664133041231,
        "2018": 0.2895942522316609
      },
      "excess_drawdown": -0.13962764737726513,
      "information_ratio": 2.871788084590894,
      "leave_one_year_active": {
        "2015": 0.0010476370061468284,
        "2016": 0.0012346282599311682,
        "2017": 0.0017555416723212638,
        "2018": 0.001273874034601255
      },
      "median_adv20_yuan": 30514536.0,
      "median_circ_mv_yuan": 2120089344.0,
      "paired_sharpe_delta": 0.0,
      "passed": false,
      "sharpe": 1.1372254152378187,
      "stress_excess": 0.35599465378678796,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 15.058566520419628,
      "worst_start_excess": 0.3210074546281131,
      "worst_stress_excess": 0.28170762714891195,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.46811324460178527,
      "zero_terminal_excess": 0.3809639460742955
    },
    "G1": {
      "annual": 0.3853231545364413,
      "base_pool_excess": 0.3979570467246224,
      "bench_annual": -0.012633892188181117,
      "bench_drawdown": -0.6353848275179848,
      "bootstrap_lower": 0.0006304616664228731,
      "criteria": {
        "2016_2018": true,
        "all_offsets": true,
        "base_pool": true,
        "baseline_only": false,
        "bootstrap": true,
        "data": true,
        "delete_any_year": true,
        "double_cost_all_offsets": true,
        "excess": true,
        "ir": true,
        "paired_drawdown": false,
        "paired_excess_drawdown": true,
        "paired_sharpe": false,
        "terminal_zero_common_gates": false,
        "years": true
      },
      "data_ready": true,
      "drawdown": -0.46811324460178527,
      "end_to_end_G0_sharpe_delta": 0.0,
      "excess": 0.3979570467246224,
      "excess_2016_2018": 0.23141516834797926,
      "excess_by_year": {
        "2015": 1.5586907695086611,
        "2016": 0.4441448337976047,
        "2017": -0.0006386664133041231,
        "2018": 0.2895942522316609
      },
      "excess_drawdown": -0.13962764737726513,
      "information_ratio": 2.871788084590894,
      "leave_one_year_active": {
        "2015": 0.0010476370061468284,
        "2016": 0.0012346282599311682,
        "2017": 0.0017555416723212638,
        "2018": 0.001273874034601255
      },
      "median_adv20_yuan": 30514536.0,
      "median_circ_mv_yuan": 2120089344.0,
      "paired_sharpe_delta": 0.0,
      "passed": false,
      "sharpe": 1.1372254152378187,
      "stress_excess": 0.35599465378678796,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 15.058566520419628,
      "worst_start_excess": 0.3210074546281131,
      "worst_stress_excess": 0.28170762714891195,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.46811324460178527,
      "zero_terminal_excess": 0.3809639460742955
    },
    "G2": {
      "annual": 0.3596398835254223,
      "base_pool_excess": 0.3722737757136034,
      "bench_annual": -0.008467377405352638,
      "bench_drawdown": -0.6260684958860756,
      "drawdown": -0.46554181803526673,
      "excess": 0.36810726093077495,
      "excess_2016_2018": 0.219571692593739,
      "excess_by_year": {
        "2015": 1.5320545741536284,
        "2016": 0.44446765541647726,
        "2017": -0.02178399500403011,
        "2018": 0.2764278609423639
      },
      "excess_drawdown": -0.1542317042333497,
      "information_ratio": 2.6248310999456175,
      "leave_one_year_active": {
        "2015": 0.0010008571076136148,
        "2016": 0.001165295643615252,
        "2017": 0.0017183396451048462,
        "2018": 0.0012212485326670746
      },
      "median_adv20_yuan": 30847164.0,
      "median_circ_mv_yuan": 2173821184.0,
      "sharpe": 1.0942307972052856,
      "stress_excess": 0.32690554397555627,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 15.00589793132263,
      "worst_start_excess": 0.3374026890425238,
      "worst_stress_excess": 0.2974746689667259,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.46554181803526673,
      "zero_terminal_excess": 0.36322616729335344
    },
    "G3": {
      "annual": 0.3596398835254223,
      "base_pool_excess": 0.3722737757136034,
      "bench_annual": -0.008467377405352638,
      "bench_drawdown": -0.6260684958860756,
      "drawdown": -0.46554181803526673,
      "excess": 0.36810726093077495,
      "excess_2016_2018": 0.219571692593739,
      "excess_by_year": {
        "2015": 1.5320545741536284,
        "2016": 0.44446765541647726,
        "2017": -0.02178399500403011,
        "2018": 0.2764278609423639
      },
      "excess_drawdown": -0.1542317042333497,
      "information_ratio": 2.6248310999456175,
      "leave_one_year_active": {
        "2015": 0.0010008571076136148,
        "2016": 0.001165295643615252,
        "2017": 0.0017183396451048462,
        "2018": 0.0012212485326670746
      },
      "median_adv20_yuan": 30847164.0,
      "median_circ_mv_yuan": 2173821184.0,
      "sharpe": 1.0942307972052856,
      "stress_excess": 0.32690554397555627,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 15.00589793132263,
      "worst_start_excess": 0.3374026890425238,
      "worst_stress_excess": 0.2974746689667259,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.46554181803526673,
      "zero_terminal_excess": 0.36322616729335344
    },
    "G4": {
      "annual": 0.3541899744267991,
      "base_pool_excess": 0.36682386661498023,
      "bench_annual": -0.012074864857331002,
      "bench_drawdown": -0.6297082903726494,
      "drawdown": -0.47743565936087917,
      "excess": 0.3662648392841301,
      "excess_2016_2018": 0.2098669872118044,
      "excess_by_year": {
        "2015": 1.4736448886862235,
        "2016": 0.41898635867889333,
        "2017": -0.03141445124200215,
        "2018": 0.2666061707247239
      },
      "excess_drawdown": -0.1400104670658997,
      "information_ratio": 2.6231387027177924,
      "leave_one_year_active": {
        "2015": 0.0009539105536002647,
        "2016": 0.001173328409783162,
        "2017": 0.0017044493900796396,
        "2018": 0.0012284183769336403
      },
      "median_adv20_yuan": 30809588.0,
      "median_circ_mv_yuan": 2192365056.0,
      "sharpe": 1.0817584306643773,
      "stress_excess": 0.3260726882371955,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 15.026435323900154,
      "worst_start_excess": 0.3194221240425341,
      "worst_stress_excess": 0.27902469044720846,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.47743565936087917,
      "zero_terminal_excess": 0.3627235690726611
    },
    "M0": {
      "annual": 0.3017245498843335,
      "base_pool_excess": 0.3143584420725146,
      "bench_annual": -0.008467377405352638,
      "bench_drawdown": -0.6260684958860756,
      "drawdown": -0.49154911093730297,
      "excess": 0.31019192728968614,
      "excess_2016_2018": 0.2209935890193111,
      "excess_by_year": {
        "2015": 0.8146149337243747,
        "2016": 0.4362430130843171,
        "2017": -0.002266948342517283,
        "2018": 0.2680575756618241
      },
      "excess_drawdown": -0.19986689638069427,
      "information_ratio": 2.1268709315128067,
      "leave_one_year_active": {
        "2015": 0.001001632444063776,
        "2016": 0.0008779864036763176,
        "2017": 0.0013979379872347177,
        "2018": 0.0009321467389018683
      },
      "median_adv20_yuan": 33627136.0,
      "median_circ_mv_yuan": 2454769664.0,
      "sharpe": 0.9676765479408171,
      "stress_excess": 0.2657823281036297,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 16.376634401722864,
      "worst_start_excess": 0.20639689162507147,
      "worst_stress_excess": 0.16695628146498642,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.49154911093730297,
      "zero_terminal_excess": 0.31019192728968614
    },
    "M1": {
      "annual": 0.3017245498843335,
      "base_pool_excess": 0.3143584420725146,
      "bench_annual": -0.008467377405352638,
      "bench_drawdown": -0.6260684958860756,
      "drawdown": -0.49154911093730297,
      "excess": 0.31019192728968614,
      "excess_2016_2018": 0.2209935890193111,
      "excess_by_year": {
        "2015": 0.8146149337243747,
        "2016": 0.4362430130843171,
        "2017": -0.002266948342517283,
        "2018": 0.2680575756618241
      },
      "excess_drawdown": -0.19986689638069427,
      "information_ratio": 2.1268709315128067,
      "leave_one_year_active": {
        "2015": 0.001001632444063776,
        "2016": 0.0008779864036763176,
        "2017": 0.0013979379872347177,
        "2018": 0.0009321467389018683
      },
      "median_adv20_yuan": 33627136.0,
      "median_circ_mv_yuan": 2454769664.0,
      "sharpe": 0.9676765479408171,
      "stress_excess": 0.2657823281036297,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 16.376634401722864,
      "worst_start_excess": 0.20639689162507147,
      "worst_stress_excess": 0.16695628146498642,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.49154911093730297,
      "zero_terminal_excess": 0.31019192728968614
    },
    "M2": {
      "annual": 0.3017245498843335,
      "base_pool_excess": 0.3143584420725146,
      "bench_annual": -0.008467377405352638,
      "bench_drawdown": -0.6260684958860756,
      "drawdown": -0.49154911093730297,
      "excess": 0.31019192728968614,
      "excess_2016_2018": 0.2209935890193111,
      "excess_by_year": {
        "2015": 0.8146149337243747,
        "2016": 0.4362430130843171,
        "2017": -0.002266948342517283,
        "2018": 0.2680575756618241
      },
      "excess_drawdown": -0.19986689638069427,
      "information_ratio": 2.1268709315128067,
      "leave_one_year_active": {
        "2015": 0.001001632444063776,
        "2016": 0.0008779864036763176,
        "2017": 0.0013979379872347177,
        "2018": 0.0009321467389018683
      },
      "median_adv20_yuan": 33627136.0,
      "median_circ_mv_yuan": 2454769664.0,
      "sharpe": 0.9676765479408171,
      "stress_excess": 0.2657823281036297,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 16.376634401722864,
      "worst_start_excess": 0.20639689162507147,
      "worst_stress_excess": 0.16695628146498642,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.49154911093730297,
      "zero_terminal_excess": 0.31019192728968614
    },
    "M3": {
      "annual": 0.3017245498843335,
      "base_pool_excess": 0.3143584420725146,
      "bench_annual": -0.008467377405352638,
      "bench_drawdown": -0.6260684958860756,
      "drawdown": -0.49154911093730297,
      "excess": 0.31019192728968614,
      "excess_2016_2018": 0.2209935890193111,
      "excess_by_year": {
        "2015": 0.8146149337243747,
        "2016": 0.4362430130843171,
        "2017": -0.002266948342517283,
        "2018": 0.2680575756618241
      },
      "excess_drawdown": -0.19986689638069427,
      "information_ratio": 2.1268709315128067,
      "leave_one_year_active": {
        "2015": 0.001001632444063776,
        "2016": 0.0008779864036763176,
        "2017": 0.0013979379872347177,
        "2018": 0.0009321467389018683
      },
      "median_adv20_yuan": 33627136.0,
      "median_circ_mv_yuan": 2454769664.0,
      "sharpe": 0.9676765479408171,
      "stress_excess": 0.2657823281036297,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 16.376634401722864,
      "worst_start_excess": 0.20639689162507147,
      "worst_stress_excess": 0.16695628146498642,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.49154911093730297,
      "zero_terminal_excess": 0.31019192728968614
    },
    "M4": {
      "annual": 0.3017245498843335,
      "base_pool_excess": 0.3143584420725146,
      "bench_annual": -0.008467377405352638,
      "bench_drawdown": -0.6260684958860756,
      "drawdown": -0.49154911093730297,
      "excess": 0.31019192728968614,
      "excess_2016_2018": 0.2209935890193111,
      "excess_by_year": {
        "2015": 0.8146149337243747,
        "2016": 0.4362430130843171,
        "2017": -0.002266948342517283,
        "2018": 0.2680575756618241
      },
      "excess_drawdown": -0.19986689638069427,
      "information_ratio": 2.1268709315128067,
      "leave_one_year_active": {
        "2015": 0.001001632444063776,
        "2016": 0.0008779864036763176,
        "2017": 0.0013979379872347177,
        "2018": 0.0009321467389018683
      },
      "median_adv20_yuan": 33627136.0,
      "median_circ_mv_yuan": 2454769664.0,
      "sharpe": 0.9676765479408171,
      "stress_excess": 0.2657823281036297,
      "subperiod_excess": {
        "2019-2021": null,
        "2022-2024": null,
        "2025-2026": null
      },
      "turnover": 16.376634401722864,
      "worst_start_excess": 0.20639689162507147,
      "worst_stress_excess": 0.16695628146498642,
      "years": 4,
      "years_ahead": 3,
      "zero_terminal_drawdown": -0.49154911093730297,
      "zero_terminal_excess": 0.31019192728968614
    }
  },
  "final_results": {
    "G0": {
      "annual": 0.23301764045217577,
      "base_pool_excess": 0.13148550784556345,
      "bench_annual": 0.10153213260661231,
      "bench_drawdown": -0.3476390452963858,
      "bootstrap_lower": null,
      "criteria": {
        "all_offsets": true,
        "base_pool": true,
        "baseline_only": false,
        "benchmark_drawdown": false,
        "bootstrap": false,
        "data": true,
        "double_cost_all_offsets": true,
        "excess": true,
        "ir": true,
        "paired_drawdown": false,
        "paired_sharpe": false,
        "subperiods": true,
        "terminal_zero_common_gates": false,
        "years": true
      },
      "data_ready": true,
      "drawdown": -0.3873892715112296,
      "end_to_end_G0_sharpe_delta": 0.0,
      "excess": 0.13148550784556345,
      "excess_2016_2018": null,
      "excess_by_year": {
        "2019": 0.19659534103608745,
        "2020": -0.00892648117702366,
        "2021": 0.19199431884720486,
        "2022": 0.1524088091246375,
        "2023": 0.19267406858207803,
        "2024": 0.06156464290498631,
        "2025": 0.23612509957354733,
        "2026": 0.11449045044065692
      },
      "excess_drawdown": -0.1730527539939138,
      "information_ratio": 1.012564427295747,
      "leave_one_year_active": {
        "2019": 0.0005185908865804853,
        "2020": 0.0006156518107112399,
        "2021": 0.0005250151996292667,
        "2022": 0.0005089445141920138,
        "2023": 0.0005076446711968114,
        "2024": 0.000562636506663629,
        "2025": 0.0005285181850102676,
        "2026": 0.0005459434521248553
      },
      "median_adv20_yuan": 26682264.0,
      "median_circ_mv_yuan": 1797409024.0,
      "paired_sharpe_delta": 0.0,
      "passed": false,
      "sharpe": 0.885009442277759,
      "stress_excess": 0.08591215034441946,
      "subperiod_excess": {
        "2019-2021": 0.13248274398883875,
        "2022-2024": 0.14705557397080504,
        "2025-2026": 0.1504635189561745
      },
      "turnover": 16.864421326748527,
      "worst_start_excess": 0.0987111074717375,
      "worst_stress_excess": 0.05618811700471271,
      "years": 8,
      "years_ahead": 7,
      "zero_terminal_drawdown": -0.3873892715112296,
      "zero_terminal_excess": 0.11661644055189979
    },
    "M2": {
      "annual": 0.24718475752265712,
      "base_pool_excess": 0.1456526249160448,
      "bench_annual": 0.10875464255937684,
      "bench_drawdown": -0.34477910266972267,
      "bootstrap_lower": 0.0002638477955966113,
      "criteria": {
        "all_offsets": true,
        "base_pool": true,
        "benchmark_drawdown": true,
        "bootstrap": true,
        "data": true,
        "double_cost_all_offsets": true,
        "excess": true,
        "ir": true,
        "paired_drawdown": true,
        "paired_sharpe": false,
        "subperiods": true,
        "terminal_zero_common_gates": false,
        "years": true
      },
      "data_ready": true,
      "drawdown": -0.37623358610587415,
      "end_to_end_G0_sharpe_delta": 0.07197346497763268,
      "excess": 0.13843011496328028,
      "excess_2016_2018": null,
      "excess_by_year": {
        "2019": 0.12865827383878803,
        "2020": 0.2326702973224909,
        "2021": 0.047018538858350056,
        "2022": 0.2666271865581302,
        "2023": 0.22271530656340488,
        "2024": -0.038814189306677016,
        "2025": 0.21533990975193118,
        "2026": 0.04095139541773296
      },
      "excess_drawdown": -0.18383118728766973,
      "information_ratio": 1.1211103011553611,
      "leave_one_year_active": {
        "2019": 0.0005275417335461678,
        "2020": 0.0005068051556331664,
        "2021": 0.0005681170030506517,
        "2022": 0.00042963103934883884,
        "2023": 0.0004786244239492839,
        "2024": 0.0005993805281321106,
        "2025": 0.0005091650191038912,
        "2026": 0.0005592877968573692
      },
      "median_adv20_yuan": 26721176.0,
      "median_circ_mv_yuan": 2227076096.0,
      "paired_sharpe_delta": -0.013268028629178308,
      "passed": false,
      "sharpe": 0.9569829072553917,
      "stress_excess": 0.09215993303427295,
      "subperiod_excess": {
        "2019-2021": 0.1404606956101666,
        "2022-2024": 0.15988416197673572,
        "2025-2026": 0.11632837447678335
      },
      "turnover": 17.508337319336963,
      "worst_start_excess": 0.11937189766315082,
      "worst_stress_excess": 0.07328265175020299,
      "years": 8,
      "years_ahead": 7,
      "zero_terminal_drawdown": -0.37623358610587415,
      "zero_terminal_excess": 0.13807597839290375
    }
  },
  "final_paired_G0": {
    "G0": {
      "annual": 0.23301764045217577,
      "base_pool_excess": 0.13148550784556345,
      "bench_annual": 0.10153213260661231,
      "bench_drawdown": -0.3476390452963858,
      "bootstrap_lower": null,
      "criteria": {
        "all_offsets": true,
        "base_pool": true,
        "baseline_only": false,
        "benchmark_drawdown": false,
        "bootstrap": false,
        "data": true,
        "double_cost_all_offsets": true,
        "excess": true,
        "ir": true,
        "paired_drawdown": false,
        "paired_sharpe": false,
        "subperiods": true,
        "terminal_zero_common_gates": false,
        "years": true
      },
      "data_ready": true,
      "drawdown": -0.3873892715112296,
      "end_to_end_G0_sharpe_delta": 0.0,
      "excess": 0.13148550784556345,
      "excess_2016_2018": null,
      "excess_by_year": {
        "2019": 0.19659534103608745,
        "2020": -0.00892648117702366,
        "2021": 0.19199431884720486,
        "2022": 0.1524088091246375,
        "2023": 0.19267406858207803,
        "2024": 0.06156464290498631,
        "2025": 0.23612509957354733,
        "2026": 0.11449045044065692
      },
      "excess_drawdown": -0.1730527539939138,
      "information_ratio": 1.012564427295747,
      "leave_one_year_active": {
        "2019": 0.0005185908865804853,
        "2020": 0.0006156518107112399,
        "2021": 0.0005250151996292667,
        "2022": 0.0005089445141920138,
        "2023": 0.0005076446711968114,
        "2024": 0.000562636506663629,
        "2025": 0.0005285181850102676,
        "2026": 0.0005459434521248553
      },
      "median_adv20_yuan": 26682264.0,
      "median_circ_mv_yuan": 1797409024.0,
      "paired_sharpe_delta": 0.0,
      "passed": false,
      "sharpe": 0.885009442277759,
      "stress_excess": 0.08591215034441946,
      "subperiod_excess": {
        "2019-2021": 0.13248274398883875,
        "2022-2024": 0.14705557397080504,
        "2025-2026": 0.1504635189561745
      },
      "turnover": 16.864421326748527,
      "worst_start_excess": 0.0987111074717375,
      "worst_stress_excess": 0.05618811700471271,
      "years": 8,
      "years_ahead": 7,
      "zero_terminal_drawdown": -0.3873892715112296,
      "zero_terminal_excess": 0.11661644055189979
    },
    "M2": {
      "annual": 0.2580244097722071,
      "base_pool_excess": 0.15649227716559477,
      "bench_annual": 0.10875464255937684,
      "bench_drawdown": -0.34477910266972267,
      "drawdown": -0.3856476831320179,
      "excess": 0.14926976721283025,
      "excess_2016_2018": null,
      "excess_by_year": {
        "2019": 0.2267277006637466,
        "2020": 0.14008730818345627,
        "2021": 0.1149215157669683,
        "2022": 0.24572239199749135,
        "2023": 0.23899133393372562,
        "2024": -0.025578267730884674,
        "2025": 0.22022196666867677,
        "2026": 0.04182459744775707
      },
      "excess_drawdown": -0.18759307951340154,
      "information_ratio": 1.1707801476490038,
      "leave_one_year_active": {
        "2019": 0.0005471182969684038,
        "2020": 0.0005771483768035499,
        "2021": 0.000577440587561976,
        "2022": 0.000498953569289348,
        "2023": 0.0005212935349841449,
        "2024": 0.0006321140042568193,
        "2025": 0.0005559907194714955,
        "2026": 0.0005914868627592891
      },
      "median_adv20_yuan": 24951632.0,
      "median_circ_mv_yuan": 1851683456.0,
      "sharpe": 0.97025093588457,
      "stress_excess": 0.10087095188080797,
      "subperiod_excess": {
        "2019-2021": 0.16835520835428697,
        "2022-2024": 0.1532569609061818,
        "2025-2026": 0.12796606499765062
      },
      "turnover": 17.606336956672674,
      "worst_start_excess": 0.11735806456783715,
      "worst_stress_excess": 0.07127384950068305,
      "years": 8,
      "years_ahead": 7,
      "zero_terminal_drawdown": -0.3856476831320179,
      "zero_terminal_excess": 0.14325239160406555
    }
  }
}
```
