"""先卖后买。只核对本人提供的记录，不执行委托，不根据触价推断成交。"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime
from decimal import Decimal, ROUND_UP
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from backend.app.core.models import PlanSaleCheck, PositionAccount, PositionTrade, TradePlan, TradePlanItem
from backend.app.plans import rules, service


class Check(BaseModel):
    """手工填累计数。空白和已核对为零含义不同。"""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    filled: int | None = Field(None, ge=0)
    pending: int | None = Field(None, ge=0)
    sale_status: Literal["open", "filled", "cancelled", "rejected", "unknown"] = "unknown"
    net: float | None = Field(None, ge=0)
    cash: float | None = Field(None, ge=0)
    buy_status: Literal["none", "placed", "unknown"] = "unknown"
    valid: bool | None = None


class Receipt(Check):
    """内部只读回报。本次成交量、净款按成交编号累计，在途和可用额取最新快照。"""
    receipt_id: str = Field(min_length=1, max_length=80)
    sale_id: int
    account_id: int
    observed: datetime
    filled: int = Field(ge=0)


def dependent(item):
    return item.action in rules.BUY_ACTIONS and bool(item.funding_sell_no or item.funding_note or item.prior_sell_id)


def validate_links(db, owner, day, items):
    issues, used = [], set()
    for n, item in enumerate(items, 1):
        no, fee, until, prior = (item[k] for k in ("funding_sell_no", "buy_fee", "buy_before", "prior_sell_id"))
        if all(v is None for v in (no, fee, until, prior)):
            continue
        if item["action"] not in rules.BUY_ACTIONS:
            issues.append(f"第 {n} 条：仅买入可指定资金条件")
            continue
        if fee is not None and (type(fee) not in (float, int) or not math.isfinite(fee) or fee < 0):
            issues.append(f"第 {n} 条：买入费用不合法")
        if until and (not isinstance(until, str) or not re.fullmatch(r"(?:0\d|1[0-4]):[0-5]\d|15:00", until)):
            issues.append(f"第 {n} 条：截止时间须为 HH:MM，不能晚于收盘")
        if prior is not None:
            old = db.get(TradePlanItem, prior) if type(prior) is int else None
            if (not old or old.owner_user_id != owner or old.account_id != item["account_id"]
                    or old.action not in rules.SELL_ACTIONS or old.valid_until >= day):
                issues.append(f"第 {n} 条：旧账须指定本账户已到期的卖单")
        if no is not None:
            sale = items[no-1] if type(no) is int and 1 <= no <= len(items) else None
            if not sale or sale["action"] not in rules.SELL_ACTIONS or sale["account_id"] != item["account_id"]:
                issues.append(f"第 {n} 条：须指定同账户的卖出或减仓序号")
            elif no in used:
                issues.append(f"第 {n} 条：同笔净回款不能重复分配")
            else:
                used.add(no)
                item["funding_note"] = item["funding_note"] or f"等第 {no} 条卖出全成"
    return issues


def _sale(buy, items):
    return next((s for s in items if s.sort_order + 1 == buy.funding_sell_no and s.action in rules.SELL_ACTIONS
                 and s.account_id == buy.account_id and s.owner_user_id == buy.owner_user_id
                 and s.plan_id == buy.plan_id and s.text_matched), None)


def _key(plan, buy, sale):
    # 排序、报告编号、理由改变不会产生第二次通知。
    def sig(i):
        # ORM 回读整股数时会把 500 转成 500.0。价格按计划展示精度归一，避免重连改变去重键。
        return [i.symbol, i.action, i.trigger_type, rules.format_price(i.trigger_price), int(i.quantity)]
    parts = [plan.owner_user_id, plan.plan_date, buy.account_id, sig(sale), sig(buy)]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True).encode()).hexdigest()


def _cost(buy):
    return (Decimal(str(buy.trigger_price)) * Decimal(str(buy.quantity))
            + Decimal(str(buy.buy_fee or 0))).quantize(Decimal(".01"), rounding=ROUND_UP)


def reviewed_sales(db, plan, items):
    """卖单已有核对记录时不能再作为新委托提示。只跳过买入不代表卖单已报。"""
    checked = set()
    for buy in items:
        if not dependent(buy) or not (sale := _sale(buy, items)):
            continue
        row = db.get(PlanSaleCheck, _key(plan, buy, sale))
        if row and json.loads(row.evidence_json):
            checked.add(sale.id)
    return checked


def _prior_issue(db, buy):
    if not buy.prior_sell_id:
        return ""
    old = db.get(TradePlanItem, buy.prior_sell_id)
    if not old or old.owner_user_id != buy.owner_user_id or old.account_id != buy.account_id:
        return "旧账待核"
    if (old.executed_qty or 0) < (old.quantity or 0):
        return f"{old.valid_until[5:]} {old.name or old.symbol} 回款待核"
    return ""


def previous_sales(db, plan, items):
    old = db.scalar(select(TradePlan).where(
        TradePlan.owner_user_id == plan.owner_user_id, TradePlan.plan_date < plan.plan_date,
        TradePlan.source.in_(("premarket", "midday")), TradePlan.status != "draft",
        TradePlan.activated_at.is_not(None)).order_by(TradePlan.plan_date.desc(), TradePlan.activated_at.desc()).limit(1))
    if not old:
        return None
    previous = [i for i in service.plan_items(db, old.plan_id)
                if i.owner_user_id == plan.owner_user_id and i.action in rules.SELL_ACTIONS and i.text_matched
                and i.valid_until < plan.plan_date and i.quantity and (i.executed_qty or 0) < i.quantity]
    if not previous:
        return None
    renewed = {(i.account_id, i.symbol) for i in items if i.action in rules.SELL_ACTIONS}
    count = sum((i.account_id, i.symbol) in renewed for i in previous)
    date = datetime.fromisoformat(old.plan_date)
    status = f"今天续挂{count}项" if count else "今天不续挂"
    return {"summary": f"{date.month}月{date.day}日，{len(previous)}项待核，{status}",
            "lines": [f"账户{i.account_id} · {i.name or i.symbol} · 已登记 {int(i.executed_qty or 0)} / {int(i.quantity)} 股，回款待核"
                      for i in previous]}


def _active(plan, now):
    return (plan.status == "active" and not plan.superseded_at and plan.activated_at
            and plan.activated_at <= service.to_utc(now) and plan.plan_date == now.date().isoformat()
            and now.time() < rules.MARKET_CLOSE)


def complete(db, plan, items):
    if not items or any(i.owner_user_id != plan.owner_user_id or i.plan_id != plan.plan_id or not i.account_id
                        or not i.text_matched or i.action not in rules.ACTION_LABELS
                        or i.valid_until < plan.plan_date or i.status not in ("pending", "triggered", "partially_executed", "executed")
                        or (rules.item_family(i.action) and (not i.quantity or i.quantity <= 0
                            or not i.trigger_price or i.trigger_price <= 0)) for i in items):
        return False
    account_ids = {i.account_id for i in items}
    active_ids = set(db.scalars(select(PositionAccount.id).where(
        PositionAccount.owner_user_id == plan.owner_user_id, PositionAccount.id.in_(account_ids),
        PositionAccount.status == "active")))
    if active_ids != account_ids:
        return False
    covered = {(i.account_id, i.symbol) for i in items if i.action != "cancel"}
    return set(service.open_holdings(db, plan.owner_user_id)) <= covered


def _condition(db, plan, buy, sale, now, *, private):
    row = db.get(PlanSaleCheck, _key(plan, buy, sale))
    data = json.loads(row.evidence_json) if row else {}
    filled, pending = data.get("filled"), data.get("pending")
    target = int(sale.quantity)
    result = dict(id=buy.id, name=buy.name or buy.symbol, sell=sale.name or sale.symbol, sell_id=sale.id,
                  target=target, until=buy.buy_before, status="需本人核对", editable=True,
                  message=f"等{sale.name or sale.symbol}卖足 {target} 股，再核对净回款和买单。")
    if private:
        result.update(filled=filled, pending=pending, net=data.get("net"), cash=data.get("cash"))
        if filled is not None and pending is not None:
            result["uncovered"] = max(0, target - filled - pending)
    if row and row.skipped:
        result.update(status="今天已跳过", editable=False, message="仅停止今天的提醒，未撤销任何委托。")
    elif not _active(plan, now) or (buy.buy_before and now.strftime("%H:%M") >= buy.buy_before):
        result.update(status="已过期", editable=False, message="条件已失效，请查看最新计划。")
    elif data.get("buy_status") == "placed" or buy.executed_qty or buy.status in ("executed", "partially_executed"):
        result.update(status="已有买单", editable=False, message="请核对已有买单，勿重复。")
    elif data.get("valid") is False:
        result.update(status="条件已失效", message="请核对最新条件。")
    elif issue := _prior_issue(db, buy):
        result.update(status="旧账待核", message=issue)
    elif data.get("sale_status") in ("cancelled", "rejected") or (filled is not None and pending is not None
            and (filled + pending != target or (sale.executed_qty or 0) > filled)):
        result.update(status="请核对原单", message="原卖单已撤、被拒或记录不一致，买单继续等。")
    elif filled is not None and 0 < filled < target and pending == target - filled and data.get("sale_status") == "open":
        result.update(status="卖单不用补挂，买单继续等", message=f"已成交 {filled} 股，还有 {pending} 股在挂。")
    elif filled == target and pending == 0 and data.get("sale_status") == "filled":
        cash, net = data.get("cash"), data.get("net")
        account = db.get(PositionAccount, buy.account_id)
        existing = db.scalar(select(PositionTrade.id).where(
            PositionTrade.owner_user_id == buy.owner_user_id, PositionTrade.account_id == buy.account_id,
            PositionTrade.symbol == buy.symbol, PositionTrade.action.in_(rules.BUY_ACTIONS),
            PositionTrade.executed_at.between(service.to_utc(now.replace(hour=0, minute=0, second=0, microsecond=0)), service.to_utc(now))
        ).limit(1))
        if existing:
            result.update(status="已有买单", editable=False, message="已有买入记录，勿重复。")
        elif not account or account.status != "active" or account.owner_user_id != buy.owner_user_id:
            result.update(status="待核", message="账户状态待核。")
        elif buy.buy_fee is None or cash is None or net is None or min(Decimal(str(cash)), Decimal(str(net))) < _cost(buy):
            result.update(status="等资金更新", message="指定净款、同户可用资金或含费需求待核。")
        elif not buy.buy_before or data.get("buy_status") != "none" or data.get("valid") is not True:
            result.update(status="待核", message="请核对截止时间、条件和已有买单。")
        else:
            note = f"卖足 {target} 股，资金已核。系统未下单。" if private else "系统未下单，请本人登录复核。"
            result.update(status="条件满足，待本人复核", message=note, satisfied=True)
            if private:
                result.update(price=rules.format_price(buy.trigger_price), quantity=int(buy.quantity),
                              fee=buy.buy_fee, cost=float(_cost(buy)), usable=min(net, cash))
    elif data:
        result.update(status="待核", message="成交、在挂数量或卖单状态待核，买单继续等。")
    return result


def pending_view(reason="计划未出齐，暂不显示可挂清单"):
    return dict(v=2, incomplete=True, headline="待核", caption=reason, accounts=[], waiting=[], ready=[], watches=[])


def holdings_label(items):
    holdings = {(i.account_id, i.symbol) for i in items if i.action == "hold"}
    return f"持仓{len(holdings)}项（{len({s for _, s in holdings})}只股票）"


def upgrade_hold_snapshot(db, owner, report_id, snapshot):
    """旧分享页只补同一份报告的持仓与对账，不把后续换版的买卖带回早盘。"""
    observed = snapshot.get("observed_at", "")
    plan = db.scalar(select(TradePlan).where(
        TradePlan.owner_user_id == owner, TradePlan.report_id == report_id,
        TradePlan.source == "premarket", TradePlan.plan_date == observed[:10],
        TradePlan.activated_at.is_not(None), TradePlan.status != "draft"))
    if plan and plan.plan_id[:8] == snapshot.get("plan_version"):
        items = service.plan_items(db, plan.plan_id)
        # 归档后明细有可能标为过期或已替代，不以今天的账户持仓重判历史版本。
        if (items and all(i.owner_user_id == owner and i.action == "hold" and i.text_matched for i in items)
                and len(items) == sum(len(g.get("held", [])) for g in snapshot["accounts"])
                and (plan.plan_date != service.beijing_time(service.utc_now()).date().isoformat()
                     or set(service.open_holdings(db, owner)) <= {(i.account_id, i.symbol) for i in items})):
            return dict(snapshot, v=2, hold_only=True, counts=dict(buy=0, sell=0, wait=0),
                        holdings=holdings_label(items), prior=previous_sales(db, plan, items))
    return dict(pending_view(), observed_at=observed)


def project(db, plan, items, now, *, private=False):
    """客户端、飞书和导出共享同一份可挂集合。等待区从不暴露待买价量。"""
    if not _active(plan, now):
        return pending_view("本版计划未生效、已替换或已到期")
    if not complete(db, plan, items):
        return pending_view()
    ids = {i.account_id for i in items}
    labels = service.account_labels(db, ids, owner_user_id=plan.owner_user_id)
    groups = {k: dict(label=labels[k], held=[], actions=[], other=[]) for k in sorted(ids, key=lambda x: x or 0)}
    ready, waiting = [], []
    covered = reviewed_sales(db, plan, items)
    stats = dict(buy=0, sell=0, wait=0)
    for buy in items:
        if not dependent(buy):
            continue
        sale = _sale(buy, items)
        if sale:
            check = _condition(db, plan, buy, sale, now, private=private)
        else:
            check = dict(id=buy.id, name=buy.name or buy.symbol, status="待核", editable=False,
                         message=_prior_issue(db, buy) or "未明确指定同账户卖单，请核对原计划。")
        check["label"] = labels[buy.account_id]
        waiting.append(check)
        if not check.get("satisfied") and check["status"] not in ("已有买单", "今天已跳过", "已过期", "条件已失效"):
            stats["wait"] += 1
    for item in items:
        group = groups[item.account_id]
        name = item.name or item.symbol
        if item.action == "hold":
            group["held"].append(name)
            continue
        if dependent(item):
            continue
        if not rules.item_family(item.action) or item.action == "stop_loss":
            group["other"].append(f"{name} · {rules.describe_plan(item.action, item.trigger_type, item.trigger_price, item.quantity)}")
            continue
        if item.id in covered or item.executed_qty or item.status in ("executed", "partially_executed"):
            group["other"].append(f"{name} · 核对原单，勿重复")
            continue
        if item.action in rules.BUY_ACTIONS:
            block = service.funding_blocker(db, item, items)
            if item.buy_before and now.strftime("%H:%M") >= item.buy_before:
                block = "已截止"
            if block:
                group["other"].append(f"{name} · {block}")
                continue
        family = rules.item_family(item.action)
        line = f"{name} · {rules.describe_plan(item.action, item.trigger_type, item.trigger_price, item.quantity)}"
        group["actions"].append(line)
        ready.append(dict(label=group["label"], name=name, symbol=item.symbol, side=family, text=line,
                          trigger={"rise_to": "涨到", "fall_to": "跌到", "limit": "限价"}.get(item.trigger_type, "计划价"),
                          price=rules.format_price(item.trigger_price), quantity=int(item.quantity)))
        stats[family] += 1
    view = service.plan_heading(plan, items)
    if any(i.action != "hold" for i in items):
        waiting_text = f"另{stats['wait']}笔等卖出，先别挂" if stats["wait"] else "请按账户核对，系统未下单"
        view.update(headline=f"现在可挂{len(ready)}笔", caption=waiting_text)
    view.update(v=2, ready=ready, waiting=waiting, accounts=list(groups.values()), counts=stats,
                hold_only=all(i.action == "hold" for i in items),
                plan_id=plan.plan_id, holdings=holdings_label(items),
                observed_at=service.beijing_time(plan.activated_at).strftime("%Y-%m-%d %H:%M"),
                prior=previous_sales(db, plan, items))
    return view


def load_plan(db, owner, plan_id, now, *, lock=False):
    query = select(TradePlan).where(TradePlan.owner_user_id == owner, TradePlan.plan_id == plan_id)
    plan = db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)
    if not plan:
        raise LookupError("计划不存在")
    if not _active(plan, now):
        raise ValueError("计划已替换或过期，请查看最新计划")
    items = service.plan_items(db, plan_id)
    if not complete(db, plan, items):
        raise ValueError("计划未出齐，待核")
    return plan, items


def record(db, owner, plan_id, buy_id, now, check: Check | None):
    """None 只表示今天跳过。手动累计值覆盖，不叠加，不发通知。只读事件按唯一编号去重。"""
    plan, items = load_plan(db, owner, plan_id, now, lock=True)
    buy = next((i for i in items if i.id == buy_id and dependent(i)), None)
    sale = _sale(buy, items) if buy else None
    if not sale:
        raise ValueError("未找到本账户指定卖单")
    if buy.buy_before and now.strftime("%H:%M") >= buy.buy_before:
        raise ValueError("已过截止时间")
    key = _key(plan, buy, sale)
    row = db.scalar(select(PlanSaleCheck).where(PlanSaleCheck.condition_key == key).with_for_update()
                    .execution_options(populate_existing=True))
    old = json.loads(row.evidence_json) if row else {}
    incoming = isinstance(check, Receipt)
    if row and row.skipped:
        return
    if check is not None:
        data = check.model_dump(mode="json")
        if incoming:
            if check.account_id != buy.account_id or check.sale_id != sale.id:
                raise ValueError("回报与指定卖单不匹配")
            if check.observed.tzinfo or not service.beijing_time(plan.activated_at) <= check.observed <= now:
                raise ValueError("回报不在本计划有效时间内")
            receipts = old.get("receipts", {})
            if check.receipt_id in receipts:
                return
            receipts[check.receipt_id] = [check.filled, check.net]
            if old.get("observed", "") > data["observed"]:
                data = old.copy()
            data["receipts"] = receipts
            data["filled"] = sum(v[0] for v in receipts.values())
            data["net"] = (float(sum(Decimal(str(v[1])) for v in receipts.values()))
                           if all(v[1] is not None for v in receipts.values()) else None)
        else:
            data["receipts"] = old.get("receipts", {})
            data["observed"] = now.isoformat()
        if old.get("buy_status") == "placed":
            data["buy_status"] = "placed"
        if (data.get("filled") or 0) > sale.quantity or (data.get("pending") or 0) > sale.quantity:
            raise ValueError("数量超过指定卖单")
    if row is None:
        row = PlanSaleCheck(condition_key=key, owner_user_id=owner, plan_date=plan.plan_date,
                            evidence_json="{}", updated_at=now)
        db.add(row)
    if check is None:
        row.skipped = True
    else:
        row.evidence_json = json.dumps(data, ensure_ascii=False)
    row.updated_at = now
    db.flush()
    status = _condition(db, plan, buy, sale, now, private=False)
    notify = status.get("satisfied") and not row.resolved
    if notify:
        row.resolved = True
    db.commit()
    if notify and incoming and plan.push_channel_key:
        from backend.app.core.settings import settings
        from backend.app.feishu.feishu import send_feishu
        url = f"{settings.public_base_url}/?plan_review={plan_id}&item={buy_id}"
        send_feishu(db, plan.push_channel_key, f"史璟轩 · {now.month}月{now.day}日 · 1笔条件已满足",
                    f"请打开最新计划核对。本提醒未下单。\n[查看最新状态]({url})",
                    owner_user_id=owner, event_id=f"sell-first:{key}", card_template="turquoise")
