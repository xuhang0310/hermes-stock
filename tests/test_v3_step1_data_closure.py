"""V3 P0 regression tests: SQLite fixtures only; no MySQL or live TuShare."""
from __future__ import annotations

import csv
import gzip
import tempfile
import unittest
from contextlib import ExitStack, nullcontext
from datetime import date
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from backend.app.core.models import (
    MarketTradingCalendar, StockEventSignal, StockFinancialPit,
    StockModelSignal, TushareFactorValue,
)
from backend.app.market import financial_pit_sync as pit
from backend.app.market import market_sync as market
from backend.app.quant import automatic_selection_presentation as presentation
from backend.app.quant import automatic_selection_scoring as scoring
from backend.app.quant import automatic_selection_service as service
from backend.app.shadow import rank_signal


class FrozenDate(date):
    current = date(2026, 12, 4)

    @classmethod
    def today(cls):
        return cls.current


class DataClosureTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        self.addCleanup(self.engine.dispose)
        for model in (MarketTradingCalendar, StockEventSignal, StockFinancialPit,
                      StockModelSignal, TushareFactorValue):
            model.__table__.create(self.engine)
        self.session = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.stack = self.enterContext(ExitStack())
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for module in (market, pit, service):
            self.stack.enter_context(patch.object(module, "SessionLocal", self.session))
        self.stack.enter_context(patch.dict("os.environ", {
            "STOCK_SIGNAL_ARCHIVE_DIR": str(self.directory / "archive"),
        }))
        self.stack.enter_context(patch.object(service, "_infer_model_quality_ranks", return_value={}))

    def _sync_market(self, *, today=date(2026, 12, 4), ceiling=None, missing=None):
        FrozenDate.current = today
        self.stack.enter_context(patch.object(market, "date", FrozenDate))
        self.stack.enter_context(patch.object(market.time, "sleep"))
        # Calendar fixture is deliberately explicit about closed dates. Production must not infer them.
        rows = [dict(exchange="SSE", cal_date=day, is_open=opened) for day, opened in (
            ("20261127", 1), ("20261128", 0), ("20261129", 0), ("20261130", 1),
            ("20261201", 1), ("20261202", 1), ("20261203", 1), ("20261204", 1),
            ("20261205", 0), ("20261206", 0), ("20261207", 1),
        ) if day != missing]
        calendar = self.stack.enter_context(patch.object(market, "get_trade_cal", return_value={"rows": rows}))

        def persist_calendar(items):
            with self.session() as db:
                for row in items:
                    db.merge(MarketTradingCalendar(exchange="SSE", cal_date=row["cal_date"],
                              is_open=bool(row["is_open"]), source="tushare"))
                db.commit()
            return len(items)

        self.stack.enter_context(patch.object(market, "_upsert_trading_calendar", side_effect=persist_calendar))
        self.stack.enter_context(patch.object(market, "_stock_catalog_rows", return_value=[
            {"ts_code": "600001.SH", "list_status": "L"},
        ]))
        self.stack.enter_context(patch.object(market, "_selection_minimum_counts", return_value={
            "bar": 1, "history": 1, "basic": 1,
        }))
        for name in ("_bar_date_counts", "_adj_factor_date_counts"):
            self.stack.enter_context(patch.object(market, name, return_value={}))
        for name in ("_upsert_instruments", "_upsert_daily_bars", "_upsert_adj_factors",
                     "_upsert_daily_basic", "_upsert_latest_prices"):
            self.stack.enter_context(patch.object(market, name, return_value=1))
        self.stack.enter_context(patch.object(market, "sync_held_and_watched_etfs", return_value={
            "symbols": 0, "bars_upserted": 0, "adj_upserted": 0,
        }))
        calls = []

        def request(api, params, fields):
            calls.append((api, params["trade_date"]))
            return {"rows": [{"ts_code": "600001.SH", "trade_date": params["trade_date"], "adj_factor": 1}]}

        self.stack.enter_context(patch.object(market, "_tushare_request", side_effect=request))
        result = market.sync_market(days=5, target_ceiling=ceiling)
        return result, calls, calendar.call_args.kwargs

    def test_friday_sync_preserves_weekend_and_future_calendar_without_future_prices(self):
        result, calls, calendar_request = self._sync_market()
        self.assertTrue(result["ready"], result)
        self.assertEqual(calendar_request["end_date"], "20270118")
        self.assertEqual(result["calendar_rows_upserted"], 11)
        self.assertEqual({api for api, _ in calls}, {"daily", "daily_basic", "adj_factor"})
        self.assertEqual(max(day for _, day in calls), "20261204")
        with self.session() as db:
            self.assertTrue(db.scalar(select(MarketTradingCalendar.is_open).where(
                MarketTradingCalendar.cal_date == "20261207")))
            self.assertIsNone(db.scalar(select(MarketTradingCalendar).where(
                MarketTradingCalendar.cal_date == "20270101")))
        for day in (date(2026, 12, 5), date(2026, 12, 6)):
            FrozenDate.current = day
            self.assertEqual(market.load_local_open_trade_dates(start_exclusive="20261204"), [])
            view = presentation._compute_since_selection("20261204", ["600001.SH"], ["600001.SH"])
            self.assertEqual(view["status"], "waiting")
            self.assertEqual(view["trading_days"], 0)

    def test_caller_ceiling_still_limits_all_price_channels(self):
        result, calls, _ = self._sync_market(ceiling="20261203")
        self.assertEqual(result["latest_trade_date"], "20261203")
        self.assertEqual(max(day for _, day in calls), "20261203")

    def test_future_caller_ceiling_cannot_fetch_future_prices(self):
        result, calls, _ = self._sync_market(ceiling="20991231")
        self.assertEqual(result["latest_trade_date"], "20261204")
        self.assertEqual(max(day for _, day in calls), "20261204")

    def test_real_internal_calendar_gap_still_raises(self):
        self._sync_market(missing="20261205")
        FrozenDate.current = date(2026, 12, 6)
        with self.assertRaisesRegex(RuntimeError, "交易日历不连续"):
            market.load_local_open_trade_dates(start_exclusive="20261204")

    def _factor(self, db, symbol, name, value, day="20261204"):
        db.add(TushareFactorValue(symbol=symbol, factor_name=name, factor_value=value, trade_date=day))

    def test_factor_units_are_fixed_and_rank_factors_do_not_impersonate_financial_metrics(self):
        with self.session() as db:
            for sym, roe, debt in (("600001.SH", 2.1, 1.6), ("600002.SH", .001, .005)):
                self._factor(db, sym, "roe_ttm", roe)
                self._factor(db, sym, "debt_asset_ratio", debt)
            for name in ("delta_roe", "gpm_q", "sa", "yoy_ocf"):
                self._factor(db, "600001.SH", name, .65)
            self._factor(db, "600001.SH", "yoy_revenue", .2)
            self._factor(db, "600001.SH", "yoy_net_profit", -.1)
            db.commit()
            rows = pit.load_pit_financials(db, as_of_date="20261204")
        self.assertAlmostEqual(rows["600001.SH"]["roe"], 210)
        self.assertAlmostEqual(rows["600001.SH"]["debt_to_assets"], 160)
        self.assertAlmostEqual(rows["600002.SH"]["roe"], .1)
        self.assertAlmostEqual(rows["600002.SH"]["debt_to_assets"], .5)
        self.assertEqual(rows["600001.SH"]["delta_roe"], .65)
        for name in ("profit_yoy_accel", "grossprofit_margin", "tr_yoy_accel", "ocf_yoy"):
            self.assertIsNone(rows["600001.SH"][name])
        self.assertEqual(rows["600001.SH"]["tr_yoy"], 20)
        self.assertEqual(rows["600001.SH"]["netprofit_yoy"], -10)

    def _quarter_sync_setup(self):
        # State is durable across calls but all test files live in the temporary directory.
        self.stack.enter_context(patch.object(pit, "_SYNC_STATE_PATH", self.directory / "pit_state.json", create=True))
        self.stack.enter_context(patch.object(pit.time, "sleep"))
        calls = []

        def request(api, params, fields):
            calls.append(params["period"])
            return {"rows": [{"ts_code": "600001.SH", "end_date": params["period"],
                              "ann_date": params["period"], "roe": -1, "debt_to_assets": 90}]}

        self.stack.enter_context(patch.object(pit, "_tushare_request", side_effect=request))
        return calls

    def test_aux_sync_fills_empty_quarter_table_even_if_daily_factor_sync_fails(self):
        calls = self._quarter_sync_setup()
        self.stack.enter_context(patch("backend.app.market.index_sync.sync_benchmark_indices", return_value={}))
        self.stack.enter_context(patch("backend.app.market.event_signal_sync.sync_market_event_signals", return_value={}))
        self.stack.enter_context(patch.object(pit, "sync_financial_pit_for_date", side_effect=RuntimeError("daily unavailable")))
        result = service._sync_layered_aux_channels("20261204")
        self.assertIn("financial_pit_quarters", result)
        self.assertTrue(result["financial_pit_quarters"]["ready"])
        self.assertEqual(calls, ["20250630", "20250930", "20251231", "20260331", "20260630", "20260930"])
        service._sync_layered_aux_channels("20261204")
        self.assertEqual(len(calls), 6)
        with self.session() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(StockFinancialPit)), 6)

    def test_quarter_sync_refreshes_after_seven_days_in_reporting_season(self):
        calls = self._quarter_sync_setup()
        self.assertTrue(callable(getattr(pit, "ensure_financial_pit_ready", None)))
        pit.ensure_financial_pit_ready("20260410")
        pit.ensure_financial_pit_ready("20260416")
        self.assertEqual(len(calls), 6)
        pit.ensure_financial_pit_ready("20260417")
        self.assertEqual(len(calls), 12)
        # Updating existing quarterly rows is also a successful sync; created_at cannot track this.
        pit.ensure_financial_pit_ready("20260418")
        self.assertEqual(len(calls), 12)

    def test_failed_or_empty_quarter_pull_is_retryable(self):
        calls = self._quarter_sync_setup()
        self.assertTrue(callable(getattr(pit, "ensure_financial_pit_ready", None)))
        for response in ({"error": "offline failure"}, {"rows": []}):
            with patch.object(pit, "_tushare_request", return_value=response), self.assertLogs(pit.logger, level="WARNING"):
                result = pit.ensure_financial_pit_ready("20261204")
            self.assertFalse(result["ready"])
        self.assertTrue(pit.ensure_financial_pit_ready("20261204")["ready"])
        self.assertEqual(len(calls), 6)

    def test_quarter_sync_refreshes_once_after_disclosure_deadline_outside_season(self):
        calls = self._quarter_sync_setup()
        pit.ensure_financial_pit_ready("20260429")
        pit.ensure_financial_pit_ready("20260506")
        self.assertEqual(len(calls), 12)
        pit.ensure_financial_pit_ready("20260606")
        self.assertEqual(len(calls), 12)

    def test_existing_rows_without_checkpoint_and_corrupt_checkpoint_are_refreshed(self):
        calls = self._quarter_sync_setup()
        with self.session() as db:
            db.add(StockFinancialPit(symbol="600001.SH", end_date="20250930", ann_date="20251030"))
            db.commit()
        pit.ensure_financial_pit_ready("20261204")
        self.assertEqual(len(calls), 6)
        (self.directory / "pit_state.json").write_text("broken", encoding="utf-8")
        pit.ensure_financial_pit_ready("20261204")
        self.assertEqual(len(calls), 12)

    def test_quality_prefers_disclosed_quarters_and_falls_back_per_missing_symbol(self):
        symbols = [f"60000{i}.SH" for i in range(1, 8)]
        with self.session() as db:
            for sym, end, ann, debt, roe in (
                (symbols[0], "20260930", "20261030", 86, -1),
                (symbols[1], "20260930", "20261030", 40, 2),
                (symbols[1], "20260630", "20261204", 90, -1),
                (symbols[2], "20260930", "20261205", 90, -1),
                (symbols[3], "20260930", "20261030", None, None),
            ):
                db.add(StockFinancialPit(symbol=sym, end_date=end, ann_date=ann, debt_to_assets=debt, roe=roe))
            for sym in symbols:
                self._factor(db, sym, "debt_asset_ratio", .9, "20261202")
                self._factor(db, sym, "roe_ttm", -.01, "20261202")
            # Latest per stock/factor, not the global latest factor date. Future evidence is invisible.
            self._factor(db, symbols[4], "roe_ttm", .1, "20261203")
            self._factor(db, symbols[5], "roe_ttm", .1, "20261205")
            self._factor(db, symbols[6], "debt_asset_ratio", .85, "20261204")
            db.commit()
        scores, excluded = service._load_model_quality_scores("20261204", symbols, dict.fromkeys(symbols, .8))
        self.assertEqual(excluded, {symbols[0], symbols[2], symbols[5]})
        self.assertEqual(set(scores), set(symbols) - excluded)

    def test_empty_financial_sources_warn_and_are_explicit_in_diagnostics(self):
        diagnostics = {}
        with self.assertLogs(service.logger, level="WARNING") as logged:
            scores, excluded = service._load_model_quality_scores(
                "20261204", ["600001.SH"], {"600001.SH": .8}, diagnostics=diagnostics,
            )
        self.assertFalse(diagnostics["available"])
        self.assertEqual(diagnostics["status"], "unavailable")
        self.assertTrue(any("财报源不可用" in line for line in logged.output))
        self.assertEqual(scores, {"600001.SH": .8})
        self.assertEqual(excluded, set())

    def test_future_and_unrelated_financial_evidence_cannot_mark_source_available(self):
        with self.session() as db:
            db.add(StockFinancialPit(symbol="600001.SH", end_date="20260930", ann_date="20261205",
                                    roe=-1, debt_to_assets=90))
            self._factor(db, "600001.SH", "roe_ttm", -.1, "20261205")
            self._factor(db, "600001.SH", "debt_asset_ratio", .9, "20261205")
            self._factor(db, "600001.SH", "delta_roe", .5)
            db.commit()
        diagnostics = {}
        with self.assertLogs(service.logger, level="WARNING"):
            service._load_model_quality_scores("20261204", ["600001.SH"], {"600001.SH": .8}, diagnostics=diagnostics)
        self.assertFalse(diagnostics["available"])
        self.assertEqual(diagnostics["quarter_rows"], 0)
        self.assertEqual(diagnostics["factor_rows"], 0)

    def test_factor_source_failure_does_not_disable_quarterly_risk_veto(self):
        with self.session() as db:
            db.add(StockFinancialPit(symbol="600001.SH", end_date="20260930", ann_date="20261030",
                                    roe=-1, debt_to_assets=90))
            db.commit()
        TushareFactorValue.__table__.drop(self.engine)
        diagnostics = {}
        with self.assertLogs(service.logger, level="WARNING"):
            scores, excluded = service._load_model_quality_scores("20261204", ["600001.SH", "600002.SH"],
                {"600001.SH": .8, "600002.SH": .7}, diagnostics=diagnostics)
        self.assertEqual(excluded, {"600001.SH"})
        self.assertEqual(scores, {"600002.SH": .7})
        self.assertEqual(diagnostics["status"], "partial")
        self.assertIn("factor_error", diagnostics)

    def test_selection_cycle_passes_financial_diagnostics_to_persisted_input_summary(self):
        repo = service.repository
        for name in ("ensure_default_strategy", "ensure_model_rank_strategy", "ensure_layered_strategy",
                     "ensure_model_quality_strategy", "ensure_midlarge_quality_strategy"):
            self.stack.enter_context(patch.object(repo, name))
        strategy = {"config": scoring.MODEL_QUALITY_STRATEGY_CONFIG}
        self.stack.enter_context(patch.object(repo, "active_strategy_models", return_value=[strategy]))
        self.stack.enter_context(patch.object(repo, "strategy_to_dict", side_effect=lambda row: row))
        self.stack.enter_context(patch.object(repo, "latest_stock_snapshots", return_value=[{"symbol": "600001.SH"}]))
        replacements = {
            "_selection_lock": nullcontext(), "update_due_evaluations": {},
            "local_selection_cache_status": {"ready": True, "expected_trade_date": "20261204"},
            "_completed_ingestion_evidence": {}, "_collect_factor_requirements": ([], []),
            "_load_target_factor_values": {}, "_load_model_ranks": {"600001.SH": .8},
            "load_candidate_input_rows": [{"symbol": "600001.SH"}],
        }
        for name, value in replacements.items():
            self.stack.enter_context(patch.object(service, name, return_value=value))
        run = self.stack.enter_context(patch.object(service, "run_strategies_from_rows", return_value={"runs": []}))
        with self.assertLogs(service.logger, level="WARNING"):
            result = service.run_automatic_selection_cycle()
        summary = run.call_args.kwargs["sync_summary"]
        self.assertEqual(summary["financial_sources"]["status"], "unavailable")
        self.assertEqual(result["market_sync"]["financial_sources"], summary["financial_sources"])

    def _seed_signals(self):
        with self.session() as db:
            db.add_all([
                StockModelSignal(trade_date="20261103", symbol="600001.SH", model_rank=.25, buy_k=None),
                StockModelSignal(trade_date="20261103", symbol="600002.SH", model_rank=.8, buy_k=1.5),
                StockModelSignal(trade_date="20261104", symbol="600001.SH", model_rank=.5, buy_k=0),
            ])
            db.commit()

    def test_signals_are_archived_before_delete_with_nulls_and_cutoff_preserved(self):
        self._seed_signals()
        archive = self.directory / "archive" / "model_signals_20261103.tsv.gz"
        with self.session() as db:
            original_execute = db.execute

            def execute(stmt, *args, **kwargs):
                if getattr(stmt, "is_delete", False):
                    self.assertTrue(archive.is_file(), "archive must exist before cleanup")
                return original_execute(stmt, *args, **kwargs)

            with patch.object(db, "execute", side_effect=execute):
                rank_signal.save_signals(db, "20261204", rank_signal.LiveSignals({"600001.SH": .9}, {"600001.SH": None}))
            db.commit()
            self.assertEqual(db.scalars(select(StockModelSignal.trade_date).order_by(StockModelSignal.trade_date)).all(),
                             ["20261104", "20261204"])
        with gzip.open(archive, "rt", encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream, delimiter="\t"))
        self.assertEqual([row["symbol"] for row in rows], ["600001.SH", "600002.SH"])
        self.assertEqual(rows[0]["buy_k"], "")
        self.assertEqual(float(rows[1]["buy_k"]), 1.5)
        self.assertEqual(float(rows[0]["model_rank"]), .25)
        self.assertFalse((archive.parent / "model_signals_20261104.tsv.gz").exists())

    def test_existing_archive_is_not_overwritten(self):
        self._seed_signals()
        archive = self.directory / "archive" / "model_signals_20261103.tsv.gz"
        archive.parent.mkdir()
        archive.write_bytes(b"existing immutable archive")
        with self.session() as db:
            rank_signal.save_signals(db, "20261204", rank_signal.LiveSignals({"600001.SH": .9}, {}))
            db.commit()
        self.assertEqual(archive.read_bytes(), b"existing immutable archive")

    def test_archive_failure_does_not_abort_signal_transaction(self):
        self._seed_signals()
        (self.directory / "archive").write_text("not a directory", encoding="utf-8")
        with self.assertLogs(rank_signal.logger, level="WARNING"):
            with self.session() as db:
                rank_signal.save_signals(db, "20261204", rank_signal.LiveSignals({"600001.SH": .9}, {}))
                db.commit()
        with self.session() as db:
            self.assertEqual(db.scalars(select(StockModelSignal.trade_date).order_by(StockModelSignal.trade_date)).all(),
                             ["20261104", "20261204"])

    def test_archive_publish_failure_leaves_no_partial_final_file(self):
        self._seed_signals()
        with patch.object(rank_signal.os, "link", side_effect=OSError("disk failure")), self.assertLogs(rank_signal.logger, level="WARNING"):
            with self.session() as db:
                rank_signal.save_signals(db, "20261204", rank_signal.LiveSignals({"600001.SH": .9}, {}))
                db.commit()
        self.assertEqual(list((self.directory / "archive").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
