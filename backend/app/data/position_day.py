"""账户当日盈亏。按北京时间归集成交，现金转入、持仓校正与交易分开。"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from typing import NamedTuple
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from backend.app.core.models import DailyBar, PositionHoldingSnapshot, PositionTrade, StockLatestPrice

BEIJING = ZoneInfo("Asia/Shanghai")


class DayResult(NamedTuple):
    value: float | None
    estimated: bool
    base: float | None = None


def execution_utc(trade: PositionTrade, *, mysql: bool) -> datetime | None:
    """新回报显式保存 UTC。旧 MySQL 的 NOW() 为北京墙钟，SQLite 测试库为 UTC。"""
    if trade.executed_at is not None:
        return trade.executed_at
    if trade.created_at is None:
        return None
    return trade.created_at - timedelta(hours=8) if mysql else trade.created_at


def _calculate(snap: PositionHoldingSnapshot, trades: list[PositionTrade],
               price: float | None, previous: float | None, current_quote: bool) -> DayResult:
    end = float(snap.position_quantity or 0) if snap.status == "open" else 0.0
    if not end and not trades:
        return DayResult(None, False)
    bought = sold = cash_flow = buy_cost = 0.0
    estimated = not current_quote or snap.source_type in {"screenshot_sync", "screenshot_import", "ai_ocr"}
    for trade in trades:
        qty = float(trade.quantity or 0)
        if not trade.price or qty <= 0:
            return DayResult(None, True)
        if trade.action in {"buy", "add"}:
            bought += qty
            cash_flow -= qty * trade.price
            buy_cost += qty * trade.price + (trade.fees or 0)
        elif trade.action in {"sell", "reduce", "close"}:
            sold += qty
            cash_flow += qty * trade.price
        else:
            return DayResult(None, True)
        cash_flow -= trade.fees or 0
        estimated |= trade.fees is None or trade.executed_at is None or trade.price_estimated is True
    opening = end - bought + sold
    if opening < 0 or (end and not price) or (opening and not previous):
        if not trades and snap.day_pnl is not None:
            return DayResult(float(snap.day_pnl), True)
        return DayResult(None, True)
    if (snap.today_buy_quantity or 0) > bought or (snap.today_sell_quantity or 0) > sold:
        estimated = True
    opening_value = opening * (previous or 0)
    return DayResult(round(end * (price or 0) - opening_value + cash_flow, 4), estimated,
                     round(opening_value + buy_cost, 4))


def day_results(db: Session, snapshots: list[PositionHoldingSnapshot], *,
                quotes: dict | None = None, now: datetime | None = None) -> dict[int, DayResult]:
    """一次处理一批最新快照。实时同步、持仓行与账户汇总共用，不依赖现金余额变化。"""
    if not snapshots:
        return {}
    day = (now or datetime.now(BEIJING)).date()
    compact = day.strftime("%Y%m%d")
    local_start = datetime.combine(day, time.min)
    start = local_start.replace(tzinfo=BEIJING).astimezone(timezone.utc).replace(tzinfo=None)
    legacy_start = local_start if db.get_bind().dialect.name == "mysql" else start
    one = timedelta(days=1)
    keys = {(s.owner_user_id, s.account_id, s.symbol) for s in snapshots}
    owners = {owner for owner, _, _ in keys}
    owner_clause = PositionTrade.owner_user_id.in_(owners - {None})
    if None in owners:
        owner_clause = or_(owner_clause, PositionTrade.owner_user_id.is_(None))
    grouped = defaultdict(list)
    for row in db.scalars(select(PositionTrade).where(
        owner_clause, PositionTrade.source_type != "screenshot_import",
        or_(and_(PositionTrade.executed_at >= start, PositionTrade.executed_at < start + one),
            and_(PositionTrade.executed_at.is_(None), PositionTrade.created_at >= legacy_start,
                 PositionTrade.created_at < legacy_start + one)),
    )):
        key = (row.owner_user_id, row.account_id, row.symbol)
        if key in keys:
            grouped[key].append(row)
    symbols = {s.symbol for s in snapshots if s.status == "open"} | {k[2] for k in grouped}
    prices = {k: (v.get("price"), v.get("pre_close")) for k, v in (quotes or {}).items()
              if k in symbols and v.get("trade_date") == compact and v.get("price") and v.get("pre_close")}
    missing = symbols - prices.keys()
    if missing:
        for row in db.scalars(select(StockLatestPrice).where(
            StockLatestPrice.symbol.in_(missing), StockLatestPrice.trade_date == compact
        )):
            if row.price and row.pre_close:
                prices[row.symbol] = (row.price, row.pre_close)
    missing = symbols - prices.keys()
    if missing:
        for row in db.scalars(select(DailyBar).where(
            DailyBar.symbol.in_(missing), DailyBar.trade_date == compact
        )):
            prices[row.symbol] = (row.close, row.pre_close)
    result = {}
    for s in snapshots:
        trades = grouped.get((s.owner_user_id, s.account_id, s.symbol), [])
        last, previous = prices.get(s.symbol, (s.latest_price, None))
        result[s.id] = _calculate(s, trades, last, previous, s.symbol in prices)
    return result
