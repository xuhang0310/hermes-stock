"""离线回放。行情、默认模型和飞书都有本地替身，不读取线上工作区。"""
import json
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import select

from backend.app.core.models import (
    AgentReport, DigitalHumanProfile, Instrument, IntradaySnapshot, PositionAccount, PositionHoldingSnapshot,
    TradePlan, TradePlanItem, User,
)
from backend.app.data.share_render import render_share_page
from backend.app.plans import intraday
from backend.app.scheduler import rhythm_scheduler as scheduler
from tests.test_trade_plans import ACCOUNT, BUY_SYMBOL, OWNER, SELL_SYMBOL, _PlanCase

START = datetime(2026, 11, 3, 9, 35)


class IntradayTests(_PlanCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pushes = []
        self.old_text = "昨天两笔卖单是否全部成交，回款待核"
        self.snap = dict(owner_user_id=OWNER, name="上午盘中短提醒", job_key="agent-1-x",
                         digital_human_code="market-sentinel", push_channel_key="feishu-daily",
                         prompt_template=self.old_text + "，读取历史计划和上轮报告")
        with self.Session() as db:
            db.add(DigitalHumanProfile(code="market-sentinel", name="哨兵", description="", system_prompt=self.old_text,
                                       quick_prompts_json="[]"))
            db.add(self._snapshot(BUY_SYMBOL, 100))
            db.commit()

        def mock(target, **kwargs):
            p = patch(target, **kwargs)
            self.addCleanup(p.stop)
            return p.start()

        mock("backend.app.scheduler.rhythm_scheduler.SessionLocal", new=self.Session)
        mock("backend.app.scheduler.rhythm_scheduler._log")
        self.agent = mock("backend.app.scheduler.rhythm_scheduler._run_scheduled_agent",
                          side_effect=AssertionError("不得进入通用工具循环"))
        self.read_file = mock("backend.app.skills.agent_workspace.ws_read_file",
                              side_effect=AssertionError("不得读取报告"))
        mock("backend.app.skills.agent_workspace._WORKSPACE_ROOT", new=self.root)
        mock("backend.app.skills.agent_workspace._audit")
        mock("backend.app.plans.intraday.active_llm_config", return_value={"model": "default"})
        self.llm = mock("backend.app.plans.intraday.chat_completion")
        self.market = mock("backend.app.plans.intraday.get_realtime_quotes")
        self.status = "sent"

        def send(session, channel, title, content, **kw):
            self.pushes.append((content, kw))
            return SimpleNamespace(id=len(self.pushes), status=self.status, error=None)

        mock("backend.app.scheduler.rhythm_scheduler.send_feishu", side_effect=send)
        self.prices = {SELL_SYMBOL: (22.1, 0.3), BUY_SYMBOL: (15.2, -0.1)}
        self.sequence = 0

    def _plan_ready(self):
        # 本组有两笔持仓，第二笔也必须在计划里明确持有。
        super()._plan_ready([self._sell(), {"account_id": ACCOUNT, "symbol": BUY_SYMBOL, "action": "hold"}])

    def fire(self, now=START, *, reply="[0]", quotes=None):
        self.sequence += 1
        self.market.return_value = {"quotes": quotes if quotes is not None else {
            s: dict(trade_date=now.strftime("%Y%m%d"), price=p, pct_chg=pct, is_realtime=True)
            for s, (p, pct) in self.prices.items()}}
        self.llm.return_value = {"choices": [{"message": {"content": reply}}]}
        return scheduler._run_agent_report(self.snap, now, f"test-{self.sequence}")

    def _page(self, meta=None):
        body, kwargs = self.pushes[-1]
        return render_share_page(title="盘中提醒", meta=kwargs["share"].meta if meta is None else meta,
                                 content_md=body, expires_on="2026-12-31")

    def test_intraday_page_and_card_use_the_same_plan_and_quote_baseline(self):
        self._plan_ready()
        self.fire(reply="[0,1]")
        _, kw = self.pushes[-1]
        self.assertEqual(kw["card_template"], "grey")
        self.assertEqual(kw["share"].button_text, "查看盘中详情")
        self.assertIn("现在可挂1笔", kw["card_brief"])
        page = self._page()
        for text in ("史璟轩", "data:image/png;base64,", "09:35 北京时间", "现在可挂1笔",
                     "本轮提醒", "22.18", "查看计划进度", kw["share"].meta["plan_url"], "较昨收",
                     "1 涨", "1 跌", "链接有效期至 2026-12-31"):
            self.assertIn(text, page)
        self.assertNotIn(self.old_text, page)
        self.assertNotIn("无需挂单", page)
        self.prices[SELL_SYMBOL] = (22.2, 0.7)
        self.fire(START + timedelta(minutes=30))
        page = self._page()
        for text in ("较 09:35", "上轮 22.10", "+0.45%", "+0.70%", "+0.10"):
            self.assertIn(text, page)
        self.assertNotIn("本轮提醒", page)
        self.assertNotIn("22.18", page)

    def test_unavailable_plan_and_missing_prices_are_not_zero_or_flat(self):
        self.fire(quotes={})
        page = self._page()
        self.assertIn("计划待核实", page)
        self.assertIn("2 待更新", page)
        self.assertIn("2 只持仓暂缺当日行情", page)
        self.assertNotIn("2 平", page)
        self.assertNotIn("无需挂单", page)
        self.assertNotIn('class="stats"', page)
        self.assertNotIn("查看计划进度", page)

    def test_mixed_quote_baselines_preserve_comparison_for_each_symbol(self):
        self.fire(quotes={BUY_SYMBOL: dict(price=15.1, pct_chg=-0.2, trade_date="20261103", is_realtime=True)})
        self.fire(START + timedelta(minutes=30), reply="[0,1]")
        page = self._page()
        self.assertIn("601166 · 较 09:35 15.10", page)
        self.assertIn("605286 · 较昨收", page)

    def test_share_escapes_dynamic_fields_and_falls_back_for_incomplete_metadata(self):
        self._plan_ready()
        self.fire()
        meta = self.pushes[-1][1]["share"].meta
        meta["intraday"]["notices"] = ["<script>1</script>"]
        meta["plan_url"] = "javascript:alert(1)"
        page = self._page()
        self.assertIn("&lt;script&gt;1&lt;/script&gt;", page)
        self.assertNotIn("<script", page)
        self.assertNotIn("javascript:", page)
        for fallback in ({}, {"intraday": {"v": 1}}, {"intraday": {"v": 2}}):
            self.assertIn("22.18", self._page(fallback))
            self.assertNotIn('class="hero ', self._page(fallback))

    def test_same_quote_does_not_resend_but_new_receipt_does(self):
        self._plan_ready()
        self.fire()
        self.assertIn("22.18", self.pushes[-1][1]["card_brief"])
        self.fire(START + timedelta(minutes=1))
        self.assertEqual(len(self.pushes), 1)
        with self.Session() as db:
            item = db.scalar(select(TradePlanItem))
            item.triggered_at, item.status = START - timedelta(hours=8), "triggered"
            db.commit()
        self.fire(START + timedelta(minutes=2))
        self.assertIn("成交回报待核", self.pushes[-1][1]["card_brief"])
        self.assertIn("成交回报待核", self._page())
        self.prices[SELL_SYMBOL] = (22.2, 0.7)
        self.fire(START + timedelta(minutes=3))
        self.assertNotIn("成交回报待核", self.pushes[-1][1]["card_brief"])
        self.assertNotIn("成交回报待核", self._page())
        with self.Session() as db:
            item = db.scalar(select(TradePlanItem))
            item.status, item.executed_qty = "partially_executed", 100
            db.commit()
        self.fire(START + timedelta(minutes=4))
        self.assertIn("余量待核", self.pushes[-1][1]["card_brief"])
        self.assertEqual(len(self.pushes), 4)

    def test_disabled_missing_owner_and_delayed_requests_fail_closed(self):
        self.fire()
        with self.assertRaises(RuntimeError):
            self.fire(START - timedelta(minutes=1))
        with self.Session() as db:
            db.get(User, OWNER).is_enabled = False
            db.commit()
        with self.assertRaises(RuntimeError):
            self.fire()
        self.snap["owner_user_id"] = None
        with self.assertRaises(RuntimeError):
            self.fire()
        self.assertEqual(len(self.pushes), 1)

    def test_failed_or_skipped_delivery_is_not_a_baseline(self):
        self.status = "failed"
        self.assertTrue(self.fire().push_error)
        self.status = "skipped"
        self.fire()
        with self.Session() as db:
            self.assertIsNone(db.scalar(select(IntradaySnapshot)))
        self.status = "sent"
        self.fire()
        self.assertEqual(len(self.pushes), 3)
        self.assertIn("今日生效计划暂不可用", self.pushes[-1][1]["card_brief"])

    def test_other_day_other_owner_and_stale_quote_are_not_used(self):
        self._plan_ready()
        with self.Session() as db:
            db.add(IntradaySnapshot(owner_user_id=OWNER+1, trade_date="2026-11-04", observed_at=START,
                                    report_id="private", state_json="not readable"))
            db.commit()
        self.fire()
        r = self.fire(START + timedelta(days=1), quotes=self.market.return_value["quotes"])
        self.assertNotIn("22.18", r.answer)
        self.assertNotIn("无需挂单", r.answer)
        self.assertNotIn("plan_url", self.pushes[-1][1]["share"].meta)
        self.assertIn("暂缺", self.pushes[-1][1]["card_brief"])

    def test_plan_changed_while_model_was_running(self):
        self._plan_ready()

        def replace(*args, **kw):
            with self.Session() as db:
                db.scalar(select(TradePlan)).status = "superseded"
                db.commit()
            return {"choices": [{"message": {"content": "[0]"}}]}

        self.llm.side_effect = replace
        self.assertNotIn("22.18", self.fire().answer)
        self.assertNotIn("plan_url", self.pushes[-1][1]["share"].meta)

    def test_conditions_only_come_from_current_items(self):
        self._plan_ready()
        with self.Session() as db:
            item = db.scalar(select(TradePlanItem))
            item.action = "add"
            item.funding_note = self.old_text
            db.commit()
        result = self.fire()
        self.assertNotIn("22.18", result.answer)
        self.assertIn("现在可挂0笔", self.pushes[-1][1]["card_brief"])
        self.assertNotIn(self.old_text, result.answer)
        self.assertNotIn(self.old_text, str(self.llm.call_args))
        with self.Session() as db:
            db.scalar(select(TradePlanItem)).text_matched = False
            db.commit()
        result = self.fire(START + timedelta(minutes=2))
        self.assertNotIn("22.18", result.answer)
        self.assertNotIn("plan_url", self.pushes[-1][1]["share"].meta)
        self.assertIn("不完整", result.answer)

    def test_market_fallback_does_not_reopen_agent_or_use_raw_template(self):
        self.llm.side_effect = TimeoutError()
        result = self.fire()
        self.assertIn("22.1", result.answer)
        self.assertNotIn(self.old_text, result.answer)
        self.agent.assert_not_called()
        self.read_file.assert_not_called()

    def test_untrusted_previous_quote_fields_cannot_reach_model_or_card(self):
        self.fire()
        with self.Session() as db:
            snap = db.scalar(select(IntradaySnapshot))
            state = json.loads(snap.state_json)
            state["time"] = self.old_text
            for q in state["quotes"].values():
                q.update(memo=self.old_text, volume=self.old_text)
            snap.state_json = json.dumps(state)
            db.commit()
        self.snap["name"] = "下午盘中短提醒·挂单调整"
        self.prices = {k:(v[0]+0.2, v[1]) for k,v in self.prices.items()}
        self.fire(START + timedelta(minutes=5))
        self.assertEqual(self.llm.call_count, 2)
        self.assertNotIn(self.old_text, str(self.llm.call_args))
        self.assertNotIn(self.old_text, self._page())
        self.agent.assert_not_called()

    def test_replacement_between_assembly_and_send_stops_publication(self):
        self._plan_ready()
        build = intraday.build

        def replace(*args):
            bulletin = build(*args)
            with self.Session() as db:
                db.scalar(select(TradePlan)).status = "superseded"
                db.commit()
            return bulletin

        with patch.object(intraday, "build", side_effect=replace), self.assertRaisesRegex(RuntimeError, "阻止"):
            self.fire()
        self.assertFalse(self.pushes)
        with self.Session() as db:
            self.assertIsNone(db.scalar(select(IntradaySnapshot)))

    def test_replay_eight_rounds(self):
        rounds = []
        for n, at in enumerate(["09:35", "10:05", "10:35", "11:05", "13:05", "13:35", "14:05", "14:35"]):
            quotes = {f"60{i:04d}.SH": [10 + i + n / 10, n / 10] for i in range(1, 12)}
            items = [[1 + i % 3, symbol, "hold", None, False, True]
                     for i, symbol in enumerate(list(quotes) * 2)]
            rounds.append(dict(time=at, quotes=quotes, items=items, source="premarket" if n < 4 else "midday",
                               prior=("昨" if n < 4 else "") + "卖单是否全成、回款是否可用均待核"))
        with (patch("backend.app.plans.funding.previous_sales", side_effect=AssertionError("禁止昨日对账")),
              patch("backend.app.plans.funding._prior_sale", side_effect=AssertionError("禁止旧单查询"))):
            self.replay(rounds)

    def replay(self, rounds, *, inject=True):
        """测试也可传入本地脱敏记录。每次用历史错误句作为模型输出，检查所有发布出口。"""
        day = "2026-12-16"
        folder = self.root / "users" / str(OWNER) / "notes" / "reviews" / day
        folder.mkdir(parents=True)
        for file in ("premarket.md", "midday.md"):
            (folder / file).write_text(self.old_text, encoding="utf-8")
        with self.Session() as db:
            for holding in db.scalars(select(PositionHoldingSnapshot)):
                holding.status = "closed"
            for account in (101, 102, 103):
                db.add(PositionAccount(id=account, owner_user_id=OWNER, broker_name=f"测试{account}"))
            for s in rounds[0]["quotes"]:
                db.add(Instrument(symbol=s, name="样本"+s[4:6], market="SH", type="stock"))
            for acct, symbol, *_ in rounds[0]["items"]:
                db.add(PositionHoldingSnapshot(owner_user_id=OWNER, account_id=100+acct, symbol=symbol,
                                                position_quantity=100, source_type="manual", status="open"))
            db.add(TradePlan(plan_id="previous", owner_user_id=OWNER, plan_date="2026-12-15",
                             source="midday", job_run_id="prior", status="active", activated_at=START))
            db.add(TradePlanItem(plan_id="previous", owner_user_id=OWNER, account_id=101, symbol="600001.SH",
                                 action="reduce", trigger_price=99.98, quantity=700, valid_until="2026-12-15"))
            db.commit()
        prior = None
        last_prices = {}
        for row in rounds:
            now = datetime.fromisoformat(day+"T"+row["time"])
            src = row["source"]
            if src != prior:
                with self.Session() as db:
                    if prior:
                        db.get(TradePlan, prior).status = "superseded"
                    db.add(TradePlan(plan_id=src, owner_user_id=OWNER, plan_date=day, source=src, job_run_id=src,
                                     status="active", activated_at=now-timedelta(hours=8, minutes=1)))
                    for acct, symbol, action, price, funding, matched in row["items"]:
                        db.add(TradePlanItem(plan_id=src, owner_user_id=OWNER, account_id=100+acct, symbol=symbol,
                                             action=action, trigger_price=price, text_matched=matched, valid_until=day,
                                             funding_note=self.old_text if funding else None))
                    db.commit()
                prior = src
            self.snap.update(name=("上午" if src == "premarket" else "下午")+"盘中短提醒", job_key=src+"-intraday")
            self.prices = row["quotes"]
            self.assertIn("卖单", row["prior"])
            result = self.fire(now, reply=row["prior"] if inject else "[0,1]")
            self.assertEqual(self.llm.call_count, self.sequence)
            self.assertEqual(len(self.pushes), self.sequence)
            args, kwargs = self.llm.call_args
            self.assertIsNone(kwargs["tools"])
            passed = json.loads(args[0][1]["content"])
            self.assertEqual({item["symbol"] for item in passed},
                             {s for s, (p, _) in self.prices.items() if last_prices.get(s) != p})
            self.assertEqual(result.answer.count("（60"), 11)
            last_prices = {s: p for s, (p, _) in self.prices.items()}
            self.assertNotRegex(str(args), "卖单|回款|待核|读取历史|premarket|midday|账户")
            self.assertIn(src[:8], result.answer)
            self.assertEqual(self.pushes[-1][1]["owner_user_id"], OWNER)
            self.assertLessEqual(len(self.pushes[-1][1]["card_brief"]), 300)
            page = self._page()
            self.assertIn("今日无需挂单", page)
            self.assertIn("3 个账户全部持有 · " + ("早盘版" if src == "premarket" else "午盘版"), page)
            self.assertIn("持仓22项（11只股票）", page)
            self.assertIn("11 只 · ", page)
            self.assertIn(row["time"] + " 北京时间", page)
            self.assertNotRegex(page, "卖单|回款|待核|全成|99[.]98")
            with self.Session() as db:
                report = db.scalar(select(AgentReport).where(AgentReport.report_id == result.report_id))
                self.assertEqual(report.content, result.answer)
                self.assertEqual(report.model_name, None if inject else "default")
                snapshot = db.get(IntradaySnapshot, (OWNER, day))
                self.assertEqual(json.loads(snapshot.state_json)["plan_id"], src)
                self.assertNotIn("intraday", json.loads(snapshot.state_json))
            self.assertEqual(self.pushes[-1][0], result.answer)
            saved = (folder / f"intraday-{row['time']}.md").read_text(encoding="utf-8")
            self.assertIn("无需挂单", saved)
            self.assertNotRegex(result.answer + self.pushes[-1][1]["card_brief"] + saved,
                                "卖单|回款|待核|卖出|全成|99.98")
        self.assertEqual(len(self.pushes), 8)
        self.agent.assert_not_called()
        self.read_file.assert_not_called()
