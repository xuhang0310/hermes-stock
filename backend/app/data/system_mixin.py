"""系统域 mixin：health / dashboard / events / event_detail / system_logs。"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import case, desc, func, or_, select

from backend.app.core.models import (
    AgentReport,
    AgentToolApproval,
    AiChatSession,
    DailyBar,
    IndexDailyBar,
    MarketTradingCalendar,
    Event,
    EventEvidence,
    Instrument,
    JobRun,
    PositionAccount,
    PositionHoldingSnapshot,
    RiskCheck,
    ScheduledJob,
    SystemLog,
    WatchlistItem,
)
from backend.app.core.settings import settings
from backend.app.data._helpers import db_timestamp, dt, parse_json, system_log_out
from backend.app.data.agent_mixin import official_risk
from backend.app.data.position_day import day_results


SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
INDEX_SPECS = (
    ("000001.SH", "上证指数"),
    ("399001.SZ", "深证成指"),
    ("399006.SZ", "创业板指"),
)


def _now_shanghai() -> datetime:
    return datetime.now(SHANGHAI_TZ).replace(tzinfo=None)


def _local_iso(value: datetime | None) -> str | None:
    return value.replace(tzinfo=SHANGHAI_TZ).isoformat() if value else None


def _utc_iso(value: datetime | None) -> str | None:
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


def _configured_trading_day(day: date) -> bool:
    return day.isoweekday() < 6 and day.isoformat() not in set(settings.stock_holidays)


def _market_state(now: datetime) -> dict[str, str]:
    if not _configured_trading_day(now.date()):
        return {"code": "closed", "label": "休市", "tone": "muted"}
    current = now.time()
    if time(9, 30) <= current < time(11, 30) or time(13, 0) <= current < time(15, 0):
        return {"code": "open", "label": "交易中", "tone": "ok"}
    if time(11, 30) <= current < time(13, 0):
        return {"code": "break", "label": "午间休市", "tone": "warning"}
    if current < time(9, 30):
        return {"code": "preopen", "label": "盘前", "tone": "warning"}
    return {"code": "closed", "label": "已收盘", "tone": "muted"}


def _risk_level(value: str | None) -> str:
    normalized = (value or "").strip().lower()
    if normalized in {"high", "critical", "l0", "高", "严重"}:
        return "high"
    if normalized in {"medium", "warning", "l1", "中", "警告"}:
        return "medium"
    return "low"


# 首页持仓风险标签的浮亏阈值（%）：浮亏超 10% 提示，超 20% 按高风险
DASHBOARD_LOSS_WATCH_PCT = -10.0
DASHBOARD_LOSS_HIGH_PCT = -20.0


def _position_risk_state(
    *,
    stop_distance: float | None,
    check_level: str,
    floating_pnl_pct: float | None,
) -> dict[str, str]:
    """首页持仓风险标签：止损 > 风控检查 > 浮亏幅度 > 有没有设止损。

    没设止损、也没跑过风控检查时没有任何依据，不能显示"安全"——之前浮亏 40% 的持仓也是绿色"安全"。
    """
    loss = float(floating_pnl_pct) if floating_pnl_pct is not None else None
    reasons: list[str] = []
    if stop_distance is None:
        reasons.append("未设止损")
    elif stop_distance < 0:
        reasons.append("已跌破止损价")
    else:
        reasons.append(f"距止损 {stop_distance:.2f}%")
    if check_level in {"high", "medium"}:
        reasons.append(f"风控检查{'高' if check_level == 'high' else '中'}风险")
    if loss is not None and loss < 0:
        reasons.append(f"浮亏 {abs(loss):.2f}%")

    if stop_distance is not None and stop_distance < 0:
        level, label = "high", "已破止损"
    elif stop_distance is not None and stop_distance <= 2:
        level, label = "high", "接近止损"
    elif check_level == "high":
        level, label = "high", "高风险"
    elif loss is not None and loss <= DASHBOARD_LOSS_HIGH_PCT:
        level, label = "high", "深度浮亏"
    elif (stop_distance is not None and stop_distance <= 5) or check_level == "medium":
        level, label = "medium", "观察"
    elif loss is not None and loss <= DASHBOARD_LOSS_WATCH_PCT:
        level, label = "medium", "浮亏较大"
    elif stop_distance is None:
        level, label = "medium", "未设止损"
    elif check_level == "unchecked":
        level, label = "medium", "未检查"
        reasons.append("近24小时无正式风控记录")
    else:
        level, label = "low", "安全"
    return {"level": level, "label": label, "reason": "，".join(reasons)}


def _last_month_day_allowed(day: date, *, trading_day_only: bool) -> bool:
    cursor = day + timedelta(days=1)
    while cursor.month == day.month:
        if not trading_day_only or _configured_trading_day(cursor):
            return False
        cursor += timedelta(days=1)
    return not trading_day_only or _configured_trading_day(day)


def _job_day_allowed(job: ScheduledJob, day: date) -> bool:
    if job.trading_day_only and not _configured_trading_day(day):
        return False
    if job.schedule_type in {"daily", "weekly"} and job.weekday_mask:
        allowed = {item.strip() for item in job.weekday_mask.split(",") if item.strip()}
        if str(day.isoweekday()) not in allowed:
            return False
    if job.schedule_type == "monthly_last" and not _last_month_day_allowed(
        day, trading_day_only=job.trading_day_only
    ):
        return False
    return True


def _parse_hhmm(value: str | None) -> tuple[int, int] | None:
    try:
        hour_text, minute_text = (value or "").split(":", 1)
        hour, minute = int(hour_text), int(minute_text)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    except (TypeError, ValueError):
        pass
    return None


def _next_job_run(job: ScheduledJob, now: datetime) -> datetime | None:
    if not job.enabled:
        return None
    if job.next_run_at and job.next_run_at > now:
        return job.next_run_at

    for offset in range(0, 40):
        day = now.date() + timedelta(days=offset)
        if not _job_day_allowed(job, day):
            continue

        if job.schedule_type == "interval":
            interval = max(int(job.interval_minutes or 0), 1)
            start_parts = _parse_hhmm(job.window_start) or (0, 0)
            end_parts = _parse_hhmm(job.window_end) or (23, 59)
            candidate = datetime.combine(day, time(*start_parts))
            window_end = datetime.combine(day, time(*end_parts))
            if candidate <= now:
                elapsed_minutes = max(0, int((now - candidate).total_seconds() // 60) + 1)
                candidate += timedelta(minutes=((elapsed_minutes + interval - 1) // interval) * interval)
            if candidate <= window_end:
                return candidate
            continue

        run_parts = _parse_hhmm(job.run_time)
        if run_parts is None:
            continue
        candidate = datetime.combine(day, time(*run_parts))
        if candidate > now:
            return candidate
    return None


def _approval_preview(row: AgentToolApproval) -> str:
    data = parse_json(row.arguments_json)
    if not isinstance(data, dict):
        return str(data or "")[:240]
    if row.tool_name == "ws_run_python":
        return f"执行脚本：{data.get('script_path') or '未指定'}"
    if row.tool_name in {"ws_write_file", "ws_edit_file"}:
        return f"修改文件：{data.get('path') or data.get('file_path') or '未指定'}"
    return json.dumps(data, ensure_ascii=False, default=str)[:240]


class SystemMixin:
    def _db_time(self, value: datetime | None) -> str | None:
        return db_timestamp(value, mysql=self.db.get_bind().dialect.name == "mysql")

    def _visible_event_clause(self, *, official_only: bool = False):
        visible = or_(Event.owner_user_id == self.owner_user_id, Event.owner_user_id.is_(None)) if self.owner_user_id is not None else True
        if not official_only:
            return visible
        return Event.event_id.not_like("demo-%") & Event.source_type.notin_(("demo", "sample")) & visible

    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "database": self.db.bind.url.render_as_string(hide_password=True) if self.db.bind else "",
            "user_version": 1,
            "journal_mode": "mysql",
            "integrity": "ok",
            "missing_tables": [],
            "event_count": self.db.scalar(select(func.count(Event.id))) or 0,
            "report_count": self.db.scalar(select(func.count(AgentReport.id))) or 0,
            "log_count": self.db.scalar(select(func.count(SystemLog.id))) or 0,
        }

    def dashboard(self, user_id: int | None = None) -> dict[str, Any]:
        now = _now_shanghai()
        from backend.app.plans.reports import dashboard_plan

        utc_now = now - timedelta(hours=8)
        clock = now if self.db.get_bind().dialect.name == "mysql" else utc_now
        day_start = datetime.combine(now.date(), time.min) - (now - clock)
        last_24h = clock - timedelta(hours=24)

        positions = self.positions()
        summary = self._dashboard_portfolio(positions)
        reports = self.reports(limit=20, official_only=True)
        risk_checks = self.risk_checks(limit=30, since=last_24h, until=clock)
        enriched_positions = self._dashboard_positions(
            positions, reports, risk_checks, total_asset=summary.get("total_asset")
        )
        market = self._dashboard_market()
        runtime = self._dashboard_runtime()
        approvals = self._dashboard_approvals(user_id, utc_now)
        risk_events = self._dashboard_risk_events(last_24h, clock)
        watch_count, watch_records = self.db.execute(
            select(func.count(func.distinct(WatchlistItem.symbol)), func.count(WatchlistItem.id))
            .where(WatchlistItem.status == "active", self._owner_clause(WatchlistItem))
        ).one()

        risk_counts = {"high": 0, "medium": 0, "low": 0}
        for level, total in self.db.execute(
            select(RiskCheck.risk_level, func.count())
            .where(RiskCheck.created_at.between(last_24h, clock), self._owner_clause(RiskCheck), official_risk())
            .group_by(RiskCheck.risk_level)
        ).all():
            risk_counts[_risk_level(level)] += int(total)

        scheduled_jobs = list(
            self.db.scalars(
                select(ScheduledJob)
                .where(
                    ScheduledJob.owner_user_id == self.owner_user_id,
                    ScheduledJob.enabled.is_(True),
                )
                .order_by(ScheduledJob.sort_order, ScheduledJob.id)
            ).all()
        )
        next_candidates = [
            (candidate, job)
            for job in scheduled_jobs
            if (candidate := _next_job_run(job, now)) is not None
        ]
        next_job = None
        if next_candidates:
            run_at, job = min(next_candidates, key=lambda item: item[0])
            next_job = {
                "job_key": job.job_key,
                "name": job.name,
                "run_at": _local_iso(run_at),
                "trading_day_only": job.trading_day_only,
                "digital_human_code": job.digital_human_code,
            }

        day_pnl = float(summary.get("day_pnl") or 0)
        day_base = float(summary.get("day_pnl_base") or 0)
        day_pnl_pct = round(day_pnl / day_base * 100, 2) if day_base > 0 else None
        market_updated_at = max(
            (item.get("updated_at") for item in market["items"] if item.get("updated_at")),
            default=None,
        )

        return {
            "title": "SixRabbits A股研究台",
            "market_status": _market_state(now)["label"],
            "market_state": _market_state(now),
            "server_time": _local_iso(now),
            "generated_at": _local_iso(now),
            "pipeline": ["数据源", "数据网关", "MySQL", "规则引擎", "Agent路由", "通知/日报"],
            "disclaimer": "仅供研究与复盘，不自动下单，不构成投资建议",
            "counts": {
                "open_positions": summary.get("holding_count") or 0,
                "watchlist": watch_count,
                "watchlist_records": watch_records,
                "l0_events": self.db.scalar(
                    select(func.count(Event.id)).where(Event.level == "L0", self._visible_event_clause(official_only=True))
                ) or 0,
                "reports": self.db.scalar(
                    select(func.count(AgentReport.id)).where(self._owner_clause(AgentReport), AgentReport.report_id.not_like("demo-%"))
                ) or 0,
                "high_risk_24h": risk_counts["high"],
                "pending_approvals": len(approvals),
                "running_jobs": len(runtime["running"]),
            },
            "portfolio": {
                **summary,
                "day_pnl_pct": day_pnl_pct,
            },
            "market": market,
            "plan_summary": dashboard_plan(self.db, self.owner_user_id, now.date().isoformat()),
            "risk_summary": {**risk_counts, "checked": bool(sum(risk_counts.values())), "since": self._db_time(last_24h)},
            "risk_events": risk_events,
            "risk_samples": [{"id": sample.id, "title": sample.finding, "created_at": self._db_time(sample.created_at)}
                             for sample in self.db.scalars(select(RiskCheck).where(
                                 self._owner_clause(RiskCheck), ~official_risk()
                             ).order_by(RiskCheck.created_at.desc()).limit(5))],
            "recent_events": self.events(limit=8),
            "positions": enriched_positions,
            "reports": reports[:5],
            "agents": self.agents(),
            "runtime": runtime,
            "approvals": approvals,
            "next_job": next_job,
            "data_freshness": {
                "positions": self._positions_price_freshness(enriched_positions),
                "market": market_updated_at,
                "risk": max((item.get("created_at") for item in risk_checks if item.get("created_at")), default=None),
                "reports": max((item.get("created_at") for item in reports if item.get("created_at")), default=None),
                "runs": max(
                    (
                        item.get("started_at")
                        for item in [*runtime["running"], *runtime["recent"]]
                        if item.get("started_at")
                    ),
                    default=None,
                ),
            },
            "today": {
                "reports": self.db.scalar(
                    select(func.count(AgentReport.id)).where(
                        AgentReport.created_at >= day_start,
                        AgentReport.report_id.not_like("demo-%"),
                        self._owner_clause(AgentReport),
                    )
                )
                or 0,
            },
            "logs": self.system_logs(limit=8),
        }

    def _dashboard_portfolio(self, positions: list[dict[str, Any]]) -> dict[str, Any]:
        accounts = list(
            self.db.scalars(
                select(PositionAccount)
                .where(
                    PositionAccount.status != "archived",
                    self._owner_clause(PositionAccount),
                )
                .order_by(PositionAccount.sort_order, PositionAccount.id)
            ).all()
        )

        # 工作台只读；取最新快照时保留清仓行，不改写已登记的总资产。
        latest_ids = select(func.max(PositionHoldingSnapshot.id)).where(
            self._owner_clause(PositionHoldingSnapshot),
            PositionHoldingSnapshot.account_id.in_([a.id for a in accounts]),
        ).group_by(PositionHoldingSnapshot.account_id, PositionHoldingSnapshot.symbol)
        snapshots = list(self.db.scalars(select(PositionHoldingSnapshot).where(
            PositionHoldingSnapshot.id.in_(latest_ids)
        ))) if accounts else []
        daily = day_results(self.db, snapshots)

        def account_sum(field: str) -> float | None:
            values = [getattr(account, field) for account in accounts]
            present = [float(value) for value in values if value is not None]
            return round(sum(present), 2) if present else None

        def total_asset_sum() -> float:
            return round(
                sum(
                    float(account.total_asset)
                    if account.total_asset is not None
                    else float(account.holding_market_value or 0)
                    for account in accounts
                ),
                2,
            )

        def position_sum(field: str) -> float | None:
            present = [float(row[field]) for row in positions if row.get(field) is not None]
            return round(sum(present), 2) if present else None

        holding_market_value = account_sum("holding_market_value")
        total_pnl = account_sum("total_pnl")
        day_pnl = round(sum(r.value or 0 for r in daily.values()), 2) if daily else account_sum("day_pnl")
        if holding_market_value is None:
            holding_market_value = position_sum("market_value")
        if total_pnl is None:
            total_pnl = position_sum("floating_pnl")
        if day_pnl is None:
            day_pnl = position_sum("day_pnl")

        open_symbols = {
            str(row.get("symbol"))
            for row in positions
            if row.get("status") == "open" and row.get("symbol")
        }
        return {
            "account_count": len(accounts),
            "total_asset": total_asset_sum(),
            "available_cash": account_sum("available_cash"),
            "holding_market_value": holding_market_value,
            "total_pnl": total_pnl,
            "day_pnl": day_pnl,
            "day_pnl_base": sum(r.base or 0 for r in daily.values()),
            "day_pnl_estimated": any(r.estimated for r in daily.values()) or any(
                row.get("day_pnl_estimated") for row in positions
            ),
            "holding_count": len(open_symbols),
            "fund_updated_at": max(
                (_local_iso(account.fund_updated_at) for account in accounts if account.fund_updated_at),
                default=None,
            ),
        }

    def _dashboard_positions(
        self,
        positions: list[dict[str, Any]],
        reports: list[dict[str, Any]],
        risk_checks: list[dict[str, Any]],
        total_asset: float | None = None,
    ) -> list[dict[str, Any]]:
        report_by_symbol: dict[str, dict[str, Any]] = {}
        for report in reports:
            symbol = report.get("symbol")
            if symbol and symbol not in report_by_symbol:
                report_by_symbol[symbol] = report

        risk_by_symbol: dict[str, dict[str, Any]] = {}
        for risk in risk_checks:
            symbol = risk.get("symbol")
            if symbol and symbol not in risk_by_symbol:
                risk_by_symbol[symbol] = risk

        result: list[dict[str, Any]] = []
        for position in positions:
            # 首页只看仍持有的；卖光/清仓的记录不再出现在“持仓与风险”里
            if position.get("status") != "open" or not float(position.get("position_quantity") or 0) > 0:
                continue
            row = dict(position)
            latest_price = row.get("latest_price")
            stop_price = row.get("stop_price")
            stop_distance = None
            if latest_price not in (None, 0) and stop_price is not None:
                stop_distance = round((float(latest_price) - float(stop_price)) / float(latest_price) * 100, 2)

            latest_risk = risk_by_symbol.get(str(row.get("symbol") or ""))
            risk_state = _position_risk_state(
                stop_distance=stop_distance,
                check_level=_risk_level(latest_risk.get("risk_level")) if latest_risk else "unchecked",
                floating_pnl_pct=row.get("floating_pnl_pct"),
            )

            day_pnl = row.get("day_pnl")
            market_value = row.get("market_value")
            day_base = float(row.get("day_pnl_base") or 0)
            # 仓位按当前市值 / 全部账户总资产实时算；快照里的 position_pct 是录入时的旧值，多数为空
            if market_value is not None and total_asset:
                row["position_pct"] = round(float(market_value) / float(total_asset) * 100, 2)
            row.update(
                {
                    "stop_distance_pct": stop_distance,
                    "day_pnl_pct": round(float(day_pnl) / day_base * 100, 2)
                    if day_pnl is not None and day_base > 0
                    else None,
                    "latest_research": report_by_symbol.get(str(row.get("symbol") or "")),
                    "latest_risk": latest_risk,
                    "risk_state": risk_state,
                }
            )
            result.append(row)
        # 按市值从大到小：仓位最重的排最前（原顺序按快照里过期的 position_pct）
        result.sort(key=lambda item: float(item.get("market_value") or 0), reverse=True)
        return result

    def _positions_price_freshness(self, positions: list[dict[str, Any]]) -> str | None:
        """“持仓行情”时间：取最近一次成功的价格同步与最新快照写入中较晚者。

        价格同步只改快照里的价格、不改 captured_at，只看快照时间会一直停在最后一次录入/交易。
        """
        candidates: list[datetime] = [
            datetime.fromisoformat(str(item["updated_at"]))
            for item in positions
            if item.get("updated_at")
        ]
        sync_job = self.db.scalar(
            select(ScheduledJob).where(ScheduledJob.job_kind == "position_price_sync").limit(1)
        )
        if sync_job is not None and sync_job.last_run_at and sync_job.last_status == "success":
            # 调度器按北京墙钟时间记 last_run_at
            candidates.append(sync_job.last_run_at.replace(tzinfo=SHANGHAI_TZ))
        candidates = [c if c.tzinfo else c.replace(tzinfo=SHANGHAI_TZ) for c in candidates]
        return max(candidates).isoformat() if candidates else None

    def _dashboard_market(self) -> dict[str, Any]:
        """按交易日合并两份本地日线，页面刷新不触发外部取数或写库。"""
        now = _now_shanghai()
        # 收盘前最新完整日线应属于上一交易日。优先采用交易所日历。
        end = now.date() if now.time() >= time(15) else now.date() - timedelta(days=1)
        calendar = dict(self.db.execute(select(MarketTradingCalendar.cal_date, MarketTradingCalendar.is_open)
            .where(MarketTradingCalendar.exchange == "SSE",
                   MarketTradingCalendar.cal_date.between((end - timedelta(days=30)).strftime("%Y%m%d"),
                                                          end.strftime("%Y%m%d")))).all())
        while not calendar.get(end.strftime("%Y%m%d"), _configured_trading_day(end)):
            end -= timedelta(days=1)
        expected = end.strftime("%Y%m%d")
        symbols = [symbol for symbol, _ in INDEX_SPECS]
        histories = {symbol: {} for symbol in symbols}
        # 相同交易日优先用指数专表，并排除未来日期与无收盘价记录。
        for table, change in ((DailyBar, DailyBar.change_pct), (IndexDailyBar, IndexDailyBar.pct_chg)):
            day = func.replace(table.trade_date, "-", "")
            ranked = select(
                table.symbol, day.label("day"), table.close, change.label("change_pct"),
                table.source, table.created_at,
                func.row_number().over(partition_by=table.symbol, order_by=(day.desc(), table.id.desc())).label("rn"),
            ).where(table.symbol.in_(symbols), table.close.is_not(None),
                    day <= expected).subquery()
            for row in self.db.execute(select(ranked).where(ranked.c.rn <= 28).order_by(ranked.c.rn.desc())).mappings():
                if len(row["day"]) == 8 and row["day"].isdigit():
                    histories[row["symbol"]][row["day"]] = row
        items = []
        for symbol, name in INDEX_SPECS:
            history = histories[symbol]
            days = sorted(history)[-14:]
            latest = history[days[-1]] if days else None
            state = "missing" if not latest else "stale" if days[-1] < expected else "current"
            items.append({
                "symbol": symbol, "name": name, "freshness": state,
                "price": latest["close"] if latest else None,
                "change_pct": latest["change_pct"] if latest else None,
                "trade_date": days[-1] if latest else None,
                "source": latest["source"] if latest else None,
                "updated_at": self._db_time(latest["created_at"]) if latest else None,
                "sparkline": [float(history[d]["close"]) for d in days],
            })
        return {"source": "指数日线", "expected_date": expected, "items": items}

    def _dashboard_runtime(self) -> dict[str, list[dict[str, Any]]]:
        base = select(JobRun, ScheduledJob.name, ScheduledJob.digital_human_code).outerjoin(
            ScheduledJob, ScheduledJob.job_key == JobRun.job_key
        ).where(JobRun.owner_user_id == self.owner_user_id)
        running_rows = self.db.execute(
            base.where(JobRun.status == "running").order_by(desc(JobRun.started_at)).limit(4)
        ).all()
        recent_rows = self.db.execute(
            base.where(JobRun.status != "running")
            .order_by(desc(JobRun.started_at), desc(JobRun.id))
            .limit(4)
        ).all()

        def out(row: Any) -> dict[str, Any]:
            run, name, digital_human_code = row
            return {
                "run_id": run.run_id,
                "job_key": run.job_key,
                "name": name or run.job_key,
                "digital_human_code": digital_human_code,
                "trigger_type": run.trigger_type,
                "status": run.status,
                "started_at": _local_iso(run.started_at),
                "finished_at": _local_iso(run.finished_at),
                "duration_ms": run.duration_ms,
                "report_id": run.report_id,
                "output_preview": run.output_preview,
                "error": run.error,
            }

        return {
            "running": [out(row) for row in running_rows],
            "recent": [out(row) for row in recent_rows],
        }

    def _dashboard_approvals(self, user_id: int | None, now: datetime) -> list[dict[str, Any]]:
        if user_id is None:
            return []
        rows = self.db.execute(
            select(AgentToolApproval, AiChatSession.title)
            .outerjoin(AiChatSession, AiChatSession.id == AgentToolApproval.session_id)
            .where(
                AgentToolApproval.user_id == user_id,
                AgentToolApproval.status == "pending",
                AgentToolApproval.expires_at > now,
            )
            .order_by(desc(AgentToolApproval.created_at))
            .limit(10)
        ).all()
        return [
            {
                "approval_id": row.approval_id,
                "session_id": row.session_id,
                "session_title": session_title,
                "tool": row.tool_name,
                "display_name": row.display_name,
                "risk_level": row.risk_level,
                "arguments_preview": _approval_preview(row),
                "status": row.status,
                "expires_at": _utc_iso(row.expires_at),
                "created_at": _utc_iso(row.created_at),
            }
            for row, session_title in rows
        ]

    def _dashboard_risk_events(self, since: datetime, until: datetime) -> list[dict[str, Any]]:
        risk_rows = self.db.execute(
            select(RiskCheck, Instrument.name.label("symbol_name"))
            .outerjoin(Instrument, Instrument.symbol == RiskCheck.symbol)
            .where(self._owner_clause(RiskCheck), official_risk(), RiskCheck.created_at.between(since, until))
            .order_by(desc(RiskCheck.created_at))
            .limit(30)
        ).all()
        event_rows = self.db.execute(
            select(Event, Instrument.name.label("symbol_name"))
            .outerjoin(Instrument, Instrument.symbol == Event.symbol)
            .where(self._visible_event_clause(official_only=True), Event.created_at.between(since, until))
            .order_by(desc(Event.created_at))
            .limit(6)
        ).all()
        items = [
            {
                "kind": "risk",
                "id": str(row.id),
                "level": _risk_level(row.risk_level),
                "symbol": row.symbol,
                "symbol_name": symbol_name,
                "title": row.finding,
                "summary": row.required_action,
                "created_at": self._db_time(row.created_at),
            }
            for row, symbol_name in risk_rows
        ]
        items.extend(
            {
                "kind": "event",
                "id": row.event_id,
                "level": _risk_level(row.level),
                "symbol": row.symbol,
                "symbol_name": symbol_name,
                "title": row.title,
                "summary": row.summary,
                "created_at": self._db_time(row.created_at),
            }
            for row, symbol_name in event_rows
        )
        return sorted(items, key=lambda item: item.get("created_at") or "", reverse=True)

    def events(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.db.execute(
            select(Event, Instrument.name.label("symbol_name"))
            .outerjoin(Instrument, Instrument.symbol == Event.symbol)
            .where(self._visible_event_clause())
            .order_by(case((Event.level == "L0", 0), (Event.level == "L1", 1), else_=2), desc(Event.created_at))
            .limit(limit)
        ).all()
        return [self._event_out(event, symbol_name) for event, symbol_name in rows]

    def event_detail(self, event_id: str) -> dict[str, Any] | None:
        row = self.db.execute(
            select(Event, Instrument.name.label("symbol_name"))
            .outerjoin(Instrument, Instrument.symbol == Event.symbol)
            .where(Event.event_id == event_id, self._visible_event_clause())
        ).first()
        if row is None:
            return None

        event, symbol_name = row
        result = self._event_out(event, symbol_name)
        result["evidence"] = [
            {
                "evidence_type": item.evidence_type,
                "source_table": item.source_table,
                "source_id": item.source_id,
                "content": item.content,
                "created_at": self._db_time(item.created_at),
            }
            for item in self.db.scalars(
                select(EventEvidence).where(EventEvidence.event_id == event.id).order_by(desc(EventEvidence.created_at))
            )
        ]
        result["reports"] = [
            {
                "report_id": item.report_id,
                "agent_name": item.agent_name,
                "title": item.title,
                "conclusion": item.conclusion,
                "action_suggestion": item.action_suggestion,
                "created_at": self._db_time(item.created_at),
            }
            for item in self.db.scalars(
                select(AgentReport)
                .where(
                    AgentReport.event_id == event.event_id,
                    self._owner_clause(AgentReport),
                )
                .order_by(desc(AgentReport.created_at))
            )
        ]
        return result

    def system_logs(
        self, limit: int = 100, module: str | None = None, level: str | None = None
    ) -> list[dict[str, Any]]:
        query = select(SystemLog)
        if module:
            query = query.where(SystemLog.module == module)
        if level:
            query = query.where(SystemLog.level == level.upper())
        rows = self.db.scalars(
            query.order_by(desc(SystemLog.created_at), desc(SystemLog.id)).limit(limit)
        ).all()
        return [system_log_out(row) for row in rows]

    def system_log_modules(self) -> list[str]:
        rows = self.db.scalars(select(SystemLog.module).distinct()).all()
        return sorted({str(r) for r in rows if r})

    def _event_out(self, event: Event, symbol_name: str | None) -> dict[str, Any]:
        return {
            "event_id": event.event_id,
            "level": event.level,
            "is_sample": event.event_id.startswith("demo-") or event.source_type in ("demo", "sample"),
            "event_type": event.event_type,
            "symbol": event.symbol,
            "symbol_name": symbol_name,
            "title": event.title,
            "summary": event.summary,
            "facts": parse_json(event.facts_json),
            "source_type": event.source_type,
            "status": event.status,
            "created_at": self._db_time(event.created_at),
            "updated_at": self._db_time(event.updated_at),
        }
