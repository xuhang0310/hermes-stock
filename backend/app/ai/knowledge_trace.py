"""只记录实际返回的切块。引用必须能回查到本人同一轮回答里的完整引用标记。"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select, update

from backend.app.core.applog import get_logger
from backend.app.core.models import AgentRun, AiChatMessage, AiChatSession, Document, DocumentChunk, KnowledgeHit
from backend.app.data._helpers import db_timestamp

logger = get_logger("knowledge")


def reference(doc_id: int, chunk_id: int) -> str:
    return f"[知识库:{doc_id}#{chunk_id}]"


def record_hits(db, hits, *, user_id: int, run_id: str | None = None) -> None:
    """检索接口专用的短会话。只存标识和时刻，不存查询、正文和回答。"""
    if not user_id or not hits:
        return
    try:
        wanted = {(h["doc_id"], h["chunk_id"]) for h in hits}
        pairs = db.execute(select(DocumentChunk.doc_id, DocumentChunk.id)
            .join(Document, Document.id == DocumentChunk.doc_id)
            .where(DocumentChunk.id.in_([chunk for _, chunk in wanted]),
                   Document.doc_type != "report", DocumentChunk.status == "indexed")).all()
        valid = [(doc, chunk) for doc, chunk in pairs if (doc, chunk) in wanted]
        if not valid:
            return
        stamp = datetime.now(timezone.utc).replace(tzinfo=None)
        db.add_all(KnowledgeHit(user_id=user_id, run_id=run_id, doc_id=doc, chunk_id=chunk, retrieved_at=stamp)
                   for doc, chunk in valid)
        db.execute(update(DocumentChunk).where(DocumentChunk.id.in_([chunk for _, chunk in valid]))
                   .values(hit_count=DocumentChunk.hit_count + 1))
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning("未能保存检索记录 (%s)", type(exc).__name__)


def trace_chunks(db, doc_id: int, user_id: int, chunks) -> dict:
    details = {chunk.id: {"retrievals": 0, "citations": 0, "last_retrieved_at": None,
                          "last_message_id": None, "last_cited_at": None, "last_run_id": None} for chunk in chunks}
    if not details:
        return details
    rows = db.execute(select(KnowledgeHit.chunk_id, KnowledgeHit.run_id, KnowledgeHit.retrieved_at)
        .where(KnowledgeHit.user_id == user_id, KnowledgeHit.doc_id == doc_id,
               KnowledgeHit.chunk_id.in_(details.keys()))
        .order_by(KnowledgeHit.id.desc())).all()
    runs = {}
    for chunk_id, run_id, at in rows:
        item = details[chunk_id]
        item["retrievals"] += 1
        if not item["last_retrieved_at"]:
            item["last_retrieved_at"] = at.replace(tzinfo=timezone.utc).isoformat()
        if run_id:
            runs.setdefault(run_id, set()).add(chunk_id)
    if not runs:
        return details
    answers = db.execute(select(AgentRun.run_id, AiChatMessage.id, AiChatMessage.created_at, AiChatMessage.content)
        .select_from(AgentRun).join(AiChatSession, AiChatSession.id == AgentRun.session_id)
        .join(AiChatMessage, AiChatMessage.id == AgentRun.result_message_id)
        .where(AgentRun.run_id.in_(runs.keys()), AgentRun.status == "completed",
               AiChatMessage.session_id == AgentRun.session_id, AiChatMessage.role == "assistant",
               AiChatSession.user_id == user_id, AgentRun.user_id == user_id)
        .order_by(AiChatMessage.id.desc()))
    for run_id, message_id, at, answer in answers:
        for chunk_id in runs[run_id]:
            if reference(doc_id, chunk_id) not in answer:
                continue
            item = details[chunk_id]
            item["citations"] += 1
            if not item["last_message_id"]:
                item.update(last_message_id=message_id, last_run_id=run_id,
                            last_cited_at=db_timestamp(at, mysql=db.get_bind().dialect.name == "mysql"))
    return details
