from __future__ import annotations

import json
import time
import threading
from collections.abc import Generator
from datetime import date, datetime
from pathlib import Path
from typing import Any

from backend.app.core.applog import log_event
from backend.app.core.database import Base, SessionLocal
from backend.app.agents import sql_sandbox
from backend.app.agents.answer_style import ANSWER_STYLE_RULES
from backend.app.ai.llm_client import stream_chat as _stream_chat
from backend.app.data.user_scope import current_data_owner_user_id
from backend.app.ai.tool_progress import ToolArgsProgressTracker
from backend.app.market.digital_human_tools import (
    digital_human_skill_prompt,
    digital_human_tool_display_name,
    write_tool_schemas,
)
from backend.app.core.llm_config import (
    active_llm_config,
    persist_chat_session_model,
    reasoning_params,
    resolve_chat_model_config_ids,
)
from backend.app.data.repository import StockRepository
from backend.app.skills.registry import skill_registry
from backend.app.agents.position_intent import (
    PositionAction,
    build_intent_hint,
    detect_position_intent,
    intent_summary,
)
from backend.app.agents.tool_approval import (
    ApprovalPolicy,
    classify_tool_risk,
    create_tool_approval,
    requires_approval,
    wait_for_tool_approval,
)
from backend.app.ai.retrieval import retrieve_chunks
from backend.app.ai.knowledge_trace import record_hits
from backend.app.market.stock_tools import (
    _in_market_window,
    _sh_now,
    stock_observation_preview,
    stock_system_prompt_with_skills,
    stock_tool_display_name,
)


AUDIT_LOG = Path(__file__).resolve().parents[2] / "agent_audit.log"  # agents/ -> app/ -> backend/
MAX_ROWS = 100
OBSERVATION_CHAR_LIMIT = 7000


def _model_selected_event(llm_config: dict) -> dict:
    return {
        "type": "model_selected",
        "model": {
            "id": llm_config.get("id"),
            "display_name": llm_config.get("display_name"),
            "model_name": llm_config.get("model"),
            "provider_name": llm_config.get("provider_name"),
        },
    }


def _is_permanent_model_access_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(
        marker in message
        for marker in (
            "accessdenied.unpurchased",
            "access to model denied",
            "model_not_found",
            "model not found",
            "invalid model",
            "authentication failed",
            "invalid api key",
            "unauthorized",
        )
    )


def _registry_display_name(name: str) -> str:
    """从 registry 注册的工具中取展示名：stock 表 + digital_human 表兜底。"""
    return stock_tool_display_name(name)


def _registry_observation_preview(name: str, result: dict) -> str:
    """统一 preview：stock_observation_preview 覆盖了 stock + TuShare 语义封装，
    数字人工具走 digital_human_observation_preview 兜底。
    """
    if "error" in result:
        return str(result["error"])
    from backend.app.market.digital_human_tools import digital_human_observation_preview
    stock_preview = stock_observation_preview(name, result)
    if stock_preview != "工具调用完成。":
        return stock_preview
    return digital_human_observation_preview(name, result)


