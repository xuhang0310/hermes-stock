"""工作台传来的摘要不能代替正文。两类数据按同一用户读取。"""
import json
from types import SimpleNamespace
from unittest import TestCase

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.core.models import AgentProfile, AgentReport, Instrument
from backend.app.data import dashboard_api, report_api
from backend.app.data.repository import StockRepository


class WorkbenchReportTests(TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        for table in (AgentProfile, Instrument, AgentReport):
            table.__table__.create(engine)
        db = self.enterContext(Session(engine))
        self.repo = StockRepository(db)
        self.user = SimpleNamespace(user=SimpleNamespace(id=1))
        self.full = "午" * 2000 + "\n\n第 16 项\n\n完整报告末尾"
        for owner in (1, 2):
            db.add(AgentReport(owner_user_id=owner, report_id=f"noon-{owner}", title=f"午报-{owner}",
                               agent_name="agent", conclusion=self.full[:2000], content=self.full))
        db.commit()

    def test_full_text_is_private_and_not_cached(self):
        result = report_api.report_detail("noon-1", self.repo, self.user)
        self.assertEqual(result.headers["Cache-Control"], "private, no-store")
        detail = json.loads(result.body)["data"]
        self.assertEqual(detail["content"], self.full)
        self.assertEqual(detail["conclusion"], self.full[:2000])

    def test_unrelated_user_cannot_read_report_by_id_or_export(self):
        self.assertEqual(report_api.report_detail("noon-2", self.repo, self.user).status_code, 404)
        self.assertEqual(report_api.report_export("noon-2", "md", self.repo, self.user).status_code, 404)
        self.assertNotIn("午报-2", report_api.reports_export_csv(self.repo, self.user).body.decode())
        rows = dashboard_api.reports(limit=10, repository=self.repo, _context=self.user)
        self.assertEqual([r["report_id"] for r in rows], ["noon-1"])

    def test_long_published_report_keeps_the_last_section_out_of_the_summary(self):
        body = "测" * 15286 + "末尾待核项"
        self.repo.db.add(AgentReport(owner_user_id=1, report_id="long", title="长报告", agent_name="agent",
                                     conclusion=body[:2000], content=body))
        self.repo.db.commit()
        result = report_api.report_detail("long", self.repo, self.user)
        self.assertEqual(json.loads(result.body)["data"]["content"], body)
        summaries = dashboard_api.reports(limit=10, repository=self.repo, _context=self.user)
        self.assertNotIn("末尾待核项", str(summaries))
