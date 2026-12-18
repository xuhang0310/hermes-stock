"""Exercise all three quote writers together without an external feed or a live account."""
from datetime import datetime
from unittest import TestCase
from unittest.mock import patch

from sqlalchemy import create_engine, select

from backend.app.core.models import StockLatestPrice
from backend.app.market import market_sync, stock_tools


class QuoteFreshnessTests(TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        self.addCleanup(self.engine.dispose)
        self.table = StockLatestPrice.__table__
        self.table.create(self.engine)
        for module in (stock_tools, market_sync):
            self.enterContext(patch.object(module, "engine", self.engine))
        self.now = datetime(2026, 12, 17, 12, 10, 27)
        self.enterContext(patch.object(stock_tools, "_sh_now", side_effect=lambda: self.now))
        self.enterContext(patch.object(stock_tools, "_is_trading_day", return_value=True))
        self.enterContext(patch.object(stock_tools, "_stock_basic_item", return_value={}))
        self.enterContext(patch.object(stock_tools, "_etf_basic_item", return_value={}))
        self.symbol = "600000.SH"
        self.prev = dict(ts_code=self.symbol, trade_date="20261216", close=10.0, pre_close=9.5, pct_chg=5.26)
        self.enterContext(patch.object(stock_tools, "get_tushare_daily", return_value={"bars": [self.prev]}))
        self.saved = datetime(2026, 12, 17, 11, 30, 10)
        self.seed(self.symbol, "tushare.rt_k")

    def seed(self, symbol, source):
        with self.engine.begin() as conn:
            conn.execute(self.table.insert(), dict(symbol=symbol, name="样本", price=10.5, pre_close=10.0,
                         pct_chg=5.0, trade_date="20261217", source=source, fetched_at=self.saved))

    def read(self, symbol=None):
        with self.engine.connect() as conn:
            return conn.execute(select(self.table).where(self.table.c.symbol == (symbol or self.symbol))).mappings().one()

    def tick(self, time, price, symbol=None):
        raw = dict(ts_code=symbol or self.symbol, name="样本", trade_time=time, close=price, pre_close=10.0)
        with patch.object(stock_tools, "_tushare_request", return_value={"rows": [raw]}):
            return stock_tools.get_realtime_quotes([raw["ts_code"]])

    def test_midday_keeps_the_morning_close_for_both_the_caller_and_cache(self):
        before = self.read()
        result = stock_tools.get_latest_price(self.symbol)
        self.assertEqual((result["price"], result["trade_date"]), (10.5, "20261217"))
        self.assertEqual(self.read(), before)
        self.assertEqual(result["fetched_at"], "2026-12-17T11:30:10")

    def test_daily_backfill_cannot_revert_quote_even_after_market_reopens(self):
        before = self.read()
        self.now = datetime(2026, 12, 17, 13, 1)
        result = stock_tools.get_latest_price(self.symbol)
        self.assertEqual(result["price"], 10.5)
        market_sync._upsert_latest_prices([self.prev], {self.symbol: "过时名称"})
        self.assertEqual(self.read(), before)

    def test_intraday_write_during_single_quote_request_wins_for_both_readers(self):
        self.now = datetime(2026, 12, 17, 13, 6, 20)
        with self.engine.begin() as conn:
            conn.execute(self.table.delete())

        def delayed_daily(*args, **kwargs):
            self.tick("2026-12-17 13:06:18", 10.8)
            return {"bars": [self.prev]}

        with patch.object(stock_tools, "get_tushare_daily", side_effect=delayed_daily):
            returned = stock_tools.get_latest_price(self.symbol)
        self.assertTrue(returned["from_cache"])
        self.assertAlmostEqual(returned["price"], 10.8, places=4)
        self.assertAlmostEqual(self.read()["price"], 10.8, places=4)
        self.assertEqual(self.read()["source"], "tushare.rt_k")

    def test_realtime_batch_drops_an_older_day_instead_of_returning_it_to_holdings(self):
        before = self.read()
        result = self.tick("2026-12-16 15:00:00", 9.9)
        self.assertEqual(result.get("quotes", {}), {})
        self.assertIn(self.symbol, result["missing_symbols"])
        self.assertEqual(self.read(), before)

    def test_morning_packets_cannot_replace_an_afternoon_tick(self):
        self.now = datetime(2026, 12, 17, 13, 0, 19)
        first = self.tick("2026-12-17 13:00:17", 10.8)
        self.assertEqual(first["quotes"][self.symbol]["price"], 10.8)
        self.assertEqual(self.read()["price"], 10.8)
        self.now = datetime(2026, 12, 17, 13, 1, 22)
        delayed = self.tick("2026-12-17 11:30:00", 10.5)
        self.assertNotIn(self.symbol, delayed.get("quotes", {}))
        self.assertEqual(self.read()["price"], 10.8)

    def test_etf_daily_fallback_does_not_overwrite_same_day_live_price(self):
        etf = "510300.SH"
        self.seed(etf, "tushare.rt_etf_k")
        before = self.read(etf)
        # 确实返回相同 ETF、相同交易日的盘中日线，不能因代码不同而误判测试通过。
        fallback = dict(self.prev, ts_code=etf, trade_date="20261217")
        with (patch.object(stock_tools, "_tushare_request", return_value={"rows": []}),
              patch.object(stock_tools, "get_tushare_daily", return_value={"bars": [fallback]})):
            result = stock_tools.get_realtime_quotes([etf])
        self.assertNotIn(etf, result.get("quotes", {}))
        self.assertEqual(self.read(etf), before)

    def test_late_packet_in_the_same_session_is_not_a_new_tick(self):
        self.now = datetime(2026, 12, 17, 13, 6, 20)
        self.tick("2026-12-17 13:06:18", 10.8)
        before = self.read()
        self.now = datetime(2026, 12, 17, 13, 7, 20)
        late = self.tick("2026-12-17 13:05:00", 10.6)
        self.assertEqual(late["quotes"], {})
        self.assertEqual(late["missing_symbols"], [self.symbol])
        self.assertEqual(self.read(), before)
        self.assertIn(self.symbol, self.tick("2026-12-17 13:07:19", 10.9)["quotes"])

    def test_invalid_batch_prices_or_times_are_not_returned_to_the_caller(self):
        before = self.read()
        for stamp, price in [("2026-12-17 11:30:00", float("inf")), ("bad-timestamp", 10.4), ("", 10.4),
                             ("2026-12-17 09:50:00", 10.3)]:
            with self.subTest(stamp=stamp):
                self.assertEqual(self.tick(stamp, price)["quotes"], {})
                self.assertEqual(self.read(), before)

    def test_etf_snapshot_without_tick_field_still_uses_supported_feed(self):
        etf = "510300.SH"
        result = self.tick("", 4.123, etf)
        self.assertEqual(result["quotes"][etf]["source"], "tushare.rt_etf_k")
        self.assertAlmostEqual(self.read(etf)["price"], 4.123, places=4)

    def test_reopening_keeps_verified_price_but_does_not_call_it_live(self):
        self.assertFalse(stock_tools.get_latest_price(self.symbol)["stale"])
        self.now = datetime(2026, 12, 17, 13, 0, 2)
        price = stock_tools.get_latest_price(self.symbol)
        self.assertTrue(price["stale"])
        self.assertTrue(price["intraday_unavailable"])
        self.assertIn("11:30", price["freshness_note"])
        self.assertEqual(price["price"], 10.5)

    def test_last_trade_shortly_before_the_break_can_arrive_in_the_noon_refresh(self):
        self.now = datetime(2026, 12, 17, 11, 30, 10)
        with self.engine.begin() as conn:
            conn.execute(self.table.update().values(fetched_at=datetime(2026, 12, 17, 11, 29, 10)))
        result = self.tick("2026-12-17 11:29:59", 10.7)
        self.assertEqual(result["quotes"][self.symbol]["price"], 10.7)
        self.assertEqual(self.read()["price"], 10.7)

    def test_official_close_and_next_trading_day_can_replace_intraday_data(self):
        self.now = datetime(2026, 12, 17, 17, 31)
        close = dict(self.prev, trade_date="20261217", close=10.9, pre_close=10.0)
        with patch.object(market_sync, "datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now
            market_sync._upsert_latest_prices([close], {})
        self.assertEqual(self.read()["price"], 10.9)
        self.assertEqual(self.read()["source"], "tushare")
        self.now = datetime(2026, 12, 18, 9, 30, 6)
        self.tick("2026-12-18 09:30:00", 11.0)
        row = self.read()
        self.assertEqual((row["price"], row["trade_date"], row["source"]), (11.0, "20261218", "tushare.rt_k"))
