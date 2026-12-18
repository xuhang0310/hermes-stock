"""三个最新价入口共用一个原子写入条件。行情时间均为北京时间。"""
from datetime import datetime, time, timedelta
from math import isfinite

from sqlalchemy import and_, case, or_, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from backend.app.core.models import StockLatestPrice

_TABLE = StockLatestPrice.__table__
LIVE_SOURCES = ("tushare.rt_k", "tushare.rt_etf_k")
PRICE_CACHE_TTL_OPEN_MINUTES = 10


def live_window(stamp: datetime | None, now: datetime, *, tick: bool = False) -> bool:
    """北京时间。午休沿用上午收盘快照，下午开盘即重新等待当期报价。"""
    if not stamp or stamp > now or stamp.date() != now.date():
        return False
    if time(11, 30) <= now.time() < time(13):
        if stamp.time() >= time(11, 30):
            return True
        # 最后一笔成交可能在 11:29:59，快照本身须在 11:30 以后采集。
        if not tick:
            return False
    if now.time() >= time(13) and stamp.time() < time(13):
        return False
    return now - stamp <= timedelta(minutes=PRICE_CACHE_TTL_OPEN_MINUTES)


def read_quotes(conn, symbols, *, lock=False):
    stmt = select(_TABLE).where(_TABLE.c.symbol.in_(symbols))
    if lock:
        stmt = stmt.order_by(_TABLE.c.symbol).with_for_update()
    rows = conn.execute(stmt).mappings()
    return {row["symbol"]: dict(row) for row in rows}


def valid_quote(row):
    day = row.get("trade_date") or ""
    price = row.get("price")
    try:
        return (len(day) == 8 and day.isdigit() and datetime.strptime(day, "%Y%m%d").date() <= row["fetched_at"].date()
                and price is not None and isfinite(float(price)) and float(price) > 0)
    except (ValueError, TypeError):
        return False


def write_quotes(conn, rows):
    """每批使用同一抓取时刻。旧交易日、乱序抓取和盘中日线不能冲掉实时快照。"""
    rows = [row for row in rows if valid_quote(row)]
    if not rows:
        return
    stamp = rows[0]["fetched_at"]
    sqlite = conn.dialect.name == "sqlite"
    stmt = (sqlite_insert if sqlite else mysql_insert)(_TABLE).values(rows)
    new = stmt.excluded if sqlite else stmt.inserted
    old = _TABLE.c
    # 当日收盘后允许正式日线接替分时。补录往日收盘价不受当前时段限制。
    same_day_source = or_(new.source.in_(LIVE_SOURCES), old.source.not_in(LIVE_SOURCES),
                          new.trade_date < stamp.strftime("%Y%m%d"), stamp.time() >= time(15))
    accept = or_(old.trade_date.is_(None), new.trade_date > old.trade_date,
                 and_(new.trade_date == old.trade_date, new.fetched_at >= old.fetched_at, same_day_source))
    # MySQL 逐列赋值，判定用的列放在最后，交易日最后更新，拒绝时保留原时间和来源。
    fields = [(k, new[k]) for k in ("name", "price", "pre_close", "pct_chg")]
    fields += [("updated_at", new.fetched_at), ("source", new.source),
               ("fetched_at", new.fetched_at), ("trade_date", new.trade_date)]
    if sqlite:
        stmt = stmt.on_conflict_do_update(index_elements=[old.symbol], set_=dict(fields), where=accept)
    else:
        stmt = stmt.on_duplicate_key_update([
            (key, case((accept, value), else_=old[key])) for key, value in fields
        ])
    conn.execute(stmt)
