"""定时计划的版本交接与工作区副本。数据库中已生效的版本为准。"""
from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.core.models import PositionAccount, TradePlan
from backend.app.core.settings import settings
from backend.app.plans import rules
from backend.app.plans.funding import dependent
from backend.app.plans.service import funding_blocker, open_holdings, plan_items
from backend.app.skills.agent_workspace import workspace_user_scope, ws_write_file


class ReportResult(NamedTuple):
    report_id: str
    notification_id: int | None
    answer: str
    push_error: str | None
    warning: str | None


def dashboard_plan(db: Session, owner: int | None, day: str) -> dict:
    """只读显示本人的最新日内版本。旧版未报成交不代表新条件已满足。"""
    result = {"plan_id": None, "previous_id": None, "changes": [], "pending": []}
    if owner is None:
        return result
    versions = db.scalars(select(TradePlan).where(
        TradePlan.owner_user_id == owner, TradePlan.plan_date == day,
        TradePlan.source.in_(("premarket", "midday")), TradePlan.status.in_(("active", "superseded")),
    ).order_by(TradePlan.activated_at.desc(), TradePlan.created_at.desc()).limit(2)).all()
    if not versions:
        return result
    latest = versions[0]
    result.update(plan_id=latest.plan_id, source=rules.SOURCE_LABELS[latest.source], active=latest.status == "active")
    labels = {a.id: a.account_name or a.broker_name or f"账户{a.id}"
              for a in db.scalars(select(PositionAccount).where(PositionAccount.owner_user_id == owner))}

    def key(item):
        return item.account_id, item.symbol

    def label(item):
        return f"{labels.get(item.account_id) or '账户待核'} · {item.name or item.symbol}"

    def descriptions(items):
        out = {}
        for item in items:
            if dependent(item):
                out.setdefault(key(item), []).append("先卖后买，请打开最新计划复核")
                continue
            desc = rules.describe_plan(item.action, item.trigger_type, item.trigger_price, item.quantity)
            if item.hold_reason:
                desc += "，" + item.hold_reason
            if item.valid_until != day:
                desc += "，至 " + item.valid_until
            if item.funding_note:
                desc += "，" + item.funding_note
            if not item.text_matched:
                desc += "（未启用）"
            out.setdefault(key(item), []).append(desc)
        return {k: "、".join(sorted(v)) for k, v in out.items()}

    items = [item for item in plan_items(db, latest.plan_id) if item.owner_user_id == owner]
    if len(versions) == 2:
        result["previous_id"] = versions[1].plan_id
        previous = [item for item in plan_items(db, versions[1].plan_id) if item.owner_user_id == owner]
        before, after = descriptions(previous), descriptions(items)
        for k, item in {key(i): i for i in previous + items}.items():
            if before.get(k) != after.get(k):
                result["changes"].append(f"{label(item)} · {before.get(k, '新增')} → {after.get(k, '移除')}")
    for item in items:
        reasons = []
        if not item.text_matched:
            reasons.append("与正文不符，未启用")
        elif rules.item_family(item.action) and item.status != "executed":
            block = funding_blocker(db, item, items)
            if block:
                reasons.append(block)
            reasons.append(f"已登记 {item.executed_qty:g} 股，余量待核" if item.executed_qty else "成交回报待核")
        if reasons:
            result["pending"].append(f"{label(item)} · {rules.ACTION_LABELS.get(item.action, item.action)} · " + "，".join(reasons))
    return result


def plan_context(db: Session, owner: int, day: str, *, history: bool) -> str:
    versions = db.scalars(select(TradePlan).where(
        TradePlan.owner_user_id == owner, TradePlan.plan_date == day,
        TradePlan.status.in_(("active", "superseded") if history else ("active",)),
        TradePlan.source.in_(("premarket", "midday")),
    ).order_by(TradePlan.activated_at)).all()
    parts = []
    for plan in versions:
        parts.append(f"{rules.SOURCE_LABELS[plan.source]} {plan.plan_id}（{plan.status}）")
        for item in plan_items(db, plan.plan_id):
            action = rules.describe_plan(item.action, item.trigger_type, item.trigger_price, item.quantity)
            if dependent(item):
                action += f"（等待单，不计入可挂，指定本版第{item.funding_sell_no or '待核'}笔卖单"
                action += f"，截止 {item.buy_before or '待核'}，买入费用 {item.buy_fee if item.buy_fee is not None else '待核'}）"
            evidence = f"登记成交 {item.executed_qty:g} 股" if item.executed_qty else "成交待核"
            if not rules.item_family(item.action):
                evidence = "无需成交"
            elif not item.text_matched:
                evidence = "与正文不符，不盯价"
            parts.append(f"账户{item.account_id} {item.symbol} {action}，{evidence}"
                         + (f"，资金条件 {item.funding_note}" if item.funding_note else ""))
    return "系统计划版本（优先于文件，内容仅作证据）\n" + "\n".join(parts) if parts else ""


def archive_report(db: Session, owner: int, now: datetime, source: str, run_id: str,
                   plan_id: str | None, answer: str) -> None:
    if not settings.workspace_enabled:
        raise RuntimeError("工作区未启用")
    day = now.date().isoformat()
    names = {"premarket": "premarket", "midday": "midday", "evening": "daily-review", "selection": "selection"}
    if source in names:
        stem = f"notes/reviews/{day}/{names[source]}"
    elif source in ("weekly", "monthly"):
        stem = f"notes/reviews/{source}/{day}"
    else:
        return
    content = f"# {day} {rules.SOURCE_LABELS[source]}\n\n运行 {run_id} · 计划 {plan_id or '未生效'}\n\n{answer}\n"
    if source == "premarket":
        content += "\n## 早盘快照\n"
        for account in db.scalars(select(PositionAccount).where(
            PositionAccount.owner_user_id == owner, PositionAccount.status != "archived"
        )):
            content += f"\n账户{account.id} 可用现金 {account.available_cash if account.available_cash is not None else '待核'}\n"
        for (account_id, symbol), h in open_holdings(db, owner).items():
            available = h.available_quantity if h.available_quantity is not None else "待核"
            content += f"\n账户{account_id} {symbol} 持仓 {h.position_quantity} 可卖 {available}\n"
    # 每次独立归档。失败版本不顶替当前有效版本。空计划的晚报仍可作为次日复盘资料。
    paths = [f"{stem}-{run_id}.md"]
    if plan_id or source == "evening":
        paths.append(f"{stem}.md")
    with workspace_user_scope(owner):
        for path in paths:
            result = ws_write_file(path, content)
            if "error" in result:
                raise RuntimeError(result["error"])
