from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.core.database import Base
from backend.app.core.models import (DailyBar, Event, IndexDailyBar, RiskCheck, TradePlan,
                                     TradePlanItem, WatchlistItem)
from backend.app.data.repository import StockRepository

NOW = datetime(2026, 12, 15, 16, 30)


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session, patch("backend.app.data.system_mixin._now_shanghai", return_value=NOW):
        yield session
    engine.dispose()


def test_storage_clock_distinguishes_mysql_wall_clock_and_utc():
    from backend.app.data._helpers import db_timestamp
    stamp = datetime(2026, 12, 14, 14, 38, 32)
    assert db_timestamp(stamp, mysql=True) == "2026-12-14T14:38:32+08:00"
    assert db_timestamp(stamp, mysql=False).endswith("+00:00")
    assert db_timestamp(None, mysql=True) is None


def test_index_dates_are_independent_of_ingestion(db):
    db.add_all([
        DailyBar(symbol="000001.SH", trade_date="20261207", close=1, created_at=NOW, source="tushare"),
        IndexDailyBar(symbol="000001.SH", trade_date="20261215", close=2, created_at=NOW),
        DailyBar(symbol="399006.SZ", trade_date="20261208", close=3, created_at=NOW, source="tushare"),
    ])
    db.commit()
    market = StockRepository(db, 7)._dashboard_market()
    assert "实时" not in market["source"]
    assert [x["freshness"] for x in market["items"]] == ["current", "missing", "stale"]
    assert market["items"][0]["price"] == 2
    assert market["items"][2]["trade_date"] == "20261208"
    assert market["expected_date"] == "20261215"
    assert not db.dirty


def test_demo_and_historical_checks_do_not_clear_the_risk_panel(db):
    utc = NOW - timedelta(hours=8)
    db.add_all([
        RiskCheck(owner_user_id=7, risk_level="high", risk_type="x", finding="旧", created_at=utc-timedelta(hours=26)),
        RiskCheck(owner_user_id=7, risk_level="high", risk_type="x", finding="例", event_id="demo-l0-stop-loss-000001", created_at=utc),
        RiskCheck(owner_user_id=9, risk_level="high", risk_type="x", finding="别人的", created_at=utc),
        Event(owner_user_id=7, event_id="demo-l0-stop-loss-000001", level="L0", event_type="risk",
              source_type="rule_engine", title="样例", created_at=utc),
        WatchlistItem(owner_user_id=7, symbol="600000.SH", group_id=1),
        WatchlistItem(owner_user_id=7, symbol="600000.SH", group_id=2),
    ])
    db.commit()
    repo = StockRepository(db, 7)
    payload = repo.dashboard(7)
    assert payload["risk_summary"]["checked"] is False
    assert payload["risk_events"] == []
    assert [x["title"] for x in payload["risk_samples"]] == ["例"]
    assert payload["counts"]["watchlist"] == 1
    assert payload["counts"]["watchlist_records"] == 2
    db.add(RiskCheck(owner_user_id=7, risk_level="low", risk_type="x", finding="正常", created_at=utc))
    db.commit()
    result = repo.dashboard(7)
    assert result["risk_summary"]["checked"] and result["risk_summary"]["high"] == 0
    assert [event["title"] for event in result["risk_events"]] == ["正常"]


def test_plan_changes_and_pending_are_scoped_and_ignore_unchanged_rows(db):
    from backend.app.plans.reports import dashboard_plan
    for ref, owner, hour, price in [("a",7,8,12), ("b",7,12,13), ("c",8,13,18)]:
        db.add(TradePlan(plan_id=ref, owner_user_id=owner, plan_date="2026-12-15", source="premarket" if ref=="a" else "midday",
                         job_run_id=ref, status="superseded" if ref=="a" else "active", activated_at=NOW.replace(hour=hour)))
        for code, amount in [("000001.SZ",price), ("600000.SH",15)]:
            db.add(TradePlanItem(plan_id=ref, owner_user_id=owner, symbol=code, account_id=1, action="sell",
                                 trigger_type="limit", trigger_price=amount, quantity=100, valid_until="2026-12-15"))
    db.commit()
    result = dashboard_plan(db, 7, "2026-12-15")
    assert result["plan_id"] == "b"
    assert len(result["changes"]) == 1 and "13" in result["changes"][0]
    assert len(result["pending"]) == 2
    assert not db.dirty


def test_before_close_uses_the_previous_complete_open_session(db):
    from backend.app.core.models import MarketTradingCalendar
    db.add_all([
        MarketTradingCalendar(exchange="SSE", cal_date="20261214", is_open=False),
        IndexDailyBar(symbol="000001.SH", trade_date="20261211", close=8, created_at=NOW),
        IndexDailyBar(symbol="000001.SH", trade_date="20261215", close=9, created_at=NOW),
    ])
    db.commit()
    with patch("backend.app.data.system_mixin._now_shanghai", return_value=NOW.replace(hour=14)):
        market = StockRepository(db, 7)._dashboard_market()
    assert market["expected_date"] == "20261211"
    assert market["items"][0]["trade_date"] == "20261211"
