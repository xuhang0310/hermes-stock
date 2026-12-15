# 自动选股多方案横评与二期挑战者共享接口契约

定稿日期：2026-12-06
适用模块：`backend/app/quant/automatic_selection_*` ↔ `frontend/src/views/AutomaticSelectionView.vue`

## 1. 服务基础约定

- **本地开发端口**：后端 FastAPI `http://127.0.0.1:8000`，前端 Vite `http://127.0.0.1:5173`（代理 `/api/* -> :8000`）。
- **鉴权与权限**：沿用 Bearer Token（`hermes_stock_token`）；本契约新增只读接口使用 `Depends(require_permission("data:read"))`。
- **响应信封**：统一使用 `backend/app/core/response.py` 的 `ok(data)` / `fail(message, code=...)`：
  ```json
  {
    "success": true,
    "data": {},
    "message": "ok",
    "trace_id": "16hex"
  }
  ```
- **合规呈现红线（`AGENTS.md`）**：
  - 未完成 `<=2018 dev` + 一次性 `>=2019 final` 两关历史回测通过的策略，`validation_status` 必须为 `"unvalidated"`，前端只显示“挑战者观察中（未验证）”，严禁出现“买入”“动手”“经过实证校准”“经过验证”文案。
  - 目前仅 `model-rank-30` 为 `"validated"`（若后续 `model-quality-30` 的 `selection_v2_final.json` 实证通过，再由配置显式升级）。

---

## 2. 新增挑战者策略：`model-quality-30`

- **策略标识**：`strategy_key = "model-quality-30"`
- **展示名称**：`"模型优选前 30（行业分散+排雷挑战者，未验证）"`
- **生命周期状态**：`"challenger"`（由 `repository.ensure_model_quality_strategy()` 在入库与排名时幂等创建一次，不改变默认展示策略 `model-rank-30`，也不修改任何既有策略的配置哈希与 `SCORING_IMPLEMENTATION_VERSION`）。
- **打分与约束定义**：
  - 新增可选基础特征 `"model_quality"`（加入 `_BASE_FEATURES` 与 `DIMENSIONS` 的 `"quality_model"` 维度，不影响旧配置指纹）：
    - 以当日 `stock_model_signals.model_rank`（若本地存在导出通过的 `quant/rank_model_v2.json` 则优先由 `rank_model_v2` 推理）为基础分位；
    - 硬性排雷剔除（记 `model_quality_excluded`，不给分）：① `stock_event_signals` 近 30 日命中 `VETO_POLARITY`（立案调查/退市风险/财务造假）；② `stock_financial_pit` 最新已披露财报（`ann_date <= trade_date`）满足 `debt_to_assets > 85.0 and roe < 0`。
  - 组合约束：`top_n = 30`，`min_listing_days = 180`，`min_avg_amount = 20000.0`（千元），`winsor_lower = 0.0`，`winsor_upper = 1.0`，`constraints = {"max_per_industry": 4, "max_per_market_cap_bucket": 0}`，`rebalance = {"every_days": 10, "hold_rank_multiple": 2.0}`。

---

## 3. 新增接口：`GET /api/automatic-selection/comparison`

### 3.1 请求参数（Query）
| 参数名 | 类型 | 必填 | 默认值 | 校验规则与说明 |
|---|---|---|---|---|
| `limit` | `int` | 否 | `60` | `1 <= limit <= 250`，每个策略回溯比较的最大已完成运行期数 |
| `trade_date` | `str \| null` | 否 | `null` | `^\d{8}$`；指定持仓画像与重合度对比的目标交易日，不传则取有最多启用策略完成运行的最新交易日 |

### 3.2 成功响应 `data` 结构（HTTP 200）

2026-12-15 增补。每个方案增加 `version`，`latest_run` 和 `latest_completed_run` 均可为空，记录最近启动、最近完成批次的名称、方案编号、版本、交易日、启动时间、状态和运行编号。共同期行新增 `benchmark_min` 和 `benchmark_max`，来自各期评估的基准池数量。缺记录返回空值。以下为部分字段示例。

