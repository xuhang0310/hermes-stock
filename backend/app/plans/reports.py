"""定时计划的版本交接与工作区副本。数据库中已生效的版本为准。"""
from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.core.models import PositionAccount, TradePlan
from backend.app.core.settings import settings
from backend.app.plans import rules
from backend.app.plans.service import open_holdings, plan_items
from backend.app.skills.agent_workspace import workspace_user_scope, ws_write_file


class ReportResult(NamedTuple):
    report_id: str
    notification_id: int | None
    answer: str
    push_error: str | None
    warning: str | None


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
