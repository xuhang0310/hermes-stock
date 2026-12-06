"""Comparison contract and model-quality challenger, using only in-memory SQLite."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app.auth.auth import AuthContext, get_current_user
from backend.app.core.database import Base
from backend.app.core.models import (
    AutomaticSelectionCandidate as Candidate, AutomaticSelectionRun as Run,
    AutomaticSelectionEvaluation as Evaluation, AutomaticSelectionStrategy as Strategy,
    MarketRegimeDaily, StockEventSignal, StockFinancialPit, User,
)
from backend.app.quant import automatic_selection_api as api
from backend.app.quant import automatic_selection_presentation as p
from backend.app.quant import automatic_selection_repository as repo
from backend.app.quant import automatic_selection_scoring as s
from backend.app.quant import automatic_selection_service as service
from tests.test_automatic_selection_model_rank import _pool, _row, TARGET_DATE


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:", poolclass=StaticPool,
                                    connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.addCleanup(self.engine.dispose)
        self.session = sessionmaker(bind=self.engine, expire_on_commit=False)
        for module in (repo, p, service):
            patcher = patch.object(module, "SessionLocal", self.session)
            patcher.start()
            self.addCleanup(patcher.stop)
        # No calendar rows means there is no later local price to report.
        patcher = patch.object(p, "load_local_open_trade_dates", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)
        p.clear_caches()
        self.addCleanup(p.clear_caches)
        self.permissions = {"data:read"}
        app = FastAPI()
        app.include_router(api.router)
        def test_db():
            with self.session() as db:
                yield db
        app.dependency_overrides[api.get_db] = test_db
        app.dependency_overrides[get_current_user] = lambda: AuthContext(
            user=User(id=1, username="reader", role="viewer", password_hash="test"),
            permissions=self.permissions)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def add_strategy(self, key, config, *, enabled=True, state="challenger"):
        with self.session() as db:
            row = Strategy(strategy_key=key, version=1, name=key, enabled=enabled,
                           lifecycle_state=state, config_json=s.canonical_json(config),
                           config_hash=s.config_hash(config))
            db.add(row)
            db.commit()
            return row.id

    def add_run(self, sid, day, symbols, excess=None, *, status="completed", eval_status="completed"):
        with self.session() as db:
            strategy = db.get(Strategy, sid)
            rid = f"{sid}-{day}"
            db.add(Run(run_id=rid, strategy_id=sid, strategy_key=strategy.strategy_key,
                       strategy_name=strategy.name, strategy_version=1, target_trade_date=day,
                       config_json=strategy.config_json, config_hash=strategy.config_hash,
                       data_fingerprint=rid, status=status, started_at=datetime(2026, 12, 6),
                       selected_count=len(symbols)))
            for i, sym in enumerate(symbols):
                db.add(Candidate(run_id=rid, symbol=sym, name=sym, selected=True, eligible=True,
                                 rank=i+1, industry="银行" if i < 2 else "电力",
                                 total_mv=(i+1)*100_000, avg_amount_20=(i+1)*20_000,
                                 market_cap_bucket="small" if i == 0 else "mid"))
            db.add(Evaluation(run_id=rid, horizon=5, status=eval_status,
                              excess_return=excess, basket_return=0.01+excess if excess is not None else None,
                              benchmark_return=0.01))
            db.commit()

    def test_empty_and_http_boundaries(self):
        response = self.client.get("/api/automatic-selection/comparison")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(data["strategies"], [])
        self.assertEqual(data["common_window"]["common_dates_count"], 0)
        self.assertEqual(data["overlap"]["pairs"], [])
        for query in ("limit=0", "limit=251", "trade_date=2026-12-01"):
            self.assertEqual(self.client.get("/api/automatic-selection/comparison?"+query).status_code, 422)
        missing = self.client.get("/api/automatic-selection/comparison?trade_date=20261201")
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["message"], "指定交易日尚无已完成的多方案对比结果")
        self.permissions.clear()
        self.assertEqual(self.client.get("/api/automatic-selection/comparison").status_code, 403)

    def test_daily_regime_cap_reads_only_the_completed_model_rank_target_day(self):
        sid = self.add_strategy("model-rank-30", s.MODEL_RANK_STRATEGY_CONFIG)
        for day in ("20261204", "20261205"):
            self.add_run(sid, day, ["600001.SH"], eval_status="pending")
        with self.session() as db:
            db.add(MarketRegimeDaily(trade_date="20261204", stance="defense",
                                    regime_score=18.04, max_position_ratio=.3))
            db.commit()
        statements = []
        def capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)
        event.listen(self.engine, "before_cursor_execute", capture)
        self.addCleanup(event.remove, self.engine, "before_cursor_execute", capture)
        response = self.client.get(f"/api/automatic-selection/daily?strategy_id={sid}&trade_date=20261204")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertIn("regime_cap", data)
        self.assertEqual(data["regime_cap"], {
            "trade_date": "20261204", "stance": "defense", "stance_label": "防守",
            "regime_score": 18.0, "max_position_pct": 30,
            "summary": "大盘温度：防守（18 分） · 实证参考总仓位上限 30%",
            "evidence_note": (
                "2019–2026 样本外验证：模型前 30 配合 L1 动态仓位上限（90%/60%/30%），"
                "最大回撤由 -40.3% 降至 -18.5%（夏普 0.954 vs 0.891），代价是平均仓位约 56%、牛市急涨年份少赚。"
            ),
        })
        missing = self.client.get(f"/api/automatic-selection/daily?strategy_id={sid}&trade_date=20261205")
        self.assertEqual(missing.status_code, 200)
        self.assertIsNone(missing.json()["data"]["regime_cap"])
        # A missing target day must neither use the previous day's row nor create a default.
        with self.session() as db:
            self.assertEqual(db.scalars(select(MarketRegimeDaily.trade_date)).all(), ["20261204"])
        self.assertTrue(all(sql.lstrip().upper().startswith("SELECT") for sql in statements))

    def test_daily_unvalidated_strategies_never_show_regime_cap(self):
        with self.session() as db:
            db.add(MarketRegimeDaily(trade_date="20261204", stance="attack",
                                    regime_score=80, max_position_ratio=.9))
            db.commit()
        for key, config in (("forward-multifactor", s.DEFAULT_STRATEGY_CONFIG),
                            ("model-quality-30", s.MODEL_QUALITY_STRATEGY_CONFIG),
                            ("layered-swing-30", s.LAYERED_STRATEGY_CONFIG)):
            with self.subTest(strategy=key):
                sid = self.add_strategy(key, config)
                self.add_run(sid, "20261204", ["600001.SH"], eval_status="pending")
                response = self.client.get(f"/api/automatic-selection/daily?strategy_id={sid}")
                self.assertEqual(response.status_code, 200)
                self.assertIn("regime_cap", response.json()["data"])
                self.assertIsNone(response.json()["data"]["regime_cap"])

    def test_regime_cap_skips_empty_or_unfinished_runs_without_querying(self):
        data = self.client.get("/api/automatic-selection/daily").json()["data"]
        self.assertIn("regime_cap", data)
        self.assertIsNone(data["regime_cap"])
        sid = self.add_strategy("model-rank-30", s.MODEL_RANK_STRATEGY_CONFIG)
        self.add_run(sid, "20261204", [], status="running", eval_status="pending")
        data = self.client.get(f"/api/automatic-selection/daily?strategy_id={sid}").json()["data"]
        self.assertIsNone(data["regime_cap"])
        strategy = {"strategy_key": "model-rank-30"}
        completed = {"status": "completed", "target_trade_date": "20261204"}
        cases = [(None, completed), (strategy, None),
                 (strategy, {**completed, "target_trade_date": ""}),
                 *[(strategy, {**completed, "status": status}) for status in ("running", "failed", "blocked")],
                 *[({"strategy_key": key}, completed) for key in ("forward-multifactor", "model-quality-30", "layered-swing-30")]]
        with patch.object(p, "SessionLocal", side_effect=AssertionError("no regime query allowed")) as session:
            for strategy, detail in cases:
                self.assertIsNone(p._safe_regime_cap(strategy, detail))
            session.assert_not_called()

    def test_daily_regime_cap_read_failure_does_not_block_results(self):
        sid = self.add_strategy("model-rank-30", s.MODEL_RANK_STRATEGY_CONFIG)
        self.add_run(sid, "20261204", ["600001.SH"], eval_status="pending")
        MarketRegimeDaily.__table__.drop(self.engine)
        with self.assertLogs(p.logger, level="WARNING"):
            response = self.client.get(f"/api/automatic-selection/daily?strategy_id={sid}")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["data"]["regime_cap"])
        self.assertEqual(response.json()["data"]["picks"][0]["symbol"], "600001.SH")

    def test_new_challenger_does_not_erase_common_window_or_change_default(self):
        a = self.add_strategy("model-rank-30", s.MODEL_RANK_STRATEGY_CONFIG)
        b = self.add_strategy("forward-multifactor", s.DEFAULT_STRATEGY_CONFIG)
        c = self.add_strategy("model-quality-30", s.MODEL_RANK_STRATEGY_CONFIG)
        retired = self.add_strategy("retired-test", s.DEFAULT_STRATEGY_CONFIG, state="retired")
        self.add_strategy("disabled-test", s.DEFAULT_STRATEGY_CONFIG, enabled=False)
        for sid, values in ((a, [0.02, -0.01]), (b, [0.04, 0.01])):
            for day, value in zip(("20261120", "20261123"), values):
                self.add_run(sid, day, ["600001.SH", "600002.SH"], value)
        self.add_run(a, "20261204", ["600001.SH", "600002.SH", "600003.SH"], eval_status="pending")
        self.add_run(b, "20261204", ["600001.SH", "600004.SH"], eval_status="pending")
        self.add_run(c, "20261204", ["600001.SH"], 999.0, eval_status="pending")
        self.add_run(a, "20261205", ["600009.SH"], eval_status="pending")
        self.add_run(retired, "20261204", ["600001.SH"], 100.0)
        data = self.client.get("/api/automatic-selection/comparison").json()["data"]
        self.assertEqual(data["as_of_trade_date"], "20261204")
        strategies = {x["strategy_id"]: x for x in data["strategies"]}
        self.assertEqual(set(strategies), {a, b, c})
        self.assertTrue(strategies[a]["is_default_display"])
        self.assertEqual(strategies[a]["validation_status"], "validated")
        self.assertEqual(strategies[a]["rebalance_mode"], "periodic")
        self.assertEqual(strategies[a]["rebalance_every_days"], 10)
        self.assertEqual(strategies[b]["rebalance_mode"], "daily")
        self.assertIsNone(strategies[b]["rebalance_every_days"])
        for sid in (b, c):
            self.assertEqual(strategies[sid]["validation_status"], "unvalidated")
            self.assertEqual(strategies[sid]["validation_label"], "挑战者观察中（未验证）")
        profile = strategies[a]["portfolio_profile"]
        self.assertEqual(profile["pick_count"], 3)
        self.assertAlmostEqual(profile["max_industry_share"], 2/3)
        self.assertEqual(profile["median_total_mv_yi"], 20.0)
        self.assertEqual(profile["median_avg_amount_wan"], 4000.0)
        self.assertEqual(profile["cap_distribution"], {"small": 1, "mid": 2, "large": 0})
        self.assertEqual([x["horizon"] for x in strategies[a]["horizons"]], [5, 20, 60])
        common = data["common_window"]
        self.assertEqual(set(common["strategy_ids"]), {a, b})
        self.assertEqual(common["common_dates_count"], 2)
        self.assertEqual(common["standings"][0]["strategy_id"], b)
        self.assertAlmostEqual(common["standings"][0]["avg_excess_return"], 0.025)
        self.assertEqual([x["trade_date"] for x in common["series"]], ["20261120", "20261123"])
        self.assertEqual(len(data["overlap"]["pairs"]), 3)
        pair = next(x for x in data["overlap"]["pairs"] if {x["left_strategy_id"], x["right_strategy_id"]} == {a,b})
        self.assertEqual(pair["shared_symbols"], ["600001.SH"])
        self.assertEqual(pair["jaccard"], 0.25)
        self.assertEqual(p.strategy_comparison(limit=1)["common_window"]["common_dates_count"], 0)
        dated = p.strategy_comparison(trade_date="20261205")
        self.assertEqual(dated["overlap"]["pairs"], [])
        self.assertIsNone(next(x for x in dated["strategies"] if x["strategy_id"] == b)["portfolio_profile"])

    def test_quality_seed_is_idempotent_and_does_not_reenable(self):
        self.assertTrue(hasattr(repo, "ensure_model_quality_strategy"))
        first = repo.ensure_model_quality_strategy()
        self.assertEqual(repo.ensure_model_quality_strategy()["id"], first["id"])
        with self.session() as db:
            db.get(Strategy, first["id"]).enabled = False
            db.commit()
        self.assertFalse(repo.ensure_model_quality_strategy()["enabled"])

    def test_quality_risks_use_disclosure_date_latest_period_and_event_window(self):
        self.assertTrue(hasattr(service, "_load_model_quality_scores"))
        symbols = [f"60000{i}.SH" for i in range(1, 7)]
        with self.session() as db:
            for sym, day in zip(symbols[:3], ["20261104", "20261103", "20261205"]):
                db.add(StockEventSignal(symbol=sym, ann_date=day, event_type="investigation",
                    severity="critical", polarity="veto", title="风险", content_hash=sym))
            for sym, end, ann, debt, roe in [
                (symbols[3], "20260930", "20261030", 86, -1),
                (symbols[4], "20260930", "20261205", 90, -2),
                (symbols[5], "20260630", "20261204", 90, -2),
                (symbols[5], "20260930", "20261030", 40, 2),
            ]:
                db.add(StockFinancialPit(symbol=sym, end_date=end, ann_date=ann, debt_to_assets=debt, roe=roe))
            db.commit()
        ranks = {sym: 0.8 for sym in symbols}
        scores, excluded = service._load_model_quality_scores("20261204", symbols, ranks)
        self.assertEqual(excluded, {symbols[0], symbols[3]})
        self.assertEqual(set(scores), set(symbols)-excluded)
        self.assertEqual(len(ranks), 6)
        StockFinancialPit.__table__.drop(self.engine)
        scores, excluded = service._load_model_quality_scores("20261204", symbols, ranks)
        self.assertEqual(excluded, {symbols[0]})

    def test_exported_v2_inference_uses_latest_disclosed_financial_values(self):
        from backend.app.quant import tree_model
        from backend.app.shadow import rank_signal
        from tests.test_research_selection import _panel, _trend
        panel = _panel(_trend(130, [0, 0]))
        with self.session() as db:
            for symbol, roe, ann in [(panel.codes[0], 1, "20261030"),
                                     (panel.codes[1], 10, "20261030"),
                                     (panel.codes[0], 99, "20261205")]:
                db.add(StockFinancialPit(symbol=symbol, end_date="20260930", ann_date=ann, roe=roe))
            db.commit()
        tree = tree_model.flatten_tree({"split_feature": 0, "threshold": .75,
                    "default_left": True, "missing_type": "NaN", "decision_type": "<=",
                    "left_child": {"leaf_value": 0}, "right_child": {"leaf_value": 1}})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"model.json"
            path.write_text(json.dumps({"names": ["pit_roe"], "trees": [tree]}))
            with patch.object(rank_signal, "_live_panel", return_value=panel):
                result = service._infer_model_quality_ranks("20261204", path)
        self.assertEqual(result, {panel.codes[0]: .5, panel.codes[1]: 1.0})

    def test_exported_v2_limit_hits_split_distinguishes_limit_up_stocks(self):
        import numpy as np
        from backend.app.quant import tree_model
        from backend.app.shadow import rank_signal
        from tests.test_research_selection import _panel, _trend

        tree = tree_model.flatten_tree({"split_feature": 0, "threshold": .75,
                    "default_left": True, "missing_type": "NaN", "decision_type": "<=",
                    "left_child": {"leaf_value": 0}, "right_child": {"leaf_value": 1}})
        # Literal limits cover both sides of 2020-08-24, half-up cents and ST priority.
        cases = [
            ("600001.SH", 10.0, 11.0, 11.0, False),
            ("000001.SZ", 10.75, 11.83, 11.83, False),
            ("688001.SH", 10.0, 12.0, 12.0, False),
            ("689001.SH", 10.0, 12.0, 12.0, False),
            ("300001.SZ", 10.0, 11.0, 12.0, False),
            ("301001.SZ", 10.0, 11.0, 12.0, False),
            ("300001.SZ", 10.5, 11.03, 11.03, True),
        ]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"rank_model_v2.json"
            path.write_text(json.dumps({"names": ["limit_hits_20"], "trees": [tree]}), encoding="utf-8")
            for symbol, pre_close, old_limit, new_limit, was_st in cases:
                with self.subTest(symbol=symbol, was_st=was_st):
                    panel = _panel(_trend(21, [0.0, 0.0]), start="2020-08-03")
                    panel.codes = [symbol, "600009.SH"]
                    pre = panel.field("daily", "pre_close").astype(np.float32)
                    pre[:, 0] = pre_close
                    pre[:4, 0] = [np.nan, np.inf, 0, -1]
                    panel._arrays[("daily", "pre_close")] = pre
                    # A former ST stock is eligible today; its earlier limit was 5%.
                    panel.st[:-1, 0] = was_st
                    hit_row = -2 if was_st else -1
                    panel.field("daily", "close")[hit_row, 0] = new_limit
                    with patch.object(rank_signal, "_live_panel", return_value=panel):
                        result = service._infer_model_quality_ranks(panel.dates[-1], path)
                    self.assertEqual(result, {symbol: 1.0, panel.codes[1]: .5})
                    limits = panel.field("stk_limit", "up_limit")
                    self.assertEqual(limits.dtype, np.float32)
                    self.assertTrue(np.isnan(limits[:4, 0]).all())
                    self.assertAlmostEqual(float(limits[panel.dates.index("20200821"), 0]), old_limit, places=5)
                    self.assertAlmostEqual(float(limits[panel.dates.index("20200824"), 0]), new_limit, places=5)


class QualityScoringTests(unittest.TestCase):
    def test_quality_veto_missing_scores_and_coverage(self):
        self.assertTrue(hasattr(s, "MODEL_QUALITY_STRATEGY_CONFIG"))
        config = copy.deepcopy(s.MODEL_QUALITY_STRATEGY_CONFIG)
        config["quality"]["min_eligible_count"] = 1
        rows = [_row(f"60000{i}.SH", .8, pe_ttm=-1, pb=-1,
                     factor_values={"model_quality": 1-i/10}) for i in range(1,6)]
        rows[4]["factor_values"] = {}
        rows[4]["model_quality_excluded"] = True
        cs = s.build_candidates(rows, config, target_trade_date=TARGET_DATE)
        self.assertTrue(cs[0]["eligible"])
        self.assertEqual(cs[4]["exclusion_codes"], ["quality_risk_veto"])
        self.assertTrue(s.quality_gate(cs, config)["passed"])
        rows[3]["factor_values"] = {}
        cs = s.build_candidates(rows, config, target_trade_date=TARGET_DATE)
        self.assertIn("model_rank_missing", cs[3]["exclusion_codes"])
        self.assertFalse(s.quality_gate(cs, config)["passed"])
        view = p.method_view(config)
        self.assertEqual(view["dimensions"][0]["key"], "quality_model")
        self.assertIn("未验证", view["scoring"])
        for phrase in ("买入", "动手", "经过实证校准", "经过验证"):
            self.assertNotIn(phrase, json.dumps(view, ensure_ascii=False))
        concentrated = [_row(f"60000{i}.SH", None, industry="银行" if i <= 6 else "电力",
                             factor_values={"model_quality": 1-i/10}) for i in range(1,9)]
        candidates = s.build_candidates(concentrated, config, target_trade_date=TARGET_DATE)
        s.score_candidates(candidates, config)
        self.assertEqual([item["symbol"] for item in candidates if item["selected"]],
                         ["600001.SH", "600002.SH", "600003.SH", "600004.SH", "600007.SH", "600008.SH"])

    def test_quality_operation_is_observation_and_never_claims_historical_pass(self):
        run = {"config": s.MODEL_QUALITY_STRATEGY_CONFIG, "sync_summary": {"rebalance": {"due": True}}}
        picks = [{"symbol": "600001.SH", "name": "样本", "close_price": 10, "change_state": "added"}]
        view = p.operation_view(run, picks, [])
        self.assertIn("未验证", view["text"])
        self.assertIsNone(view["basket"])
        self.assertNotIn("回测里", view["text"])

    def test_existing_strategy_fingerprints_ignore_new_feature(self):
        expected = [
            ("8cd5c7faa5fa2c9699f36b4b5b519ca1c7bdc2b3fb4eecbd5145b4fb9c8d7420", "96f8e3d610734a7b665f08cb3ceb5e1d781545c86d24c6de158196ceffa1df14"),
            ("6f6d6790b5965c0669b3bdd3c6ea739d0676b76d8c949921ad113b45582a713b", "f076ff1cc48b24b92fe95abc87fdf173855f20fd0e8196d4ebef98fd7e7bd3dd"),
            ("0d21d5d40a6f1130f6151ac354ce5fda27b5307e1394884f1da6f5ed9b71597b", "6c32b0643cc6313588a0be852b6e661cce7b5f5fc77178b618f06263e139a627"),
        ]
        for raw, (hash_, fp) in zip((s.DEFAULT_STRATEGY_CONFIG,s.MODEL_RANK_STRATEGY_CONFIG,s.LAYERED_STRATEGY_CONFIG), expected):
            config = s.validate_config(raw)
            rows = _pool()
            for row in rows:
                row["factor_values"]["model_quality"] = .1
                row["model_quality_excluded"] = True
            cs = s.build_candidates(rows, config, target_trade_date=TARGET_DATE)
            self.assertEqual(s.config_hash(config), hash_)
            self.assertEqual(s.fingerprint_payload(cs, config, TARGET_DATE), fp)
