"""按生效版本复核建议，观察记录不足的项目不按零成交或零损益填补。"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from backend.app.core.models import DailyBar, MarketTradingCalendar, PositionTrade, TradePlan, TradePlanItem
from backend.app.data.position_write_mixin import PositionWriteMixin
from backend.app.plans import rules
from backend.app.scorecard import rules as scoring
from backend.app.shadow.rules import buy_cost, sell_proceeds

BEIJING = timezone(timedelta(hours=8))


def unique_model_samples(rows):
    groups = defaultdict(list)
    for row in rows:
        if row["verdict"] in (scoring.RIGHT, scoring.WRONG, scoring.FLAT):
            groups[row["key"]].append(row)
    samples, duplicates, conflicts = [], 0, 0
    for group in groups.values():
        if len({(r["direction"], r["model"]) for r in group}) != 1:
            conflicts += 1
            continue
        samples.append(group[0])
        duplicates += len(group) - 1
    return samples, duplicates, conflicts


def _ids(item):
    try:
        value = json.loads(item.trade_ids or "[]")
    except ValueError:
        return []
    return value if isinstance(value, list) and all(type(i) is int for i in value) else []


def _iso(value):
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


def _day(value):
    return value.replace(tzinfo=timezone.utc).astimezone(BEIJING).strftime("%Y%m%d")


def _periods(day):
    return datetime.strptime(day, "%Y%m%d").strftime("%G-W%V"), day[:4] + "-" + day[4:6]


def _evidence(row, plan, item):
    hold = row.action == "hold"
    executed = (item.executed_qty or 0) if item else 0
    return {
        "plan_id": row.plan_id, "plan_item_id": row.plan_item_id,
        "activated_at": _iso(plan.activated_at) if plan else None,
        "condition": rules.describe_plan(item.action, item.trigger_type, item.trigger_price, item.quantity)
                     if item else "原条目待核",
        "funding": item.funding_note if item else None,
        "valid_until": item.valid_until if item else None,
        "hold_reason": ((item and item.hold_reason) or "原因未登记") if hold else None,
        "trigger": ("无需触价" if hold else "条目待核" if not item else "未启用" if not item.text_matched
                    else "已触价" if item.triggered_at else "无触价记录"),
        "triggered_at": _iso(item.triggered_at) if item else None,
        "triggered_price": item.triggered_price if item else None,
        "receipt": ("持有，无需成交" if hold else "已有成交登记" if executed else "回报待核"),
        "executed_qty": executed,
        "comparisons": [],
        "partial": bool(executed and item.quantity and executed < item.quantity),
    }


def _mark(symbol, start, days, bars):
    # 持股不动的相同部分相互抵消。缺价格或出现除权断点时不硬算差额。
    previous = None
    if start not in days:
        return None
    for day in days:
        if day < start:
            continue
        bar = bars.get((symbol, day))
        if not bar or not bar.close or bar.close <= 0:
            return None
        if previous and (not bar.pre_close or abs(previous - bar.pre_close) > .001):
            return None
        previous = bar.close
    return previous


def _delta(item, plan, days, bars, trades, counts):
    side = rules.item_family(item.action)
    sim = actual = None
    if item.triggered_at and item.triggered_price and item.quantity and not item.funding_note and item.text_matched:
        day = _day(item.triggered_at)
        bar = bars.get((item.symbol, day))
        close = _mark(item.symbol, day, days, bars)
        price, qty = item.triggered_price, item.quantity
        if (close and bar and bar.high and bar.low and bar.low <= price <= bar.high and bar.high > bar.low
                and (bar.volume or 0) > 0 and plan.activated_at <= item.triggered_at
                and (not plan.superseded_at or item.triggered_at < plan.superseded_at)
                and plan.plan_date.replace("-", "") <= day <= item.valid_until.replace("-", "")):
            sim = qty * close - buy_cost(qty, price) if side == "buy" else sell_proceeds(qty, price) - qty * close

    shares, net = 0, 0
    for key in _ids(item):
        t = trades.get(key)
        if (not t or counts[key] != 1 or t.account_id != item.account_id or t.symbol != item.symbol
                or rules.trade_family(t.action) != side or t.price_estimated or not t.price or t.price <= 0
                or not t.quantity or t.quantity <= 0 or t.fees is None or t.fees < 0
                or not t.executed_at or t.executed_at < plan.activated_at):
            return sim, None
        day = _day(t.executed_at)
        close = _mark(t.symbol, day, days, bars)
        if not close or not plan.plan_date.replace("-", "") <= day <= item.valid_until.replace("-", ""):
            return sim, None
        shares += t.quantity
        net += (1 if side == "buy" else -1) * t.quantity * (close - t.price) - t.fees
    if shares and shares == item.executed_qty:
        actual = net
    return sim, actual


def review_details(db, owner, outcomes, now):
    if not outcomes:
        return {}, []
    items = {item.id: (plan, item) for plan, item in db.execute(
        select(TradePlan, TradePlanItem).join(TradePlanItem, TradePlanItem.plan_id == TradePlan.plan_id)
        .where(TradePlan.owner_user_id == owner, TradePlanItem.owner_user_id == owner,
               TradePlanItem.id.in_({r.plan_item_id for r in outcomes})))}
    counts = Counter(key for _, item in items.values() for key in _ids(item))
    trades = {t.id: t for t in db.scalars(select(PositionTrade).where(
        PositionTrade.owner_user_id == owner, PositionTrade.id.in_(list(counts)),
        PositionTrade.source_type.notin_(PositionWriteMixin.NON_TRADE_SOURCE_TYPES)))} if counts else {}
    evidence, groups = {}, defaultdict(list)
    for row in outcomes:
        plan, item = items.get(row.plan_item_id, (None, None))
        if item and (item.plan_id != row.plan_id or item.symbol != row.symbol or (item.account_id or 0) != row.account_id
                     or item.action != row.action or plan.plan_date.replace("-", "") != row.advice_date):
            plan = item = None
        evidence[row.id] = _evidence(row, plan, item)
        if row.action != "hold":
            for period in _periods(row.advice_date):
                groups[period].append((row, plan, item))
    if not groups:
        return evidence, []

    first = min(row.advice_date for row in outcomes)
    today = now.strftime("%Y%m%d")
    calendar = defaultdict(list)
    missing = set()
    sessions = dict(db.execute(select(MarketTradingCalendar.cal_date, MarketTradingCalendar.is_open)
        .where(MarketTradingCalendar.exchange == "SSE",
               MarketTradingCalendar.cal_date.between(first, today))).all())
    cursor = datetime.strptime(first, "%Y%m%d").date()
    while cursor <= now.date():
        day = cursor.strftime("%Y%m%d")
        if day not in sessions and cursor.weekday() < 5:
            # 日历缺周五时不能自动把周四当周末。休市日以交易所明确记录为准。
            missing.update(_periods(day))
        elif sessions.get(day):
            for period in _periods(day):
                calendar[period].append(day)
        cursor += timedelta(days=1)
    bars = {(b.symbol, b.trade_date): b for b in db.execute(select(
        DailyBar.symbol, DailyBar.trade_date, DailyBar.close, DailyBar.pre_close, DailyBar.high, DailyBar.low, DailyBar.volume
    ).where(DailyBar.source == "tushare", DailyBar.symbol.in_({r.symbol for r in outcomes if r.action != "hold"}),
            DailyBar.trade_date.between(first, today)))}
    result = []
    for period, members in groups.items():
        days = calendar[period]
        end = days[-1] if days and period not in _periods(today) and period not in missing else None
        sims, actuals, partials = [], [], 0
        for row, plan, item in members:
            sim = actual = None
            if end and item and plan.activated_at and row.advice_date in days:
                sim, actual = _delta(item, plan, days, bars, trades, counts)
            evidence[row.id]["comparisons"].append({
                "label": period, "end": end,
                "sim_delta": round(sim, 2) if sim is not None else None,
                "actual_delta": round(actual, 2) if actual is not None else None,
            })
            if sim is not None:
                sims.append(sim)
            if actual is not None:
                actuals.append(actual)
                partials += int(evidence[row.id]["partial"])
        result.append({
            "label": period, "end": end, "total": len(members),
            "sim_count": len(sims), "sim_delta": round(sum(sims), 2) if sims else None,
            "actual_count": len(actuals), "actual_delta": round(sum(actuals), 2) if actuals else None,
            "partial": partials,
        })
    return evidence, result
