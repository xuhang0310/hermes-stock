from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from backend.app.ai import ai_api as api
from backend.app.core.database import Base
from backend.app.core.models import AgentRun, AiChatMessage, AiChatSession, Document, DocumentChunk


def context(owner=7):
    return SimpleNamespace(user=SimpleNamespace(id=owner))


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for i, kind in enumerate(("news", "report", "notice"), 1):
            session.add(Document(id=i, doc_type=kind, title=f"标题{i}", source="来源",
                                 published_at=datetime(2026, 12, 14, 15, 48, 29),
                                 fetched_at=datetime(2026, 12, 14, 8, 0, 46)))
            session.add(DocumentChunk(id=10+i, doc_id=i, content="内容", vector_id=str(i),
                                      status="disabled" if i == 3 else "indexed"))
        session.commit()
        yield session
    engine.dispose()


def test_stats_and_current_page_use_the_same_shared_documents(db):
    with patch.object(api.rag_ingest, "vector_store_status", return_value={"count": 1, "healthy": True, "error": ""}):
        stats = api.knowledge_stats(db, context())
    page = api.knowledge_documents(None, None, None, 1, 20, db, context())
    assert stats["documents"] == page["total"] == 2
    assert stats["indexed_docs"] == stats["searchable_chunks"] == 1
    assert stats["chunks"] == 2
    assert [r["status"] for r in page["items"]] == ["disabled", "indexed"]
    assert api.knowledge_document_chunks(2, db, context()) == []
    assert page["items"][1]["published_at"] == "2026-12-14T15:48:29+08:00"
    assert page["items"][1]["fetched_at"] == "2026-12-14T08:00:46+00:00"
    assert api.knowledge_documents(None, None, "#1", 1, 20, db, context())["total"] == 1


def test_trace_needs_a_same_run_explicit_reference_and_same_owner(db):
    from backend.app.ai.knowledge_trace import record_hits
    session = AiChatSession(user_id=7, title="测试")
    db.add(session)
    db.flush()
    message = AiChatMessage(session_id=session.id, role="assistant", content="未引用，不能靠标题1判定")
    db.add(message)
    db.flush()
    db.add(AgentRun(run_id="demo", user_id=7, session_id=session.id, request_json="{}",
                    status="completed", result_message_id=message.id))
    db.commit()
    hit = {"doc_id": 1, "chunk_id": 11}
    record_hits(db, [hit, hit], user_id=7, run_id="demo")
    def trace(owner=7):
        return api.knowledge_document_chunks(1, db, context(owner))[0]
    assert trace()["retrievals"] == 1 and trace()["citations"] == 0
    message.content = "见[知识库:1#11]"
    db.commit()
    assert trace()["citations"] == 1 and trace()["last_message_id"] == message.id
    assert trace(8)["retrievals"] == trace(8)["citations"] == 0
    with patch.object(api, "retrieve_chunks", return_value=[hit]):
        api.knowledge_search(SimpleNamespace(query="查询", top_k=1, symbol=None), db, context())
    assert trace()["retrievals"] == 2 and trace()["citations"] == 1
    assert db.scalar(select(DocumentChunk.hit_count).where(DocumentChunk.id == 11)) == 2


def test_keyword_hit_links_to_source_and_ignores_disabled_and_private_docs(db):
    from backend.app.ai import retrieval
    with patch.object(retrieval, "rewrite_and_expand", return_value=SimpleNamespace(rewritten="内容")), \
         patch.object(retrieval, "get_store", return_value=None), \
         patch.object(retrieval._memory, "_extract_keywords", return_value=["内容"]), \
         patch.object(retrieval._memory, "_rerank_scores", return_value=[]):
        result = api.knowledge_search(SimpleNamespace(query="内容", top_k=3, symbol=None), db, context())
    assert [hit["reference"] for hit in result["hits"]] == ["[知识库:1#11]"]
    trace = api.knowledge_document_chunks(1, db, context())[0]
    assert trace["retrievals"] == 1 and trace["citations"] == 0
    assert trace["last_retrieved_at"].endswith("+00:00")


def test_ingest_does_not_substitute_fetch_time_for_unknown_publication():
    from backend.app.data.tushare_news_ingest import _to_document_fields
    row = _to_document_fields("news", {"title": "测试"}, "test", datetime(2026, 12, 15))
    assert row["published_at"] is None
