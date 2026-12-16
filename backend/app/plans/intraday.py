"""盘中短提醒。只投影持仓行情给无工具模型，计划和通知由程序核对、组装。"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import Lock

from sqlalchemy import select

from backend.app.ai.llm_client import chat_completion
from backend.app.core.applog import get_logger
from backend.app.core.llm_config import active_llm_config, reasoning_params
from backend.app.core.models import (
    Instrument, IntradaySnapshot, MarketEvent, StockLatestPrice, TradePlan, TradePlanItem,
)
from backend.app.events.service import QUEUED
from backend.app.market.stock_tools import get_realtime_quotes
from backend.app.plans import rules
from backend.app.plans import funding
from backend.app.plans.service import funding_blocker, open_holdings, plan_card_brief, plan_report_meta, to_utc

logger = get_logger("intraday")
# 单个节律调度进程内，手动执行与定时执行共用一份对照。多次启动由 job_runs 认领锁保护。
_locks = [Lock() for _ in range(64)]
_SYMBOL = re.compile(r"[0-9]{6}\.(SH|SZ|BJ)")
_STATES = {"pending", "triggered", "partially_executed", "executed"}


def lock_for(owner: int):
    return _locks[owner % len(_locks)]


def is_intraday(snap: dict) -> bool:
    # 盘中任务即使被改名为“盘中短提醒·挂单调整”，仍不能进入通用工具流程。
    if re.search(r"盘中短提醒|盘中提醒|intraday|sentinel", f"{snap.get('name')} {snap.get('job_key')}", re.I):
        return True
    if rules.plan_source_for_job(snap.get("job_key"), snap.get("name")):
        return False
    return bool(re.search(r"盘中|短提醒|哨兵|sentinel|intraday",
                          f"{snap.get('name')} {snap.get('job_key')}", re.I)) or (
        snap.get("digital_human_code") == "market-sentinel" and snap.get("schedule_type") == "interval"
    )


@dataclass
class Bulletin:
    body: str
    brief: str
    meta: dict
    state: dict
    changed: bool
    model: str | None


def _number(value):
    if type(value) in (int, float) and math.isfinite(value):
        return value
    return None


def _symbols(db, owner):
    return sorted({s for _, s in open_holdings(db, owner) if _SYMBOL.fullmatch(s)})


def _prices(session_factory, symbols, now):
    """批量实时行情不可用时只接受当日、最近三分钟的共享行情缓存。"""
    if not symbols:
        return {}
    try:
        batch = get_realtime_quotes(symbols).get("quotes") or {}
    except Exception as exc:
        logger.warning("盘中行情不可用，检查缓存 (%s)", type(exc).__name__)
        batch = {}
    prices = {}
    day = now.strftime("%Y%m%d")
    for symbol in symbols:
        quote = batch.get(symbol) or {}
        price = _number(quote.get("price"))
        if (quote.get("trade_date") == day and quote.get("is_realtime") is True
                and price and price > 0):
            prices[symbol] = {"price": price, "pct": _number(quote.get("pct_chg")),
                              "volume": _number(quote.get("volume"))}
    missing = set(symbols) - prices.keys()
    if missing:
        with session_factory() as db:
            for row in db.scalars(select(StockLatestPrice).where(
                StockLatestPrice.symbol.in_(missing), StockLatestPrice.trade_date == day,
                StockLatestPrice.fetched_at.between(now - timedelta(minutes=3), now + timedelta(minutes=1)),
            )):
                if _number(row.price) and row.price > 0:
                    prices[row.symbol] = {"price": row.price, "pct": _number(row.pct_chg), "volume": None}
    return prices


def _focus(changes: list[dict]) -> tuple[list[str], str | None]:
    """模型只在已核验的价格变化中选重点。任何正文、额外字段或越界编号整批丢弃。"""
    fallback = sorted(changes, key=lambda c: -abs(c["change_pct"] or 0))
    if len(changes) > 1:
        try:
            cfg = active_llm_config()
            params = reasoning_params(cfg)
            response = chat_completion([
                {"role": "system", "content": (
                    "只分析当日持仓行情。按相对上一轮的涨跌、方向反转和成交量变化，"
                    "选择最多两条值得关注的变化。首轮按日内涨跌。只输出从0开始的JSON下标数组，例如[1,0]。"
                )},
                {"role": "user", "content": json.dumps(changes, allow_nan=False)},
            ], cfg, tools=None, tool_choice=None, timeout=30.0, log_module="intraday",
                enable_thinking=params.get("enable_thinking"), reasoning_effort=params.get("reasoning_effort"))
            picks = json.loads(response["choices"][0]["message"]["content"])
            if (type(picks) is list and 1 <= len(picks) <= 2
                    and all(type(i) is int and 0 <= i < len(changes) for i in picks)
                    and len(set(picks)) == len(picks)):
                return [changes[i]["symbol"] for i in picks], cfg["model"]
        except Exception as exc:
            logger.warning("盘中重点选择失败，按行情变化展示 (%s)", type(exc).__name__)
    return [c["symbol"] for c in fallback[:2]], None


def _label(db, symbols):
    names = dict(db.execute(select(Instrument.symbol, Instrument.name).where(Instrument.symbol.in_(symbols))).all())
    return {s: names[s] if re.fullmatch(r"[\w*\-]{1,12}", names.get(s) or "") else s[:6] for s in symbols}


def _plan(db, owner, now):
    """只核对当前交易日生效的那一版。未获得有效版本时不能声称今日无需挂单。"""
    day = now.date().isoformat()
    plan = db.scalar(select(TradePlan).where(
        TradePlan.owner_user_id == owner, TradePlan.plan_date == day, TradePlan.status == "active",
        TradePlan.source.in_(rules.SAME_DAY_SOURCES),
        TradePlan.activated_at <= to_utc(now), TradePlan.superseded_at.is_(None),
    ).order_by(TradePlan.activated_at.desc(), TradePlan.created_at.desc()).limit(1))
    if not plan or now.time() >= rules.MARKET_CLOSE:
        return None, "今日生效计划暂不可用", {}, {}
    items = list(db.scalars(select(TradePlanItem).where(
        TradePlanItem.plan_id == plan.plan_id, TradePlanItem.owner_user_id == owner,
    ).order_by(TradePlanItem.id)))
    if not items or any(not i.text_matched or i.valid_until < day or i.status not in _STATES
                        or i.action not in rules.ACTION_LABELS for i in items):
        return None, "今日计划明细不完整，请核对计划页", {}, {}
    actions = [i for i in items if rules.item_family(i.action)]
    if any(not _SYMBOL.fullmatch(i.symbol) or not i.quantity or not i.trigger_price for i in actions):
        return None, "今日计划条件不完整，请核对计划页", {}, {}
    view = funding.project(db, plan, items, now, intraday=True)
    if view.get("incomplete"):
        return None, "今日计划未出齐，待核", {}, {}
    summary = (f"今日计划有 {len(actions)} 条价格条件" if actions else
               "今日计划无新增挂单" if any(i.action == "cancel" for i in items) else "今日全部持有，无需挂单")
    names = _label(db, {i.symbol for i in actions})
    states = {}
    linked = {w["sell_id"] for w in view["waiting"] if w.get("sell_id")}
    if linked:
        summary = "今日有先卖后买计划，请按最新核对记录复核"
    elif any(funding.dependent(i) for i in actions):
        summary = view["headline"]
    for item in actions:
        if funding.dependent(item):
            continue
        # 版本只用于溯源。跨午盘原样沿用且状态不变的条件不用再次提示。
        key = json.dumps([item.account_id, item.symbol, item.action, item.trigger_type,
                          item.trigger_price, item.quantity], separators=(",", ":"))
        desc = ("核对原卖单" if item.id in linked else
                rules.describe_plan(item.action, item.trigger_type, item.trigger_price, item.quantity))
        line = f"账户{item.account_id} · {names[item.symbol]} · {desc}"
        if item.id in linked:
            # 手工核对不触发另一条飞书，条件满足由核对模块单独去重。
            states[key] = line
            continue
        if item.triggered_at:
            line += "，已触价"
        if item.executed_qty:
            line += f"，已登记 {rules.format_quantity(item.executed_qty)} 股"
            if item.executed_qty < item.quantity:
                line += "，余量待核"
        elif item.triggered_at:
            line += "，成交回报待核"
        block = funding_blocker(db, item, items)
        if block:
            line += "，" + block
        states[key] = line
    meta = plan_report_meta(db, plan.plan_id, items)
    meta["intraday"] = {k: view[k] for k in ("headline", "caption", "plan_version", "counts", "holdings", "hold_only")}
    return plan.plan_id, summary, states, meta


def _previous(db, owner, now):
    row = db.get(IntradaySnapshot, (owner, now.date().isoformat()))
    if not row:
        return {}
    if row.observed_at > now:
        raise RuntimeError("已有更新的盘中记录，跳过过时任务")
    if row.observed_at.date() != now.date():
        return {}
    try:
        state = json.loads(row.state_json)
    except (TypeError, ValueError):
        return {}
    if not isinstance(state, dict) or not isinstance(state.get("quotes"), dict):
        return {}
    # 上一轮快照只允许数值行情进入模型，不能透传旧版扩展字段或文本。
    quotes = {}
    for symbol, value in state["quotes"].items():
        if not _SYMBOL.fullmatch(symbol) or not isinstance(value, dict):
            continue
        price = _number(value.get("price"))
        if price and price > 0:
            quotes[symbol] = dict(price=price, pct=_number(value.get("pct")), volume=_number(value.get("volume")))
    return dict(quotes=quotes, time=row.observed_at.strftime("%H:%M"),
                items=state.get("items") if isinstance(state.get("items"), dict) else {},
                summary=state.get("summary"), missing=state.get("missing"),
                events=state.get("events") if isinstance(state.get("events"), list) else [])


def verify_publication(db, owner, now, bulletin):
    """报告入库后再核一次，换版或核对状态变化时不发旧卡、不写成功快照。"""
    plan_id, summary, items, meta = _plan(db, owner, now)
    state = bulletin.state
    if (state["plan_id"], state["summary"], state["items"]) != (plan_id, summary, items):
        raise RuntimeError("盘中计划已变更，已阻止发送旧版提醒")
    public = bulletin.meta.get("intraday")
    if public and any(public.get(k) != v for k, v in meta.get("intraday", {}).items()):
        raise RuntimeError("盘中条件已变更，已阻止发送过时提醒")


def _changes(prices, last):
    changes = []
    for symbol, current in prices.items():
        old = last.get(symbol)
        if old and old["price"] == current["price"]:
            continue
        pct = round(100 * (current["price"] / old["price"] - 1), 2) if old else current["pct"]
        changes.append({"symbol": symbol, "now": current, "previous": old, "change_pct": pct})
    return changes


def build(session_factory, owner: int, now: datetime) -> Bulletin:
    with session_factory() as db:
        prev = _previous(db, owner, now)
        symbols = _symbols(db, owner)
    prices = _prices(session_factory, symbols, now)
    last = prev.get("quotes", {})
    focus, model = _focus(_changes(prices, last))
    # 模型调用期间午盘可能换版，必须在调用之后取计划。模型始终看不到计划、报告或账户。
    with session_factory() as db:
        symbols = _symbols(db, owner)
        prices = {s: prices[s] for s in symbols if s in prices}
        names = _label(db, symbols)
        plan_id, summary, items, meta = _plan(db, owner, now)
        events = db.execute(select(MarketEvent.id, MarketEvent.symbol).where(
            MarketEvent.owner_user_id == owner, MarketEvent.symbol.in_(symbols), MarketEvent.status == QUEUED,
            MarketEvent.created_at.between(to_utc(now.replace(hour=0, minute=0, second=0, microsecond=0)), to_utc(now)),
        )).all()
    event_ids = sorted(e.id for e in events)
    news = sorted({names[e.symbol] for e in events if e.id not in prev.get("events", [])})
    missing = sorted(set(symbols) - prices.keys())
    state = {"quotes": prices, "missing": missing, "plan_id": plan_id, "summary": summary, "items": items,
             "events": event_ids, "time": now.strftime("%H:%M")}
    before = prev.get("items", {})
    actions = [line for key, line in items.items() if before.get(key) != line]
    removed = len(before.keys() - items.keys()) if plan_id else 0
    lines = []
    if not prev or summary != prev["summary"] or actions or removed:
        lines.append(summary + (f" · 版本 {plan_id[:8]}" if plan_id else ""))
    # 飞书和手机共用一份展示快照，统计和标题不参与去重，也不回传给模型。
    view = meta.setdefault("intraday", {"headline": "计划待核实", "caption": summary})
    view.update(v=2, observed_at=now.strftime("%Y-%m-%d %H:%M"), previous_time=prev.get("time"),
                quotes=[], focus=[])
    change_start = len(lines)
    if removed:
        lines.append(f"{removed} 条原条件已不再沿用")
    lines.extend(actions)
    if news:
        lines.append("持仓新增消息待复核 · " + "、".join(news))
    if missing and missing != prev.get("missing"):
        lines.append(f"{len(missing)} 只持仓暂缺当日行情")
    if not symbols and (not prev or prev.get("quotes")):
        lines.append("当前没有持仓")
    view["notices"] = lines[change_start:]
    changes = {c["symbol"]: c for c in _changes(prices, last)}
    for s in focus:
        if s not in changes:
            continue
        c = changes[s]
        base = f"较 {prev['time']}" if c["previous"] else "较昨收"
        move = f"{c['change_pct']:+.2f}%" if c["change_pct"] is not None else ""
        pct = f" · {base} {move}" if move else ""
        volume = ""
        if c["previous"] and c["previous"].get("volume") is not None and prices[s]["volume"] is not None:
            extra = prices[s]["volume"] - c["previous"]["volume"]
            if extra > 0:
                volume = f"区间成交量 {extra:,.0f}"
        price = rules.format_price(prices[s]["price"])
        view["focus"].append(dict(name=names[s], code=s[:6], price=price, base=base, move=move,
                                  previous=rules.format_price(c["previous"]["price"]) if c["previous"] else "",
                                  volume=volume))
        lines.append(f"{names[s]} {price} 元{pct}" + ("，" + volume if volume else ""))
    brief = plan_card_brief(view, lines[change_start:])
    body = [f"## {now:%m月%d日 %H:%M} 盘中变化", *[f"- {x}" for x in lines or ["本轮无新增变化"]]]
    if plan_id and not any(plan_id[:8] in x for x in lines):
        body.append(f"\n{now:%Y-%m-%d} · 生效计划 {plan_id[:8]} · {summary}")
    if symbols:
        body.extend(["\n## 持仓行情", "", "| 股票 | 现价 | 今日涨跌 | 较上轮 |", "|---|---:|---:|---:|"])
        for s in symbols:
            row = prices.get(s)
            price = rules.format_price(row["price"]) if row else "待更新"
            day_pct = f"{row['pct']:+.2f}%" if row and row["pct"] is not None else "—"
            delta = f"{row['price'] - last[s]['price']:+.2f}" if row and s in last else "—"
            view["quotes"].append(dict(name=names[s], code=s[:6], price=price, day_pct=day_pct, delta=delta))
            body.append(f"| {names[s]}（{s[:6]}） | {price} | {day_pct} | {delta} |")
    # MySQL 的 meta_json 为 TEXT。超大持仓仍可从原有 Markdown 看完整报告。
    if len(json.dumps(meta, ensure_ascii=False).encode()) > 60_000:
        del meta["intraday"]
    return Bulletin("\n".join(body), brief, meta, state, bool(lines), model)


def remember(db, owner, now, report_id, bulletin):
    db.merge(IntradaySnapshot(owner_user_id=owner, trade_date=now.date().isoformat(), observed_at=now,
                              report_id=report_id, state_json=json.dumps(bulletin.state, ensure_ascii=False)))
    db.commit()