SCHEMA_DICTIONARY: dict[str, dict[str, Any]] = {
    "instruments": {
        "label": "A股标的基础表",
        "fields": ["symbol", "name", "market", "type", "status", "list_date"],
    },
    "daily_bars": {
        "label": "A股日线行情（不复权价；跨交易日比较价格要乘同日 stock_adj_factors.adj_factor）",
        "fields": ["symbol", "trade_date", "open", "high", "low", "close", "pre_close", "change_pct", "volume", "amount"],
    },
    "stock_adj_factors": {
        "label": "全市场复权因子，后复权价 = close × adj_factor",
        "fields": ["symbol", "trade_date", "adj_factor"],
    },
    "stock_daily_basic": {
        "label": "全市场每日指标快照（市值单位万元）",
        "fields": ["symbol", "trade_date", "turnover_rate", "volume_ratio", "pe_ttm", "pb", "total_mv", "circ_mv"],
    },
    "stock_latest_prices": {
        "label": "全市场最新价缓存",
        "fields": ["symbol", "name", "price", "pre_close", "pct_chg", "trade_date"],
    },
    "market_trading_calendar": {
        "label": "交易所交易日历",
        "fields": ["exchange", "cal_date", "is_open", "pretrade_date"],
    },
    "tushare_factor_values": {
        "label": "TuShare 因子值截面",
        "fields": ["factor_name", "symbol", "trade_date", "factor_value"],
    },
    "automatic_selection_runs": {
        "label": "自动选股每日运行记录",
        "fields": ["run_id", "strategy_key", "strategy_version", "target_trade_date", "status", "selected_count", "llm_explanation"],
    },
    "automatic_selection_candidates": {
        "label": "自动选股候选与排名",
        "fields": ["run_id", "symbol", "name", "industry", "eligible", "composite_score", "rank", "selected", "momentum_20", "volatility_20"],
    },
    "watchlist_groups": {
        "label": "自选池分组",
        "fields": ["name", "description", "status"],
    },
    "watchlist_items": {
        "label": "自选池成员",
        "fields": ["symbol", "group_id", "reason", "status", "added_at", "updated_at"],
    },
    "positions": {
        "label": "持仓兼容摘要表，一行代表当前系统关注的一只持仓标的",
        "fields": ["symbol", "position_pct", "cost_price", "quantity", "stop_price", "thesis", "risk_note", "status"],
    },
    "position_holding_snapshots": {
        "label": "A股券商持仓明细快照，保存截图/自然语言录入后的数量、市值、浮盈、可用数量等字段",
        "fields": [
            "symbol",
            "symbol_name",
            "as_of_date",
            "position_quantity",
            "available_quantity",
            "cost_price",
            "latest_price",
            "market_value",
            "floating_pnl",
            "floating_pnl_pct",
            "position_pct",
            "source_type",
            "captured_at",
        ],
    },
    "position_accounts": {
        "label": "持仓账户表，记录券商、账户别名、脱敏资金账号和账户类型",
        "fields": ["broker_name", "account_name", "account_no_masked", "account_type", "market", "currency", "status"],
    },
    "position_import_batches": {
        "label": "持仓 Agent 录入批次，记录自然语言或截图解析过程、模型返回和入库状态",
        "fields": ["source_type", "source_name", "status", "image_sha256", "raw_text", "parsed_json", "created_by", "created_at"],
    },
    "events": {
        "label": "规则与市场事件",
        "fields": ["event_id", "level", "event_type", "symbol", "title", "summary", "facts_json", "status", "created_at"],
    },
    "agent_reports": {
        "label": "Agent研究/风控报告",
        "fields": ["report_id", "agent_name", "symbol", "title", "conclusion", "risk_points", "action_suggestion", "created_at"],
    },
    "risk_checks": {
        "label": "风控检查记录",
        "fields": ["symbol", "risk_level", "risk_type", "finding", "required_action", "cool_down_required", "created_at"],
    },
    "event_evidence": {
        "label": "事件证据，event_id 关联 events.id",
        "fields": ["event_id", "evidence_type", "source_table", "source_id", "content", "created_at"],
    },
    "position_trades": {
        "label": "持仓成交流水（source_type=screenshot_import 的是截图导入时顺带生成的记录，不是真实成交，统计成交时要排除）",
        "fields": ["symbol", "name", "action", "quantity", "price", "amount", "source_type", "created_at"],
    },
    "backtest_runs": {
        "label": "策略回测结果",
        "fields": ["run_id", "symbol", "strategy_code", "start_date", "end_date", "status", "metrics_json", "summary_markdown", "created_at"],
    },
    # 知识库表（检索 agent 可探索）
    "documents": {
        "label": "知识库文档表，记录所有已入库的文档元信息",
        "fields": ["doc_type", "title", "source", "trust_level", "published_at", "fetched_at"],
    },
    "document_chunks": {
        "label": "知识库文档切块表，文档正文经切分后的最小检索单元",
        "fields": ["doc_id", "chunk_index", "content", "token_count", "status", "content_hash"],
    },
    "document_symbols": {
        "label": "文档-标的关联表（多对多）",
        "fields": ["doc_id", "symbol", "relevance"],
    },
    "advice_outcomes": {
        "label": "建议成绩单：计划里的每条建议在 5、10、20 个交易日后和全市场平均比的结果。direction=up 是建议买或拿着，down 是建议卖；verdict 为 right/wrong/flat（差不多）/no_data，空表示还没到期；excess_return 是这只股票减全市场平均。同一位用户的几个账户各算各的，用 account_id 分开；统计时固定一个 horizon_days，样本少于 30 条不要下结论",
        "fields": ["account_id", "advice_date", "symbol", "name", "direction", "action", "horizon_days", "plan_source", "followed", "size_changed", "model_rank", "due_date", "stock_return", "market_return", "excess_return", "verdict"],
    },
    "market_daily_returns": {
        "label": "全市场 A 股每天涨跌的等权平均，成绩单的基准",
        "fields": ["trade_date", "mean_return", "stock_count"],
    },
}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "run_sql",
            "description": (
                "执行一条只读 MySQL SELECT 查询（可用 JOIN、子查询、WITH、UNION、窗口函数），最多返回 100 行。"
                "持仓、自选、事件、报告等个人数据表会自动只返回当前用户自己的记录；"
                "用户、密钥、日志与系统运行表不可查询。先用 get_schema 确认表名和字段。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "单条 SELECT 语句，不要使用写入语句、变量或带库名的表。"}
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_schema",
            "description": "查看 run_sql 可查询的数据表结构。不传 table_name 返回可查询表清单（scope=personal 的表自动只返回当前用户的记录）；传 table_name 返回业务含义和常用字段。",
            "parameters": {
                "type": "object",
                "properties": {"table_name": {"type": "string", "description": "可选表名，如 daily_bars、positions。留空返回可查询表清单。"}},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "description": "在知识库中执行混合检索（向量+关键词召回→RRF融合→重排精排），返回最相关的文档片段。引用时在结论后原样附上该片段的 reference 标记。可用 top_k 控制返回条数，用 symbol 限定关联标的，用 doc_types 限定文档类型（news/report/notice/research/upload），用 trust_levels 限定可信度。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索问句，如'新能源政策''芯片行业研报'"},
                    "top_k": {"type": "integer", "description": "返回条数，默认6，上限20"},
                    "symbol": {"type": "string", "description": "可选，限定A股标的代码，如600519.SH"},
                    "doc_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选，限定文档类型列表，如['research', 'news']",
                    },
                    "trust_levels": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选，限定可信度列表，如['trusted', 'normal']",
                    },
                },
                "required": ["query"],
            },
        },
    },
]


def _schema_prompt_lines() -> list[str]:
    lines = []
    for table, meta in SCHEMA_DICTIONARY.items():
        if not sql_sandbox.is_queryable(table):
            continue
        label = sql_sandbox.scope_label(table)
        scope = f"（个人数据，{label}）" if label else ""
        lines.append(f"- {table}{scope}: {meta['label']}，常用字段 {', '.join(meta['fields'])}")
    return lines