```json
{
  "as_of_trade_date": "20261204",
  "disclaimer": "这是按固定规则打分排序的研究结果，不是对未来涨跌的预测，也不构成投资建议。",
  "strategies": [
    {
      "strategy_id": 2,
      "strategy_key": "model-rank-30",
      "name": "模型排名前 30（挑战者）",
      "lifecycle_state": "challenger",
      "is_official": false,
      "is_default_display": true,
      "validation_status": "validated",
      "validation_label": "历史两关通过",
      "method_brief": "7项量价反转特征 LightGBM 排序，每10日换仓，无行业上限",
      "rebalance_mode": "periodic",
      "rebalance_every_days": 10,
      "max_per_industry": 0,
      "latest_trade_date": "20261204",
      "completed_runs": 15,
      "portfolio_profile": {
        "trade_date": "20261204",
        "pick_count": 30,
        "max_industry_share": 0.2,
        "top_industries": [
          { "industry": "专用设备", "count": 6, "share": 0.2 }
        ],
        "cap_distribution": { "small": 24, "mid": 6, "large": 0 },
        "median_total_mv_yi": 36.4,
        "median_avg_amount_wan": 4120.5,
        "since_selection": {
          "entry_date": "20261205",
          "as_of_date": "20261205",
          "basket_return": -0.0042,
          "benchmark_return": 0.0015,
          "excess_return": -0.0057
        }
      },
      "horizons": [
        {
          "horizon": 5,
          "completed": 10,
          "pending": 5,
          "insufficient": 0,
          "wins": 1,
          "win_rate": 0.1,
          "avg_basket_return": -0.009743,
          "avg_benchmark_return": 0.014018,
          "avg_excess_return": -0.023761,
          "best_excess_return": 0.018429,
          "worst_excess_return": -0.051371
        }
      ]
    }
  ],
  "common_window": {
    "horizon": 5,
    "strategy_ids": [1, 2, 3],
    "common_dates_count": 8,
    "first_trade_date": "20261118",
    "last_trade_date": "20261127",
    "standings": [
      {
        "strategy_id": 1,
        "strategy_key": "forward-multifactor",
        "name": "前瞻多因子基准策略",
        "periods": 8,
        "wins": 5,
        "win_rate": 0.625,
        "avg_basket_return": 0.0112,
        "avg_benchmark_return": 0.0155,
        "avg_excess_return": -0.0043,
        "worst_excess_return": -0.0211
      }
    ],
    "series": [
      {
        "trade_date": "20261118",
        "excess_by_strategy": {
          "1": 0.0082,
          "2": -0.0315,
          "3": -0.0194
        }
      }
    ]
  },
  "overlap": {
    "trade_date": "20261204",
    "pairs": [
      {
        "left_strategy_id": 2,
        "left_name": "模型排名前 30（挑战者）",
        "right_strategy_id": 3,
        "right_name": "分层打分前 30（挑战者，未验证）",
        "left_count": 30,
        "right_count": 30,
        "shared_count": 3,
        "jaccard": 0.0526,
        "shared_symbols": ["002107.SZ", "603237.SH", "605138.SH"]
      }
    ]
  }
}
```

### 3.3 边界与错误约定
- 若系统尚无任何启用策略，`strategies` 返回 `[]`，`common_window.common_dates_count = 0`，`overlap.pairs = []`，HTTP 仍返回 `200`（前端渲染空状态，不弹红框报错）。
- 若传入 `trade_date` 格式不合法，FastAPI Query 校验返回 `422`；若指定 `trade_date` 在所有启用策略中均无已完成运行，返回 HTTP `404` + `fail("指定交易日尚无已完成的多方案对比结果", code="not_found")`。
- `common_window` 仅纳入在最新窗口内**至少有 1 期已完成 5 日评估**的启用策略做日期求交集，避免刚新建、0 期到期的挑战者把所有老方案的共同对比区间清空为 0 期（0 期的新挑战者仍在 `strategies` 列表和 `overlap` 持仓重合度中完整展示，并在共同窗口旁注明“新方案尚无到期 5 日评估，暂不参与历史交集统计”）。


---

## 4. `GET /api/automatic-selection/daily` 增量字段：`regime_cap`（2026-12-06 实证通过后接入）

基于 `2026-12-06` 唯一一次样本外验证通过的结论（`model_30_l1_cap`，见 `docs/quant-selection-v2-plan.md` 第 5.2 节），当 `daily_view` 展示的是已验证的 **`model-rank-30`** 时，响应顶层增加可选只读字段 `regime_cap`（其他未验证策略该字段为 `null`；若当日 `market_regime` 尚无记录则优雅返回 `null`，绝不阻塞主接口）：

```json
{
  "regime_cap": {
    "trade_date": "20261204",
    "stance": "defense",
    "stance_label": "防守",
    "regime_score": 18.0,
    "max_position_pct": 30,
    "summary": "大盘温度：防守（18 分）· 实证参考总仓位上限 30%",
    "evidence_note": "2019–2026 样本外验证：模型前 30 配合 L1 动态仓位上限（90%/60%/30%），最大回撤由 -40.3% 降至 -18.5%（夏普 0.954 vs 0.891），代价是平均仓位约 56%、牛市急涨年份少赚。"
  }
}
```
