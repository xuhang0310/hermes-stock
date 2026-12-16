"""Regression coverage for the single Feishu schedule bot and card delivery."""
from __future__ import annotations

import unittest
from datetime import datetime
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from backend.app.auth.auth import AuthContext
from backend.app.core.models import AgentReport, Base, JobRun, NotifyChannel, ScheduledJob, User
from backend.app.feishu.feishu import (
    BUILTIN_CHANNEL_KEYS,
    SCHEDULE_CHANNEL_KEY,
    _build_payload,
    _build_payloads,
    encrypt_value,
    _gen_sign,
    send_feishu,
)
from backend.app.scheduler import rhythm_scheduler
from backend.app.scheduler.rhythm_api import (
    _activate_agent_report_jobs,
    clear_schedule_runs,
    _looks_like_utf8_mojibake,
    schedule_jobs_paged,
    schedule_runs_paged,
)
from backend.app.seed.seed import seed_notify_channels


class DefaultJobOwnershipMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.SessionFactory = sessionmaker(bind=self.engine)

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_legacy_personal_defaults_are_adopted_while_price_sync_stays_shared(self) -> None:
        with self.SessionFactory() as db:
            admin = User(
                username="admin",
                display_name="System Admin",
                role="super_admin",
                permission_scope="",
                password_hash="test",
            )
            another_user = User(
                username="researcher",
                display_name="Researcher",
                role="researcher",
                permission_scope="",
                password_hash="test",
            )
            db.add_all([admin, another_user])
            db.flush()
            db.add_all(
                [
                    ScheduledJob(
                        job_key="health-check-0815",
                        name="Legacy system health check",
                        job_kind="health_check",
                        schedule_type="daily",
                        owner_user_id=None,
                    ),
                    ScheduledJob(
                        job_key="private-research-job",
                        name="Private research job",
                        job_kind="agent_report",
                        schedule_type="daily",
                        owner_user_id=another_user.id,
                    ),
                    ScheduledJob(
                        job_key=rhythm_scheduler.POSITION_PRICE_SYNC_JOB_KEY,
                        name="Previously admin-owned price sync",
                        job_kind="position_price_sync",
                        schedule_type="interval",
                        owner_user_id=admin.id,
                    ),
                    AgentReport(
                        owner_user_id=None,
                        report_id="legacy-default-report",
                        agent_name="pm",
                        title="Legacy report",
                        content="Legacy report content",
                    ),
                    JobRun(
                        run_id="legacy-default-run",
                        job_key="health-check-0815",
                        owner_user_id=None,
                        fire_key="health-check-0815@legacy",
                        trigger_type="schedule",
                        status="success",
                        started_at=datetime(2026, 8, 10, 8, 15),
                        report_id="legacy-default-report",
                    ),
                    JobRun(
                        run_id="previously-admin-owned-price-sync-run",
                        job_key=rhythm_scheduler.POSITION_PRICE_SYNC_JOB_KEY,
                        owner_user_id=admin.id,
                        fire_key="position-price-sync-1505@legacy",
                        trigger_type="schedule",
                        status="success",
                        started_at=datetime(2026, 8, 10, 15, 5),
                    ),
                ]
            )
            db.commit()

            rhythm_scheduler.ensure_default_jobs(db)
            db.commit()

            default_keys = [item["job_key"] for item in rhythm_scheduler.DEFAULT_JOBS]
            default_jobs = db.scalars(
                select(ScheduledJob).where(ScheduledJob.job_key.in_(default_keys))
            ).all()
            legacy_run = db.scalar(
                select(JobRun).where(JobRun.run_id == "legacy-default-run")
            )
            legacy_report = db.scalar(
                select(AgentReport).where(AgentReport.report_id == "legacy-default-report")
            )
            private_job = db.scalar(
                select(ScheduledJob).where(ScheduledJob.job_key == "private-research-job")
            )
            shared_job = db.scalar(
                select(ScheduledJob).where(
                    ScheduledJob.job_key == rhythm_scheduler.POSITION_PRICE_SYNC_JOB_KEY
                )
            )
            shared_run = db.scalar(
                select(JobRun).where(
                    JobRun.run_id == "previously-admin-owned-price-sync-run"
                )
            )

            self.assertEqual(len(default_jobs), len(default_keys))
            self.assertEqual(
                {
                    job.owner_user_id
                    for job in default_jobs
                    if job.job_key != rhythm_scheduler.POSITION_PRICE_SYNC_JOB_KEY
                },
                {admin.id},
            )
            self.assertIsNone(shared_job.owner_user_id)
            self.assertIsNone(shared_run.owner_user_id)
            self.assertEqual(legacy_run.owner_user_id, admin.id)
            self.assertEqual(legacy_report.owner_user_id, admin.id)
            self.assertEqual(private_job.owner_user_id, another_user.id)