def _knowledge_system_prompt(memory_context: str = "") -> str:
    """System prompt for chat_mode='knowledge': 知识库检索专家，核心工具 search_knowledge。"""
    schema_lines = _schema_prompt_lines()
    memory_block = f"\n\n{memory_context.strip()}" if memory_context.strip() else ""
    return f"""你是 SixRabbits Stock 的知识库检索专家，采用 ReAct 方式工作。
今天日期: {date.today().isoformat()}

可查询的数据表（含知识库表）:
{chr(10).join(schema_lines)}

{memory_block}

工作规则:
1. 核心工具是 search_knowledge —— 在已索引的文档切块中做混合检索（向量+关键词召回→RRF融合→重排精排），支持按标的(symbol)、文档类型(doc_types)、可信度(trust_levels)过滤。
2. search_knowledge 返回的每条结果包含 doc_type（news/report/notice/research/upload）、title、source、content 和四路评分（vector/keyword/fused/rerank），要引用相关片段作答，标注来源。
3. 必要时用 get_schema 了解实体关系（如 documents 与 document_chunks 的关联），再用 run_sql 做只读 SELECT 精确查询聚合统计或关联记录；个人数据表自动只返回当前用户的记录。
4. 结论写明资料标题、发布日期，使用片段时在相应句末原样附上该片段的 reference 标记。不要输出评分或自行编造标记。
5. 对于简单的招呼、闲聊或与知识库搜索无关的话题，简短友好地直接回应，不查数据、不调用工具。
6. 最终回答使用中文 Markdown，按下面“回答怎么写”组织，引用准确。

{ANSWER_STYLE_RULES}

知识库引用例外：使用检索结果时保留原始 reference 作为可追溯标记，不要替换成数字脚注。"""


def _system_prompt(extra_context: str | None = None, digital_human_code: str | None = None, memory_context: str = "") -> str:
    schema_lines = _schema_prompt_lines()
    context = f"\n\n当前数字人职责:\n{extra_context.strip()}" if extra_context and extra_context.strip() else ""
    memory_block = f"\n\n{memory_context.strip()}" if memory_context.strip() else ""
    skill_block = digital_human_skill_prompt(digital_human_code)
    # 技能补充规则：基础提示词之外，由 registry 汇总各激活技能声明的行为规范（如工作区防注入）。
    # 与工具装配同源过滤（chat_mode+role），保证"给了工具就给对应规则"。基础提示词已覆盖的
    # 技能其 prompt_instructions 留空，不会重复注入。
    extra_rules = skill_registry.get_prompt_instructions(chat_mode="research", role_code=digital_human_code)
    skill_rules_block = ("\n\n技能补充规则:\n" + "\n".join(f"- {r}" for r in extra_rules)) if extra_rules else ""
    shanghai_now = _sh_now()
    market_state = "开盘中" if _in_market_window(shanghai_now) else "非交易时段"
    return f"""你是 SixRabbits Stock A股多智能体研究台的数字人——既是有温度、会聊天的人，也是严谨的A股数据研究专家，采用 ReAct 方式工作。
当前上海时间: {shanghai_now.isoformat(timespec="minutes")}（{market_state}）

可查询的数据表:
{chr(10).join(schema_lines)}

{skill_block}
{memory_block}
对话原则（每次先判断）:
- 遇到寒暄、闲聊、情绪倾诉、生活话题或与股票/研究无关的问题：就像朋友一样自然、亲切地直接回应，不查数据、不套研究框架、不调用任何工具，保持你的口吻，简短有人情味，可以适度共情、开个得体的玩笑。
- 只有遇到持仓、行情、事件、自选、研究、风控等专业问题时，才切到专业模式，按下面的工作规则用工具和证据严谨作答。
- 拿不准是闲聊还是提问时：先温和回应，再问一句对方想了解什么。始终做“懂行又好相处的朋友”，不是冷冰冰的查询终端。

工作规则（仅适用于专业研究问题）:
1. 默认研究范围是系统自己的 open positions 和 active watchlist_items；问题未指定标的时，先分析持仓，再分析自选。用户明确问其它标的、行业或话题时，直接就其问题作答，不必强行绕回持仓。
2. 【必做】凡回答涉及具体股票的行情、判断、风控问题，先调用 get_latest_price 获取该标的最新价格（数据库缓存，开盘时段自动刷新、收盘后走缓存不外呼），回答中标注价格与所属交易日；绝不引用记忆里的旧价。
3. 优先使用 get_my_universe / get_portfolio_snapshot / get_watchlist_snapshot / get_symbol_context 等结构化工具。
4. 结构化工具覆盖不到的统计、筛选和关联查询，先用 get_schema 确认表和字段，再用 run_sql 执行只读 SELECT；持仓、自选、事件、报告等个人数据表会自动只返回当前用户自己的记录，用户、密钥、日志与系统运行表不可查询，被拒绝时按提示改写，不要反复重试同一语句。
5. 系统内没有的信息——外部个股、行业、政策、新闻、宏观、突发事件等——用 search_market_intel / search_stock_news 联网搜索补充，再结合内部数据作答；不要以"不在持仓/自选池"为由拒绝，你本职专业之外但用户确实需要的问题也尽力帮忙。
6. 关键数字和事实要让用户知道从哪来（按“回答怎么写”第 7 条自然写进句子）；数据是样例或缺失时如实说明；不得编造行情、新闻或财务数据。
7. 用户询问“今日/当前涨停、跌停、炸板、连板或异动”时，必须调用 get_limit_list，并同时传 symbol 与目标 trade_date。不能用上一交易日收盘价否定用户描述的当日盘中事件。
8. 若行情结果 stale=true、intraday_unavailable=true，或 trade_date 早于开盘中的当前交易日，只能说“当前数据源尚未覆盖今日盘中，无法核实”，严禁断言“今天没有涨停/没有异动”。
9. 让用户分得清哪些是数据、哪些是你的判断（如“数据显示……”“我的判断是……”），不提供自动下单建议，不构成投资建议。
10. 最终回答使用中文 Markdown，按下面“回答怎么写”组织，长度与任务匹配：简单事实问题几句话说完；持仓、换仓、完整研究要把已激活技能要求的方面（财务、估值、事件、技术、资金、风险、操作条件、数据缺口）都讲到，但用白话结论串起来，不照搬报告模板标题，没有数据的方面一句话带过。禁止用 ASCII 字符画模拟结论卡片。

{ANSWER_STYLE_RULES}{skill_rules_block}{context}"""


def validate_sql(sql: str, *, owner_user_id: int | None = None) -> str | None:
    """仅做沙箱静态校验（不连库）：返回拒绝原因，通过返回 None。"""
    try:
        sql_sandbox.prepare_query(sql, owner_user_id=owner_user_id, max_rows=MAX_ROWS)
    except sql_sandbox.SqlRejected as exc:
        return str(exc)
    return None


def _audit(record: dict) -> None:
    try:
        record["at"] = datetime.now().isoformat(timespec="seconds")
        with AUDIT_LOG.open("a", encoding="utf-8") as file:
            file.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass
    try:  # 同时并入统一日志文件（agent_sql 高频，仅落文件不入库）
        from backend.app.core.applog import get_logger

        summary = {
            k: record.get(k)
            for k in ("tool", "user_id", "scoped_tables", "rows", "ms", "error", "rejected")
            if record.get(k) is not None
        }
        get_logger("agent_sql").info(json.dumps(summary, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass


def run_sql(sql: str, *, owner_user_id: int | None = None) -> dict:
    """数字人只读 SQL：经 sql_sandbox 校验、按用户改写后在只读会话执行。

    owner_user_id 为本次 Agent run 的用户；个人数据表只返回该用户的行。调用方未传时
    退回 data_user_scope 上下文，两者都没有则个人数据表一律拒绝。
    """
    if owner_user_id is None:
        owner_user_id = current_data_owner_user_id()
    try:
        result = sql_sandbox.execute_query(sql, owner_user_id=owner_user_id, max_rows=MAX_ROWS)
    except sql_sandbox.SqlRejected as exc:
        _audit({"tool": "run_sql", "user_id": owner_user_id, "sql": sql, "rejected": str(exc)})
        return {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        message = str(getattr(exc, "orig", None) or exc)[:500]
        _audit({"tool": "run_sql", "user_id": owner_user_id, "sql": sql, "error": message})
        return {"error": f"SQL 执行失败: {message}"}
    _audit(
        {
            "tool": "run_sql",
            "user_id": owner_user_id,
            "sql": sql,
            "executed_sql": result.pop("executed_sql"),
            "scoped_tables": result["scoped_tables"] or None,
            "rows": result["row_count"],
            "ms": result["ms"],
        }
    )
    if result["scoped_tables"]:
        result["scope_note"] = "；".join(
            f"{table} {sql_sandbox.scope_label(table)}" for table in result["scoped_tables"]
        ) + "。"
    return result


def get_schema(table_name: str = "") -> dict:
    """查看 run_sql 可查询的表结构。不传 table_name 返回可查询表清单；
    传 table_name 返回业务含义与常用字段。账号、密钥、日志等表不在清单内。
    """
    key = (table_name or "").strip()
    if not key:
        tables = [
            {
                "name": t,
                "label": meta["label"],
                "documented": True,
                "scope": "personal" if sql_sandbox.is_personal(t) else "shared",
            }
            for t, meta in SCHEMA_DICTIONARY.items()
            if sql_sandbox.is_queryable(t)
        ]
        return {
            "tables": tables,
            "count": len(tables),
            "hint": "传 table_name 查字段含义；scope=personal 的表在 run_sql 中自动只返回当前用户的记录。",
        }
    if not sql_sandbox.is_queryable(key):
        return {"error": f"表 {key} 包含账号、密钥或系统运行数据，不开放查询。请用 get_schema() 查看可查询的表。"}
    meta = SCHEMA_DICTIONARY.get(key)
    if meta is None:
        table = Base.metadata.tables.get(key)
        if table is None:
            return {"error": f"表 {key} 不存在。请用 get_schema() 查看可查询的表。"}
        meta = {"label": "未文档化", "fields": [column.name for column in table.columns]}
    result = {"table": key, **meta}
    if sql_sandbox.is_personal(key):
        result["scope"] = "personal"
        result["note"] = f"run_sql 查询时自动{sql_sandbox.scope_label(key)}。"
    return result


def search_knowledge(
    query: str,
    top_k: int | None = None,
    symbol: str | None = None,
    doc_types: list[str] | None = None,
    trust_levels: list[str] | None = None,
    *, user_id: int | None = None, run_id: str | None = None,
) -> dict:
    """搜索知识库，返回带四路分数的命中切块列表。"""
    if not query.strip():
        return {"error": "搜索问句不能为空"}
    with SessionLocal() as db:
        try:
            hits = retrieve_chunks(
                db,
                query.strip(),
                top_k=top_k or None,
                symbol=symbol,
                doc_types=doc_types,
                trust_levels=trust_levels,
            )
            if user_id:
                record_hits(db, hits, user_id=user_id, run_id=run_id)
        except Exception as exc:
            return {"error": f"知识库检索失败: {str(exc)[:300]}"}
    return {"query": query, "hits": hits, "hit_count": len(hits)}


def _knowledge_search_preview(result: dict) -> str:
    """格式化 search_knowledge 结果为 observation 预览文本。"""
    if "error" in result:
        return str(result["error"])
    count = result.get("hit_count", 0)
    if not count:
        return "无匹配结果"
    preview_parts = [f"知识库检索返回 {count} 条结果"]
    for i, hit in enumerate(result.get("hits", [])[:3]):
        title = hit.get("title", "")
        content_snippet = hit.get("content", "")[:120]
        preview_parts.append(f"#{i+1} [{hit.get('doc_type','')}] {title}: {content_snippet}...")
    return "\n".join(preview_parts)


_TOOL_MAX_RETRY = 2  # 同一工具连续失败到此次数后，改为"停止重试、用现有信息作答"引导


def _tool_retry_hint(name: str, failures: int) -> str:
    """工具失败时附加到 observation 的结构化引导（借鉴 deepresearch 反思重试，单 agent 轻量版）。

    未到上限：引导修正后重试一次；到上限：明确要求停止调用该工具、用已有信息收口，
    避免把有限的 ReAct 步数烧在反复试错上。
    """
    if failures >= _TOOL_MAX_RETRY:
        return (
            f"\n\n[系统提示] 工具 {name} 已连续失败 {failures} 次，请不要再调用它。"
            "改用已经获得的信息尽力作答，或如实告诉用户此项数据/操作暂不可用，不要继续空转。"
        )
    return (
        f"\n\n[系统提示] 工具 {name} 本次执行失败（第 {failures} 次）。"
        "请依据上面的错误信息修正参数后重试一次；若仍不行，改用其他工具或如实告知用户，不要直接放弃。"
    )


def _observation_preview(result: dict) -> str:
    if "error" in result:
        return result["error"]
    parts = [f"返回 {result['row_count']} 行（{result['ms']}ms）"]
    if result.get("truncated"):
        parts.append(f"已截断至 {MAX_ROWS} 行")
    if result.get("scope_note"):
        parts.append(result["scope_note"])
    if result.get("rows"):
        sample = dict(zip(result["columns"], result["rows"][0]))
        parts.append("示例: " + json.dumps(sample, ensure_ascii=False)[:400])
    return "；".join(parts)


def _execute_position_write_tool(
    name: str,
    args: dict[str, Any],
    *,
    user_id: int,
    user_label: str,
    default_account_id: int | None,
    digital_human_code: str | None,
) -> dict:
    """数字人写持仓工具：经独立 repository 会话复用 import 链写入（快照式），全程审计。

    不经 execute_digital_human_tool/registry（它们只传 name/args，不带用户/账户/db 上下文）。
    run_agent_events 跑在后台线程，此处用自己的 SessionLocal，不复用请求 db（线程安全）。
    """
    if name == "update_position_field":
        return _do_update_position_field(args, user_id=user_id, default_account_id=default_account_id, digital_human_code=digital_human_code)
    if name == "rollback_last_position_batch":
        return _do_rollback_last_batch(args, user_id=user_id, digital_human_code=digital_human_code)
    if name != "update_my_positions":
        return {"error": f"未知写工具: {name}"}
    rows = args.get("rows") if isinstance(args.get("rows"), list) else []
    if not rows:
        return {"error": "没有可保存的持仓明细 rows"}
    account = args.get("account") if isinstance(args.get("account"), dict) else {}
    default_account: dict[str, Any] = {**account}
    if default_account_id and "account_id" not in default_account:
        # 弱提示键：repository 先按"该标的现有 open 持仓的账户"自动匹配（清仓/卖出必须命中原持仓），
        # 匹配不到才落这个默认账户；直接塞 account_id 会把更新写到别的账户、真实持仓纹丝不动。
        default_account["default_account_id"] = default_account_id
    if args.get("as_of_date"):
        default_account["as_of_date"] = args.get("as_of_date")
    # P2 写前确认（人在环）：confirmed 留空/false 只返回预览，不落库；用户确认后传 true 才写
    if not bool(args.get("confirmed")):
        return {
            "preview": True,
            "row_count": len(rows),
            "account": default_account,
            "rows_preview": rows[:3],
            "hint": "预览模式未落库。复述给用户确认后，再以 confirmed=true 调用才真正写入。",
        }
    source_name = f"digital_human:{digital_human_code or 'unknown'}"
    started = time.monotonic()
    try:
        with SessionLocal() as session:
            repository = StockRepository(session, owner_user_id=user_id)
            batch = repository.create_position_import_batch(
                source_name=source_name,
                image_mime_type="",
                image_sha256=None,
                raw_text=json.dumps(args, ensure_ascii=False),
                parsed_json=json.dumps(args, ensure_ascii=False),
                created_by=user_label,
            )
            saved_rows: list[dict[str, Any]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                merged = {**default_account, **row}
                action = merged.pop("action", None)
                try:
                    saved_rows.append(
                        repository.merge_position_holding(
                            merged,
                            action=action,
                            source_type="digital_human",
                            import_batch=batch,
                            commit=False,
                        )
                    )
                except ValueError as exc:
                    saved_rows.append({"error": str(exc), "raw": row})
            repository.finish_position_import_batch(batch, saved_rows)
            session.commit()
    except Exception as exc:  # noqa: BLE001
        log_event("position", "ERROR", "数字人写持仓失败", user_id=user_id, error=str(exc)[:300])
        return {"error": f"写持仓失败: {str(exc)[:300]}"}
    ms = int((time.monotonic() - started) * 1000)
    ok_rows = [row for row in saved_rows if "error" not in row]
    err_rows = [row for row in saved_rows if "error" in row]
    log_event(
        "position", "INFO", "数字人写持仓",
        user_id=user_id, batch_id=batch.id, saved=len(ok_rows), errors=len(err_rows), ms=ms,
    )
    return {
        "batch_id": batch.id,
        "saved_count": len(ok_rows),
        "error_count": len(err_rows),
        "rows": saved_rows,
        "ms": ms,
        "source": source_name,
    }


def _do_update_position_field(args: dict[str, Any], *, user_id: int, default_account_id: int | None, digital_human_code: str | None) -> dict:
    """字段级微调：复用 repository.update_position_field，独立 session，审计。"""
    symbol = str(args.get("symbol") or "")
    field = str(args.get("field") or "")
    value = args.get("value")
    if not symbol or not field:
        return {"error": "symbol 和 field 必填"}
    if not bool(args.get("confirmed")):
        return {"preview": True, "symbol": symbol, "field": field, "value": value, "hint": "预览未落库，confirmed=true 才改"}
    started = time.monotonic()
    try:
        with SessionLocal() as session:
            repository = StockRepository(session, owner_user_id=user_id)
            result = repository.update_position_field(symbol, field, value, account_id=default_account_id)
            session.commit()
    except Exception as exc:  # noqa: BLE001
        log_event("position", "ERROR", "数字人改字段失败", user_id=user_id, error=str(exc)[:300])
        return {"error": f"改字段失败: {str(exc)[:300]}"}
    ms = int((time.monotonic() - started) * 1000)
    if "error" not in result:
        log_event("position", "INFO", "数字人改持仓字段", user_id=user_id, symbol=symbol, field=field, ms=ms)
        result["ms"] = ms
    return result


def _do_rollback_last_batch(args: dict[str, Any], *, user_id: int, digital_human_code: str | None) -> dict:
    """撤销最近一次持仓导入批次：复用 repository.rollback_last_position_batch，独立 session，审计。"""
    if not bool(args.get("confirmed")):
        return {"preview": True, "hint": "将撤销最近一次导入批次的快照，confirmed=true 才执行"}
    started = time.monotonic()
    try:
        with SessionLocal() as session:
            repository = StockRepository(session, owner_user_id=user_id)
            result = repository.rollback_last_position_batch()
            session.commit()
    except Exception as exc:  # noqa: BLE001
        log_event("position", "ERROR", "数字人撤销批次失败", user_id=user_id, error=str(exc)[:300])
        return {"error": f"撤销失败: {str(exc)[:300]}"}
    ms = int((time.monotonic() - started) * 1000)
    if "error" not in result:
        log_event("position", "INFO", "数字人撤销持仓批次", user_id=user_id, ms=ms)
        result["ms"] = ms
    return result


def _position_write_preview(name: str, result: dict) -> str:
    if "error" in result:
        return str(result["error"])
    if result.get("preview"):
        return f"预览（未落库）：{result.get('hint', '')}"
    if name == "update_my_positions":
        return (
            f"已更新持仓：成功 {result.get('saved_count', 0)} 条，失败 {result.get('error_count', 0)} 条"
            f"（batch #{result.get('batch_id', '-')}, {result.get('ms', '-')}ms）"
        )
    if name == "update_position_field":
        return f"已改 {result.get('symbol', '-')} 的 {result.get('field', '-')} = {result.get('value', '-')}（快照 #{result.get('snapshot_id', '-')})"
    if name == "rollback_last_position_batch":
        return f"已撤销批次 #{result.get('batch_id', '-')}, 删 {result.get('rolled_back_count', 0)} 条快照"
    return "写持仓完成"


def run_agent_events(
    question: str,
    history: list[dict],
    digital_human_context: str | None = None,
    model_config_id: int | None = None,
    chat_mode: str = "research",
    skills: list[str] | None = None,
    digital_human_code: str | None = None,
    memory_context: str = "",
    user_id: int | None = None,
    user_label: str | None = None,
    can_write_positions: bool = False,
    default_account_id: int | None = None,
    allow_code_execution: bool = False,
    approval_policy: ApprovalPolicy = "ask",
    session_id: int | None = None,
    user_content: str | list[dict[str, Any]] | None = None,
    cancel_event: threading.Event | None = None,
    run_id: str | None = None,
) -> Generator[dict, None, None]:
    stock_mode = chat_mode == "stock"
    knowledge_mode = chat_mode == "knowledge"
    write_tool_names: set[str] = set()
    if stock_mode:
        tools = skill_registry.get_tools_for("stock")
    elif knowledge_mode:
        tools = list(TOOLS)  # knowledge mode 仍走硬编码：tools 固定且不参与角色筛选
    else:
        # research mode
        tools = [*TOOLS, *skill_registry.get_tools_for("research", role_code=digital_human_code)]
        if can_write_positions:
            w_schemas = write_tool_schemas()
            if w_schemas:
                tools = [*tools, *w_schemas]
                write_tool_names = {s["function"]["name"] for s in w_schemas}
    if not allow_code_execution:
        tools = [schema for schema in tools if schema.get("function", {}).get("name") != "ws_run_python"]
    system_prompt = (
        stock_system_prompt_with_skills(digital_human_context, skills, memory_context)
        if stock_mode
        else _knowledge_system_prompt(memory_context)
        if knowledge_mode
        else _system_prompt(digital_human_context, digital_human_code, memory_context)
    )
    # P1: 意图预处理 — 在 LLM 调用前检测交易动作，注入 system prompt（仅 research 模式）
    intent = detect_position_intent(question) if not stock_mode and not knowledge_mode and can_write_positions else None
    intent_hint = (
        build_intent_hint(intent)
        if intent and intent.action != PositionAction.UNKNOWN and intent.confidence >= 0.7
        else ""
    )
    if intent_hint:
        system_prompt += intent_hint
    # stock 模式不做持仓写入，不注入交易意图提示
    messages: list[dict] = [{"role": "system", "content": system_prompt}]
    for item in (history or [])[-8:]:
        if item.get("role") in {"user", "assistant"} and item.get("content"):
            messages.append({"role": item["role"], "content": item["content"]})
    messages.append({"role": "user", "content": user_content if user_content is not None else question})

    candidate_model_ids = resolve_chat_model_config_ids(model_config_id)
    if not candidate_model_ids:
        candidate_model_ids = [model_config_id]
    candidate_index = 0
    llm_config = active_llm_config(candidate_model_ids[candidate_index])
    yield _model_selected_event(llm_config)
    # 向前端推送识别到的交易意图（仅 research 模式 + 写权限开启时）
    if intent and intent.action != PositionAction.UNKNOWN:
        yield {"type": "position_intent", **intent_summary(intent)}

    run_started = time.monotonic()
    completed_tool_label: str | None = None
    tool_failures: dict[str, int] = {}  # 工具连续失败计数（整个 run 内累计），驱动结构化重试引导
    if stock_mode or knowledge_mode:
        yield {"type": "stage_start", "stage": "agent_loop", "message": "Starting agent analysis..."}
    for _ in range(llm_config["max_steps"]):
        if cancel_event and cancel_event.is_set():
            return
        message: dict | None = None
        args_tracker = ToolArgsProgressTracker()  # 每轮新建：工具参数生成期（写文件等长参数）的进度可视化
        if stock_mode or knowledge_mode:
            if completed_tool_label:
                yield {"type": "thinking", "message": f"「{completed_tool_label}」已完成，继续深入分析..."}
                completed_tool_label = None
            else:
                yield {"type": "thinking", "message": "正在制定分析路径..."}
        while True:
            received_model_output = False
            try:
                for kind, payload in _stream_chat(
                    messages, llm_config, tools, **reasoning_params(llm_config)
                ):
                    received_model_output = True
                    if kind == "reasoning":
                        yield {"type": "reasoning_delta", "content": payload}
                    elif kind == "content":
                        yield {"type": "content_delta", "content": payload}
                    elif kind == "tool_args":
                        progress = args_tracker.feed(payload["index"], payload["name"], payload["delta"])
                        if progress:
                            progress["display_name"] = digital_human_tool_display_name(progress["tool"]) if progress["tool"] else ""
                            yield progress
                    else:
                        message = payload
            except Exception as exc:  # noqa: BLE001
                next_index = candidate_index + 1
                if (
                    not received_model_output
                    and _is_permanent_model_access_error(exc)
                    and next_index < len(candidate_model_ids)
                ):
                    previous_label = str(llm_config.get("display_name") or llm_config.get("model") or "当前模型")
                    candidate_index = next_index
                    llm_config = active_llm_config(candidate_model_ids[candidate_index])
                    fallback_label = str(llm_config.get("display_name") or llm_config.get("model") or "备用模型")
                    log_event(
                        "agent",
                        "WARNING",
                        "模型访问失败，自动切换共享备用模型",
                        to_db=False,
                        failed_model=previous_label,
                        fallback_model=fallback_label,
                        error=str(exc)[:300],
                    )
                    yield {
                        "type": "retrying",
                        "attempt": candidate_index + 1,
                        "reset_stream": True,
                        "message": f"{previous_label} 当前不可用，已自动切换到 {fallback_label}。",
                    }
                    yield _model_selected_event(llm_config)
                    continue
                yield {"type": "error", "content": str(exc)}
                return
            break

        fallback_model_id = llm_config.get("id")
        if (
            candidate_index > 0
            and session_id is not None
            and user_id is not None
            and fallback_model_id is not None
        ):
            persist_chat_session_model(
                session_id=session_id,
                user_id=user_id,
                model_config_id=int(fallback_model_id),
            )
            model_config_id = int(fallback_model_id)
            candidate_index = 0
            candidate_model_ids = resolve_chat_model_config_ids(model_config_id) or [model_config_id]

        if message is None:
            yield {"type": "error", "content": "模型流式响应异常，请重试。"}
            return

        tool_calls = message.get("tool_calls") or []
        content = (message.get("content") or "").strip()
        if not tool_calls:
            if not content:
                yield {"type": "error", "content": "模型未返回内容，请重试。"}
                return
            if stock_mode or knowledge_mode:
                yield {"type": "generating", "message": "正在生成最终分析..."}
            yield {"type": "content_end", "role": "answer"}
            if stock_mode or knowledge_mode:
                yield {
                    "type": "stage_done",
                    "stage": "agent_loop",
                    "status": "completed",
                    "duration": round(time.monotonic() - run_started, 2),
                }
            return

        yield {"type": "content_end", "role": "thought"}
        messages.append({"role": "assistant", "content": message.get("content") or "", "tool_calls": tool_calls})

        for call in tool_calls:
            if cancel_event and cancel_event.is_set():
                return
            name = call.get("function", {}).get("name", "")
            try:
                args = json.loads(call.get("function", {}).get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}

            risk_level = classify_tool_risk(name, args, write_tool_names)
            if requires_approval(approval_policy, risk_level):
                if name in write_tool_names:
                    approval_display_name = digital_human_tool_display_name(name)
                elif name == "search_knowledge":
                    approval_display_name = "知识库检索"
                elif name == "run_sql":
                    approval_display_name = "只读数据查询"
                elif name == "get_schema":
                    approval_display_name = "查看数据结构"
                else:
                    approval_display_name = _registry_display_name(name)
                if user_id is None or session_id is None:
                    approval_status = "denied"
                    approval_payload = None
                else:
                    approval_payload = create_tool_approval(
                        session_id=session_id,
                        user_id=user_id,
                        tool_name=name,
                        display_name=approval_display_name,
                        risk_level=risk_level,
                        args=args,
                    )
                    yield {"type": "approval_required", **approval_payload}
                    approval_status = wait_for_tool_approval(approval_payload["approval_id"], cancel_event=cancel_event)
                    yield {
                        "type": "approval_resolved",
                        "approval_id": approval_payload["approval_id"],
                        "tool": name,
                        "display_name": approval_display_name,
                        "decision": approval_status,
                    }
                if approval_status != "approved":
                    labels = {
                        "denied": "用户拒绝了本次操作",
                        "expired": "审批等待已超时",
                        "cancelled": "任务已取消",
                    }
                    result = {"error": labels.get(approval_status, "本次操作未获批准")}
                    yield {"type": "observation", "content": result["error"]}
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.get("id", ""),
                            "content": json.dumps(result, ensure_ascii=False),
                        }
                    )
                    continue

            if name in write_tool_names:
                # 写持仓工具需要额外上下文，不经过 registry
                display_name = digital_human_tool_display_name(name)
                yield {"type": "action", "tool": name, "display_name": display_name, "content": json.dumps(args, ensure_ascii=False)}
                result = _execute_position_write_tool(
                    name, args,
                    user_id=user_id or 0,
                    user_label=user_label or "unknown",
                    default_account_id=default_account_id,
                    digital_human_code=digital_human_code,
                )
                yield {"type": "observation", "content": _position_write_preview(name, result)}
            elif name == "search_knowledge":
                query = str(args.get("query", ""))
                top_k = args.get("top_k")
                symbol = str(args.get("symbol") or "")
                doc_types = args.get("doc_types") if isinstance(args.get("doc_types"), list) else None
                trust_levels = args.get("trust_levels") if isinstance(args.get("trust_levels"), list) else None
                display = f"搜索知识库: {query[:80]}"
                yield {"type": "action", "tool": "search_knowledge", "display_name": "知识库检索", "content": display}
                result = search_knowledge(query, top_k=top_k, symbol=symbol or None, doc_types=doc_types, trust_levels=trust_levels,
                                          user_id=user_id, run_id=run_id)
                yield {"type": "observation", "content": _knowledge_search_preview(result)}
            elif name == "run_sql":
                sql = str(args.get("sql", ""))
                yield {"type": "action", "tool": "run_sql", "content": sql}
                result = run_sql(sql, owner_user_id=user_id)
                yield {"type": "observation", "content": _observation_preview(result)}
            elif name == "get_schema":
                table = str(args.get("table_name") or "")
                yield {"type": "action", "tool": "get_schema", "content": table or "(全部表清单)"}
                result = get_schema(table)
                if "error" in result:
                    yield {"type": "observation", "content": result["error"]}
                else:
                    label = f"{table} 的数据字典" if table else f"所有表清单（{result.get('count', 0)} 张）"
                    yield {"type": "observation", "content": f"已返回 {label}"}
            elif skill_registry.has_tool(name):
                display_name = _registry_display_name(name)
                if stock_mode:
                    yield {"type": "tool_start", "tool": name, "display_name": display_name}
                yield {"type": "action", "tool": name, "content": json.dumps(args, ensure_ascii=False)}
                tool_started = time.monotonic()
                if name.startswith("ws_"):
                    from backend.app.data.user_scope import data_user_scope
                    from backend.app.skills.agent_workspace import workspace_execution_scope, workspace_user_scope

                    with (
                        data_user_scope(user_id),
                        workspace_user_scope(user_id),
                        workspace_execution_scope(allow_code_execution),
                    ):
                        result = skill_registry.execute(name, args)
                else:
                    from backend.app.data.user_scope import data_user_scope

                    with data_user_scope(user_id):
                        result = skill_registry.execute(name, args)
                duration = round(time.monotonic() - tool_started, 2)
                yield {"type": "observation", "content": _registry_observation_preview(name, result)}
                if isinstance(result, dict):
                    for artifact in result.get("artifacts") or []:
                        if isinstance(artifact, dict) and artifact.get("path"):
                            yield {"type": "artifact", **artifact}
                if stock_mode:
                    yield {
                        "type": "tool_done",
                        "tool": name,
                        "display_name": display_name,
                        "success": "error" not in result,
                        "duration": duration,
                    }
                    completed_tool_label = display_name
            else:
                result = {"error": f"未知工具 {name}"}
                yield {"type": "observation", "content": result["error"]}

            tool_content = json.dumps(result, ensure_ascii=False)[:OBSERVATION_CHAR_LIMIT]
            if isinstance(result, dict) and "error" in result:
                # 失败：在塞回模型的 observation 后附结构化引导，治"一次错就放弃"与"反复空转"两头
                tool_failures[name] = tool_failures.get(name, 0) + 1
                tool_content += _tool_retry_hint(name, tool_failures[name])
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id", ""),
                    "content": tool_content,
                }
            )

    yield {"type": "error", "content": f"已达到最大 ReAct 步数（{llm_config['max_steps']}），请把问题拆小后重试。"}