class FeishuCardTests(unittest.TestCase):
    def test_intraday_brief_only_accepts_verified_market_indices(self):
        from backend.app.plans.intraday import _focus

        changes = [{"symbol": "600001.SH", "change_pct": 1}, {"symbol": "600002.SH", "change_pct": 2}]
        for value, expected in (("[0]", ["600001.SH"]), ("[1,0]", ["600002.SH", "600001.SH"]),
                                ("[0,99]", None), ("[true]", None), ('[0,"昨天的卖单"]', None),
                                ("变化：已触价\\n原因：旧卖单回款待核", None)):
            with self.subTest(value=value), patch("backend.app.plans.intraday.active_llm_config",
                                                   return_value={"model": "default"}), patch(
                "backend.app.plans.intraday.chat_completion",
                return_value={"choices": [{"message": {"content": value}}]},
            ):
                selected, model = _focus(changes)
                self.assertEqual(selected, expected or ["600002.SH", "600001.SH"])
                self.assertEqual(model, "default" if expected else None)

    def test_signature_matches_feishu_java_example_algorithm(self) -> None:
        self.assertEqual(
            _gen_sign("demo", 1599360473),
            "l1N0gAcBjdwBvGm1xMjOF0XSyaLRpR7tuO5dHfhAYc8=",
        )

    def test_payload_is_signed_interactive_card_with_metadata_and_footer(self) -> None:
        with patch("backend.app.feishu.feishu.time.time", return_value=1599360473):
            payload = _build_payload(
                "盘前简报 | 2026-07-21",
                "**核心结论**\n今日关注风险与机会。",
                "demo",
                "schedule",
                metadata=[("任务", "盘前简报"), ("数字人", "情报官")],
                footer="SixRabbits Stock | 自动任务",
                template="wathet",
            )

        self.assertEqual(payload["msg_type"], "interactive")
        self.assertEqual(payload["timestamp"], "1599360473")
        self.assertEqual(payload["sign"], "l1N0gAcBjdwBvGm1xMjOF0XSyaLRpR7tuO5dHfhAYc8=")
        card = payload["card"]
        self.assertEqual(card["schema"], "2.0")
        self.assertTrue(card["config"]["wide_screen_mode"])
        self.assertTrue(card["config"]["enable_forward"])
        self.assertEqual(card["header"]["template"], "wathet")
        elements = card["body"]["elements"]
        self.assertEqual(
            [element["tag"] for element in elements],
            ["markdown", "hr", "markdown", "hr", "markdown"],
        )
        self.assertIn("**任务**\n盘前简报", elements[0]["content"])
        self.assertIn("**数字人**\n情报官", elements[0]["content"])
        self.assertIn("核心结论", elements[2]["content"])
        self.assertEqual(elements[-1]["content"], "SixRabbits Stock | 自动任务")

    def test_json_2_card_linearizes_tables_and_continues_long_reports(self) -> None:
        table = "| 指标 | 数值 |\n| --- | --- |\n| 总收益 | +12.3% |"
        section = "## 分析章节\n\n" + ("这是完整报告内容。" * 500)
        content = table + "\n\n" + "\n\n".join(section for _ in range(12)) + "\n\nEND-OF-REPORT"

        payloads = _build_payloads("长报告", content, None, "schedule")

        self.assertGreater(len(payloads), 1)
        self.assertTrue(all(payload["card"]["schema"] == "2.0" for payload in payloads))
        rendered = "\n".join(
            element["content"]
            for payload in payloads
            for element in payload["card"]["body"]["elements"]
            if element["tag"] == "markdown" and element["element_id"].startswith("content_")
        )
        self.assertNotIn(table, rendered)
        self.assertIn("**总收益**", rendered)
        self.assertIn("+12.3%", rendered)
        self.assertIn("END-OF-REPORT", rendered)
        self.assertNotIn("内容过长，已截断", rendered)

    def test_table_dense_report_is_mobile_safe_and_keeps_every_row(self) -> None:
        tables = [
            f"## 表格 {index}\n\n| 指标 | 数值 |\n| --- | --- |\n| 项目 {index} | {index} |"
            for index in range(11)
        ]

        payloads = _build_payloads(
            "多表格报告",
            "\n\n".join(tables),
            None,
            "schedule",
            metadata=[("任务", "盘前简报"), ("数字人", "情报官")],
        )

        rendered = []
        for payload in payloads:
            markdown = [
                element["content"]
                for element in payload["card"]["body"]["elements"]
                if element["tag"] == "markdown"
            ]
            table_count = sum(
                1
                for content in markdown
                for line in content.splitlines()
                if line.strip().startswith("| ---")
            )
            self.assertLessEqual(table_count, 5)
            rendered.extend(markdown)

        joined = "\n".join(rendered)
        content_joined = "\n".join(
            element["content"]
            for payload in payloads
            for element in payload["card"]["body"]["elements"]
            if element["tag"] == "markdown" and element["element_id"].startswith("content_")
        )
        self.assertNotIn("| --- | --- |", content_joined)
        for index in range(11):
            self.assertIn(f"项目 {index}", joined)

    def test_long_table_cell_is_not_clipped_or_discarded(self) -> None:
        detail = "放量反弹是积极信号，但需要继续观察量能、公告与关键支撑位。" * 12
        content = f"| 维度 | 内容 |\n| --- | --- |\n| 推断 | {detail} |"

        payloads = _build_payloads("移动端长单元格", content, None, "schedule")
        rendered = "\n".join(
            element["content"]
            for payload in payloads
            for element in payload["card"]["body"]["elements"]
            if element["tag"] == "markdown" and element["element_id"].startswith("content_")
        )

        self.assertIn("**推断**", rendered)
        self.assertIn(detail, rendered)
        self.assertNotIn("| --- |", rendered)

    def test_only_one_builtin_channel_is_exposed(self) -> None:
        self.assertEqual(BUILTIN_CHANNEL_KEYS, (SCHEDULE_CHANNEL_KEY,))


class FeishuChannelMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        self.user = User(
            username="schedule-test",
            display_name="Schedule Test",
            role="researcher",
            permission_scope="",
            password_hash="test",
        )
        self.db.add(self.user)
        self.db.commit()
        self.context = AuthContext(user=self.user, permissions={"schedule:manage"})

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def test_schedule_jobs_and_runs_support_stable_pagination(self) -> None:
        for index in range(11):
            self.db.add(
                ScheduledJob(
                    job_key=f"job-{index:02d}",
                    name=f"任务 {index:02d}",
                    job_kind="agent_task",
                    schedule_type="daily",
                    owner_user_id=self.user.id,
                    enabled=index % 2 == 0,
                    sort_order=index,
                )
            )
        for index in range(25):
            self.db.add(
                JobRun(
                    run_id=f"run-{index:02d}",
                    job_key=f"job-{index % 3:02d}",
                    owner_user_id=self.user.id,
                    fire_key=f"fire-{index:02d}",
                    trigger_type="schedule",
                    status="success" if index % 2 == 0 else "failed",
                    started_at=datetime(2026, 7, 23, 8, index),
                )
            )
        self.db.commit()

        jobs_page = schedule_jobs_paged(
            page=2, page_size=4, enabled=None, keyword=None, db=self.db, context=self.context
        )
        self.assertEqual(jobs_page["total"], 11)
        self.assertEqual(jobs_page["pages"], 3)
        self.assertEqual(jobs_page["enabled_total"], 6)
        self.assertEqual([item["job_key"] for item in jobs_page["items"]], ["job-04", "job-05", "job-06", "job-07"])

        runs_page = schedule_runs_paged(
            page=2,
            page_size=5,
            job_key="job-00",
            status=None,
            db=self.db,
            context=self.context,
        )
        self.assertEqual(runs_page["total"], 9)
        self.assertEqual(runs_page["pages"], 2)
        self.assertEqual(len(runs_page["items"]), 4)
        self.assertTrue(all(item["job_name"] == "任务 00" for item in runs_page["items"]))

        cleared = clear_schedule_runs(
            job_key="job-00", status=None, db=self.db, context=self.context
        )
        self.assertEqual(cleared["deleted"], 9)
        self.assertEqual(cleared["skipped_running"], 0)

        self.db.add(
            JobRun(
                run_id="run-active",
                job_key="job-01",
                owner_user_id=self.user.id,
                fire_key="fire-active",
                trigger_type="manual",
                status="running",
                started_at=datetime(2026, 7, 23, 9, 0),
            )
        )
        self.db.commit()
        cleared_all = clear_schedule_runs(
            job_key=None, status=None, db=self.db, context=self.context
        )
        self.assertEqual(cleared_all["deleted"], 16)
        self.assertEqual(cleared_all["skipped_running"], 1)
        self.assertIsNotNone(
            self.db.scalar(select(JobRun).where(JobRun.run_id == "run-active"))
        )

    def test_long_delivery_posts_every_card_before_marking_notification_sent(self) -> None:
        self.db.add(
            NotifyChannel(
                channel_key="long-report",
                name="长报告",
                purpose="schedule",
                channel_type="feishu_webhook",
                webhook_url_cipher=encrypt_value(
                    "https://open.feishu.cn/open-apis/bot/v2/hook/test-long-report"
                ),
                status="enabled",
            )
        )
        self.db.commit()
        content = "\n\n".join("## 章节\n" + ("完整正文" * 900) for _ in range(8))
        expected_pages = len(_build_payloads("长报告", content, None, "schedule"))

        with (
            patch("backend.app.feishu.feishu._acquire_rate_slots", return_value=True),
            patch("backend.app.feishu.feishu._post_with_retry", return_value=(True, 200, "")) as post,
        ):
            notification = send_feishu(self.db, "long-report", "长报告", content)

        self.assertGreater(expected_pages, 1)
        self.assertEqual(post.call_count, expected_pages)
        self.assertEqual(notification.status, "sent")

    def test_legacy_channel_and_jobs_migrate_to_single_schedule_channel(self) -> None:
        self.db.add(
            NotifyChannel(
                channel_key="feishu-alert",
                name="旧告警群",
                purpose="alert",
                channel_type="feishu_webhook",
                webhook_url_cipher="encrypted-url",
                secret_cipher="encrypted-secret",
                status="enabled",
            )
        )
        self.db.add_all(
            [
                ScheduledJob(
                    job_key="legacy-job",
                    name="旧任务",
                    job_kind="agent_report",
                    schedule_type="daily",
                    push_channel_key="feishu-alert",
                ),
                ScheduledJob(
                    job_key="health-check-0815",
                    name="健康检查",
                    job_kind="health_check",
                    schedule_type="daily",
                    push_channel_key=None,
                ),
            ]
        )
        self.db.commit()

        seed_notify_channels(self.db)
        self.db.commit()

        channel = self.db.scalar(select(NotifyChannel).where(NotifyChannel.channel_key == SCHEDULE_CHANNEL_KEY))
        legacy = self.db.scalar(select(NotifyChannel).where(NotifyChannel.channel_key == "feishu-alert"))
        jobs = self.db.scalars(select(ScheduledJob).order_by(ScheduledJob.job_key)).all()
        self.assertEqual(channel.webhook_url_cipher, "encrypted-url")
        self.assertEqual(channel.secret_cipher, "encrypted-secret")
        self.assertEqual(channel.status, "enabled")
        self.assertEqual(legacy.status, "disabled")
        self.assertEqual({job.push_channel_key for job in jobs}, {SCHEDULE_CHANNEL_KEY})


class SchedulerDeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.SessionFactory = sessionmaker(bind=self.engine)
        with self.SessionFactory() as db:
            db.add(
                ScheduledJob(
                    job_key="report-job",
                    name="测试报告",
                    job_kind="agent_report",
                    schedule_type="daily",
                    digital_human_code="stock-pm",
                    push_channel_key=SCHEDULE_CHANNEL_KEY,
                )
            )
            db.add(
                JobRun(
                    run_id="run-1",
                    job_key="report-job",
                    fire_key="report-job@manual-run-1",
                    trigger_type="manual",
                    status="running",
                    started_at=datetime(2026, 7, 20, 20, 0, 0),
                )
            )
            db.commit()

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_push_failure_marks_run_failed_but_keeps_report_audit_ids(self) -> None:
        with (
            patch.object(rhythm_scheduler, "SessionLocal", self.SessionFactory),
            patch.object(
                rhythm_scheduler,
                "_run_agent_report",
                return_value=rhythm_scheduler.ReportResult("report-1", 17, "报告正文预览", "签名校验失败", None),
            ),
        ):
            rhythm_scheduler._execute_job("report-job", "run-1")

        with self.SessionFactory() as db:
            run = db.scalar(select(JobRun).where(JobRun.run_id == "run-1"))
            job = db.scalar(select(ScheduledJob).where(ScheduledJob.job_key == "report-job"))
            self.assertEqual(run.status, "failed")
            self.assertEqual(run.report_id, "report-1")
            self.assertEqual(run.notification_id, 17)
            self.assertIn("签名校验失败", run.error)
            self.assertEqual(job.last_status, "failed")

    def test_report_warning_is_visible_and_preserves_the_full_report(self):
        result = rhythm_scheduler.ReportResult("report-1", 17, "正文" * 800, None, "计划未生效，没有到价提醒")
        with patch.object(rhythm_scheduler, "SessionLocal", self.SessionFactory), patch.object(
            rhythm_scheduler, "_run_agent_report", return_value=result
        ):
            rhythm_scheduler._execute_job("report-job", "run-1")
        with self.SessionFactory() as db:
            run = db.scalar(select(JobRun).where(JobRun.run_id == "run-1"))
            job = db.scalar(select(ScheduledJob).where(ScheduledJob.job_key == "report-job"))
            self.assertEqual((run.status, job.last_status), ("warning", "warning"))
            self.assertEqual(run.error, result.warning)
            self.assertEqual(run.output_content, result.answer)

    def test_due_job_claiming_never_exceeds_available_capacity(self) -> None:
        with self.SessionFactory() as db:
            db.add_all(
                [
                    ScheduledJob(
                        job_key=f"due-job-{index}",
                        name=f"到期任务 {index}",
                        job_kind="agent_report",
                        schedule_type="daily",
                        run_time="08:30",
                        enabled=True,
                        sort_order=index,
                    )
                    for index in range(3)
                ]
            )
            db.commit()

        with patch.object(rhythm_scheduler, "SessionLocal", self.SessionFactory):
            claimed = rhythm_scheduler._claim_due_jobs(datetime(2026, 7, 31, 8, 30), limit=1)

        self.assertEqual(len(claimed), 1)
        with self.SessionFactory() as db:
            running = db.scalars(select(JobRun).where(JobRun.status == "running")).all()
            # One fixture run already exists; only one due job may be claimed.
            self.assertEqual(len(running), 2)

    def _crowded_evening(self) -> None:
        """线上的 22:00：两个新闻任务排在前面，报告排第三，而名额只有 2 个。"""
        with self.SessionFactory() as db:
            db.add_all(
                [
                    ScheduledJob(
                        job_key=key,
                        name=key,
                        job_kind="news_ingest",
                        schedule_type="interval",
                        interval_minutes=minutes,
                        window_start="00:00",
                        window_end="23:59",
                        trading_day_only=False,
                        enabled=True,
                        sort_order=order,
                    )
                    for key, minutes, order in (("news-quick", 15, 40), ("news-major", 60, 50))
                ]
                + [
                    ScheduledJob(
                        job_key="evening",
                        name="晚间日报",
                        job_kind="agent_report",
                        schedule_type="daily",
                        run_time="22:00",
                        trading_day_only=False,
                        enabled=True,
                        sort_order=80,
                    )
                ]
            )
            db.commit()

    def _claim_at(self, *clock: int, limit: int = 2) -> list[str]:
        with patch.object(rhythm_scheduler, "SessionLocal", self.SessionFactory):
            return [key for key, _ in rhythm_scheduler._claim_due_jobs(datetime(*clock), limit=limit)]

    def test_a_report_squeezed_out_at_its_minute_runs_when_a_slot_frees_up(self) -> None:
        self._crowded_evening()
        self.assertEqual(self._claim_at(2026, 11, 5, 22, 0), ["news-quick", "news-major"])
        self.assertEqual(self._claim_at(2026, 11, 5, 22, 2), ["evening"])
        self.assertEqual(self._claim_at(2026, 11, 5, 22, 3), [])
        with self.SessionFactory() as db:
            run = db.scalars(select(JobRun).where(JobRun.job_key == "evening")).one()
            self.assertEqual(run.fire_key, "evening@2026-11-05T22:00")

    def test_a_report_that_ran_on_time_is_not_run_again_in_the_window(self) -> None:
        self._crowded_evening()
        self.assertIn("evening", self._claim_at(2026, 11, 5, 22, 0, limit=5))
        self.assertEqual(self._claim_at(2026, 11, 5, 22, 1), [])
        # 22:30 是新闻任务的整点，新闻照跑，报告不再跑
        self.assertEqual(self._claim_at(2026, 11, 5, 22, 30), ["news-quick"])

    def test_the_next_day_is_a_new_run(self) -> None:
        self._crowded_evening()
        self.assertIn("evening", self._claim_at(2026, 11, 5, 22, 0, limit=5))
        self.assertIn("evening", self._claim_at(2026, 11, 6, 22, 1))

    def test_the_catchup_window_is_two_hours_after_the_run_time(self) -> None:
        job = ScheduledJob(job_key="evening", job_kind="agent_report", schedule_type="daily", run_time="22:00", trading_day_only=False)
        self.assertFalse(rhythm_scheduler._is_due(job, datetime(2026, 11, 5, 21, 59)))
        self.assertTrue(rhythm_scheduler._is_due(job, datetime(2026, 11, 5, 22, 0)))
        self.assertTrue(rhythm_scheduler._is_due(job, datetime(2026, 11, 5, 23, 59)))
        job.run_time = "20:00"
        self.assertTrue(rhythm_scheduler._is_due(job, datetime(2026, 11, 5, 22, 0)))
        self.assertFalse(rhythm_scheduler._is_due(job, datetime(2026, 11, 5, 22, 1)))

    def test_weekly_reports_catch_up_on_their_own_day_only(self) -> None:
        job = ScheduledJob(
            job_key="weekly", job_kind="agent_report", schedule_type="weekly", run_time="22:00", weekday_mask="7", trading_day_only=False
        )
        self.assertTrue(rhythm_scheduler._is_due(job, datetime(2026, 11, 8, 22, 10)))
        self.assertFalse(rhythm_scheduler._is_due(job, datetime(2026, 11, 7, 22, 10)))
        self.assertEqual(rhythm_scheduler._scheduled_fire_key(job, datetime(2026, 11, 8, 22, 10)), "weekly@2026-11-08T22:00")

    def test_other_job_kinds_still_only_run_on_the_minute(self) -> None:
        job = ScheduledJob(job_key="cctv", job_kind="news_ingest", schedule_type="daily", run_time="21:30", trading_day_only=False)
        self.assertTrue(rhythm_scheduler._is_due(job, datetime(2026, 11, 5, 21, 30)))
        self.assertFalse(rhythm_scheduler._is_due(job, datetime(2026, 11, 5, 21, 31)))
        self.assertEqual(rhythm_scheduler._scheduled_fire_key(job, datetime(2026, 11, 5, 21, 30)), "cctv@2026-11-05T21:30")


class ScheduleAdminSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def test_detects_double_decoded_chinese_without_rejecting_valid_text(self) -> None:
        mojibake = "盘前简报".encode("utf-8").decode("latin-1")

        self.assertTrue(_looks_like_utf8_mojibake(mojibake))
        self.assertFalse(_looks_like_utf8_mojibake("盘前简报"))
        self.assertFalse(_looks_like_utf8_mojibake("Premarket brief"))

    def test_bulk_activation_does_not_round_trip_editable_text(self) -> None:
        report = ScheduledJob(
            job_key="report-job",
            name="用户自定义报告",
            description="保留这段说明",
            prompt_template="保留这段提示词",
            job_kind="agent_report",
            schedule_type="daily",
            enabled=False,
            push_channel_key=None,
            owner_user_id=7,
        )
        someone_elses = ScheduledJob(
            job_key="other-user-job",
            name="别人的报告",
            job_kind="agent_report",
            schedule_type="daily",
            enabled=False,
            push_channel_key=None,
            owner_user_id=8,
        )
        system_job = ScheduledJob(
            job_key="system-job",
            name="系统任务",
            job_kind="health_check",
            schedule_type="daily",
            enabled=False,
            push_channel_key=None,
        )
        self.db.add_all([report, someone_elses, system_job])
        self.db.commit()

        updated = _activate_agent_report_jobs(self.db, 7)

        self.assertEqual([job.job_key for job in updated], ["report-job"])
        self.assertTrue(report.enabled)
        self.assertEqual(report.push_channel_key, SCHEDULE_CHANNEL_KEY)
        self.assertEqual(report.name, "用户自定义报告")
        self.assertEqual(report.description, "保留这段说明")
        self.assertEqual(report.prompt_template, "保留这段提示词")
        self.assertFalse(system_job.enabled)
        self.assertFalse(someone_elses.enabled)
        self.assertIsNone(system_job.push_channel_key)


if __name__ == "__main__":
    unittest.main()
