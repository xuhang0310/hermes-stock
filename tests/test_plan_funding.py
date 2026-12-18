"""三页示例回放。仅 SQLite 和模拟回报，不发送外部消息。"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.auth.auth import AuthContext, get_current_user
from backend.app.core.models import PositionAccount, ReportShare, TradePlan, TradePlanItem
from backend.app.data import share_api
from backend.app.data.share_render import render_share_page
from backend.app.plans import funding, intraday, service
from tests.test_trade_plans import ACCOUNT, BUY_SYMBOL, OWNER, SELL_SYMBOL, _PlanCase

START = datetime(2026, 12, 16, 8, 45)
PART = START.replace(hour=10, minute=0)
DONE = PART.replace(minute=16)


class SaleTests(_PlanCase):
    def setUp(self):
        super().setUp()
        self.clock = service.to_utc(START)
        db = self.Session()
        self.addCleanup(db.close)
        self.db = db
        db.get(PositionAccount, ACCOUNT).broker_name = "甲账户"
        db.add_all([PositionAccount(id=ACCOUNT+1, owner_user_id=OWNER, broker_name="乙账户", available_cash=900),
                    PositionAccount(id=ACCOUNT+2, owner_user_id=OWNER, broker_name="丙账户", available_cash=0)])
        self.plan = TradePlan(plan_id="c"*32, owner_user_id=OWNER, plan_date="2026-12-16", source="premarket",
                              job_run_id="example", status="active", activated_at=self.clock, push_channel_key="test")
        db.add(self.plan)
        old = TradePlan(plan_id="a"*32, owner_user_id=OWNER, plan_date="2026-12-15", source="midday",
                        job_run_id="old", status="superseded", activated_at=self.clock-timedelta(days=1))
        db.add(old)
        for i in range(2):
            db.add(TradePlanItem(plan_id=old.plan_id, owner_user_id=OWNER, account_id=ACCOUNT+i,
                                 name=f"旧单{i}", symbol=f"60000{i}.SH", action="sell", trigger_price=9,
                                 quantity=100, valid_until=old.plan_date, status="expired"))
        self.items = []
        for idx, (a, sym, name, action, qty, price) in enumerate([
            (0, SELL_SYMBOL, "示例甲", "sell", 500, 12.0),
            (0, BUY_SYMBOL, "示例乙", "buy", 300, 19.90),
            (1, "600002.SH", "示例丙", "buy", 100, 8),
            (2, "600003.SH", "示例丁", "hold", None, None),
        ]):
            item = TradePlanItem(plan_id=self.plan.plan_id, owner_user_id=OWNER, sort_order=idx,
                                 account_id=ACCOUNT+a, symbol=sym, name=name, action=action, quantity=qty,
                                 trigger_type="limit" if price else "none", trigger_price=price,
                                 valid_until=self.plan.plan_date)
            self.items.append(item)
            db.add(item)
        self.sale, self.buy, self.direct, self.hold = self.items
        self.buy.funding_sell_no, self.buy.buy_fee, self.buy.buy_before = 1, 5, "14:30"
        db.commit()
        mock = patch("backend.app.feishu.feishu.send_feishu")
        self.send = mock.start()
        self.addCleanup(mock.stop)

    def view(self, now=START, private=True):
        return funding.project(self.db, self.plan, self.items, now, private=private)

    def page(self):
        meta = service.plan_report_meta(self.db, self.plan.plan_id, self.items)
        meta["morning"] = service.morning_report_view(self.db, self.plan, self.items, "")
        return render_share_page(title="早盘计划", meta=meta, content_md="不要暴露 19.90 元等待单", expires_on="2026-12-17")

    def record(self, check, now=DONE):
        funding.record(self.db, OWNER, self.plan.plan_id, self.buy.id, now, check)
        return self.view(now)["waiting"][0]

    def check(self, **kw):
        fields = dict(filled=500, pending=0, sale_status="filled", net=5992, cash=7000, buy_status="none", valid=True)
        return funding.Check(**{**fields, **kw})

    def receipt(self, ref, now, qty, pending, net, **kw):
        data = self.check(filled=qty, pending=pending, net=net, sale_status="open" if pending else "filled").model_dump()
        return funding.Receipt(**{**data, "observed": now, "receipt_id": ref, "account_id": ACCOUNT,
                                  "sale_id": self.sale.id, **kw})

    def test_first_page_and_export(self):
        view = self.view()
        self.assertEqual(service.plan_report_meta(self.db, self.plan.plan_id, self.items)["plan_stats"]["buy"], 1)
        self.assertEqual(view["headline"] + "，" + view["caption"], "现在可挂2笔，另1笔等卖出，先别挂")
        self.assertEqual(view["counts"], dict(buy=1, sell=1, wait=1))
        self.assertEqual([r["name"] for r in view["ready"]], ["示例甲", "示例丙"])
        self.assertNotIn("19.90", str(view))
        page = self.page()
        for label in ("现在可挂2笔", "另1笔等卖出，先别挂", "核对卖出", "今天跳过", "12月15日，2项待核，今天不续挂"):
            self.assertIn(label, page)
        self.assertNotIn("19.90", page)
        self.assertNotIn("不影响今天", page)
        self.assertEqual(page.count('class="account" open'), 2)

    def test_two_fills_reconnect_and_one_notification(self):
        a = self.receipt("a", PART, 200, 300, 2397)
        b = self.receipt("b", DONE, 300, 0, 3595)
        for receipt in (a, a):
            state = self.record(receipt, PART)
            self.db.expire_all()
            self.assertEqual(self.view(PART)["waiting"][0]["filled"], 200)
            self.assertEqual(state["status"], "卖单不用补挂，买单继续等")
            self.assertEqual((state["filled"], state["pending"], state["uncovered"]), (200, 300, 0))
            self.assertNotIn("price", state)
            self.assertEqual(len(self.view(PART)["ready"]), 1)
        self.send.assert_not_called()
        state = self.record(b)
        self.assertEqual(state["status"], "条件满足，待本人复核")
        self.assertEqual((state["net"], state["cash"], state["cost"], state["usable"]), (5992, 7000, 5975, 5992))
        self.assertEqual((state["price"], state["quantity"]), ("19.90", 300))
        self.assertNotIn("price", self.view(DONE, False)["waiting"][0])
        self.buy.funding_note = "仅修改理由"
        for receipt in (b, a, b):
            self.record(receipt)
        self.send.assert_called_once()
        self.assertNotIn("19.90", str(self.send.call_args))
        self.assertNotIn("price", self.view(DONE.replace(hour=14, minute=30))["waiting"][0])

    def test_manual_records_never_send_or_change_positions(self):
        for _ in range(2):
            self.assertTrue(self.record(self.check())["satisfied"])
        self.assertFalse(self.sale.executed_qty)
        self.assertEqual(self.db.get(PositionAccount, ACCOUNT).available_cash, 100000)
        self.record(self.receipt("a", DONE, 500, 0, 5992))
        self.send.assert_not_called()

    def test_unknown_cancelled_insufficient_and_duplicate(self):
        for kwargs, status in [
            ({"sale_status":"cancelled"}, "请核对原单"), ({"sale_status":"rejected"}, "请核对原单"),
            ({"net":None}, "等资金更新"), ({"cash":None}, "等资金更新"), ({"cash":5974.99}, "等资金更新"),
            ({"net":5974.99}, "等资金更新"), ({"buy_status":"unknown"}, "待核"), ({"valid":None}, "待核"),
            ({"valid":False}, "条件已失效"), ({"pending":None}, "待核"), ({"buy_status":"placed"}, "已有买单")
        ]:
            with self.subTest(kwargs=kwargs):
                state = self.record(self.check(**kwargs))
                self.assertEqual(state["status"], status)
                self.assertNotIn("price", state)
        self.assertFalse(self.record(self.check()).get("satisfied"))
        self.send.assert_not_called()

    def test_skip_owner_sale_and_expiry(self):
        with self.assertRaises(LookupError):
            funding.load_plan(self.db, OWNER+1, self.plan.plan_id, START)
        for mismatch in ({"sale_id":self.direct.id},{"account_id":ACCOUNT+1}):
            with self.assertRaises(ValueError):
                self.record(self.receipt("a", DONE, 500, 0, 5992, **mismatch))
            self.db.rollback()
        self.record(None)
        state = self.record(self.receipt("b", DONE, 500, 0, 5992))
        self.assertEqual(state["status"], "今天已跳过")
        self.send.assert_not_called()
        with self.assertRaises(ValueError):
            self.record(self.check(), DONE.replace(hour=14,minute=30))
        self.plan.status = "superseded"
        self.db.commit()
        with self.assertRaises(ValueError):
            funding.load_plan(self.db, OWNER, self.plan.plan_id, DONE)

    def test_incomplete_never_means_no_orders(self):
        for items in ([], [self.hold]):
            state = funding.project(self.db, self.plan, items, START)
            self.assertEqual(state["headline"], "待核")
            self.assertNotIn("无需挂单", str(state))
        self.buy.text_matched = False
        self.assertEqual(self.view()["headline"], "待核")

    def test_all_hold_and_earlier_share(self):
        for item in self.items:
            self.db.delete(item)
        self.plan.report_id = "hold-all"
        holds = []
        for n in range(22):
            sym = SELL_SYMBOL if n % 11 == 0 else f"{600010 + n % 11}.SH"
            holds.append(TradePlanItem(plan_id=self.plan.plan_id, owner_user_id=OWNER, account_id=ACCOUNT+n%3,
                                       symbol=sym, name=f"示例{n%11+1}", action="hold", valid_until=self.plan.plan_date))
        self.db.add_all(holds)
        self.db.commit()
        view = service.morning_report_view(self.db, self.plan, holds, "")
        self.assertEqual(view["holdings"], "持仓22项（11只股票）")
        old = {k:view[k] for k in ("observed_at", "accounts", "watches", "plan_version", "headline", "caption")}
        old["v"] = 1
        upgraded = funding.upgrade_hold_snapshot(self.db, OWNER, self.plan.report_id, old)
        for state in (view, upgraded):
            page = render_share_page(title="早盘计划", meta={"morning":state, "plan_stats":service._plan_stats(holds)},
                                     content_md="", expires_on="2026-12-17")
            self.assertIn("持仓22项（11只股票）", page)
            self.assertIn("12月15日，2项待核，今天不续挂", page)
            self.assertIn("今日无需挂单", page)
            self.assertNotIn("不影响今天", page)
        self.assertEqual(funding.upgrade_hold_snapshot(self.db, OWNER+1, self.plan.report_id, old)["headline"], "待核")
        self.assertEqual(funding.upgrade_hold_snapshot(self.db, OWNER, "another", old)["headline"], "待核")
        import json
        summary = json.dumps({"plan_stats": service._plan_stats(holds)})
        share = ReportShare(share_id="d"*32, owner_user_id=OWNER, source_type="agent_report",
                            source_ref=self.plan.report_id, meta_json=summary, title="早盘挂单清单",
                            content_md="原始早盘报告", expires_at=datetime.utcnow() + timedelta(days=1))
        self.plan.status = "superseded"
        self.db.add(share)
        self.db.commit()
        html = share_api.share_page(share.share_id, self.db).body.decode()
        self.assertIn("持仓22项（11只股票）", html)
        self.assertIn("12月15日，2项待核，今天不续挂", html)
        self.assertNotIn("plan_review=", html)
        self.assertEqual(share.meta_json, summary)
        share.source_ref = "different"
        self.db.commit()
        self.assertNotIn("持仓22项（11只股票）", share_api.share_page(share.share_id, self.db).body.decode())

    def test_partial_and_then_cash_confirmation(self):
        self.assertEqual(self.record(self.receipt("b", DONE, 300, 0, 3595, cash=None))["status"], "请核对原单")
        self.assertEqual(self.record(self.receipt("a", PART, 200, 300, 2397))["status"], "等资金更新")
        self.send.assert_not_called()
        self.assertTrue(self.record(self.receipt("cash", DONE, 0, 0, 0))["satisfied"])
        self.send.assert_called_once()
        self.assertEqual(funding.reviewed_sales(self.db, self.plan, self.items), {self.sale.id})

    def test_prior_issue_on_the_affected_item_only(self):
        old = self.db.scalar(select(TradePlanItem).where(TradePlanItem.name=="旧单0"))
        self.buy.prior_sell_id = old.id
        state = self.record(self.check())
        self.assertIn("旧单0", state["message"])
        self.assertNotIn("旧单0", str(self.view(DONE)["ready"]))
        self.assertNotIn("price", state)

    def test_typed_link_round_trip(self):
        buy = {"account_id":ACCOUNT, "symbol":BUY_SYMBOL, "action":"buy", "trigger_type":"limit",
               "trigger_price":19.9, "quantity":300, "funding_sell_no":1, "buy_fee":5, "buy_before":"14:30"}
        self.assertTrue(self._save([self._sell(), buy])["saved"])
        self.assertFalse(self._save([self._sell(), dict(buy, funding_sell_no=2)])["saved"])
        self.assertFalse(self._save([self._sell(), dict(buy, buy_before="15:10")])["saved"])

    def test_replaced_waiting_plan_hides_price_and_rejects_old_review_actions(self):
        import json

        self.plan.report_id = "wait-for-sale"
        meta = service.plan_report_meta(self.db, self.plan.plan_id, self.items)
        meta["morning"] = service.morning_report_view(self.db, self.plan, self.items, "")
        share = ReportShare(share_id="d"*32, owner_user_id=OWNER, source_type="agent_report",
                            source_ref=self.plan.report_id, meta_json=json.dumps(meta), title="早盘计划",
                            content_md="不得回显 19.90 元等待单", expires_at=datetime.utcnow()+timedelta(days=1))
        self.db.add(share)
        self.db.commit()
        app = FastAPI()
        app.include_router(share_api.router)
        app.dependency_overrides[share_api.get_db] = lambda: self.db
        app.dependency_overrides[get_current_user] = lambda: AuthContext(
            user=SimpleNamespace(id=OWNER), permissions={"data:read", "data:write"})
        url = f"/api/plans/{self.plan.plan_id}/review"
        path = "/api/share/" + share.share_id
        with TestClient(app) as client:
            first = client.get(path).text
            self.assertIn("核对卖出", first)
            self.assertNotIn("19.90", first)
            self.assertEqual(client.get(url).status_code, 200)
            self.plan.status = "superseded"
            self.plan.superseded_at = self.clock
            self.db.commit()
            archive = client.get(path).text
            self.assertIn("本版已失效", archive)
            for hidden in ("核对卖出", "今天跳过", "19.90", "现在可挂", "已生效"):
                self.assertNotIn(hidden, archive)
            self.assertEqual(client.get(url).status_code, 409)
            self.assertEqual(client.post(f"{url}/{self.buy.id}", json=self.check().model_dump()).status_code, 409)
            self.assertEqual(client.post(f"{url}/{self.buy.id}/skip").status_code, 409)
            share.revoked_at = datetime.utcnow()
            self.db.commit()
            self.assertEqual(client.get(path).status_code, 410)
        self.send.assert_not_called()

    def test_review_api_private_and_manual_only(self):
        app = FastAPI()
        app.include_router(share_api.router)
        app.dependency_overrides[share_api.get_db] = lambda: self.db
        url = f"/api/plans/{self.plan.plan_id}/review"
        update = f"{url}/{self.buy.id}"
        user = SimpleNamespace(id=OWNER+1)
        permissions = {"data:read"}
        with TestClient(app) as client:
            self.assertEqual(client.get(url).status_code, 401)
            app.dependency_overrides[get_current_user] = lambda: AuthContext(user=user, permissions=permissions)
            self.assertEqual(client.get(url).status_code, 404)
            user.id = OWNER
            self.assertEqual(client.post(update+"/skip").status_code, 403)
            self.assertNotIn("19.90", client.get(url).text)
            permissions.add("data:write")
            self.assertEqual(client.post(update, json=self.receipt("x", START, 500, 0, 5992).model_dump(mode="json")).status_code, 422)
            response = client.post(update, json=self.check().model_dump())
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertIn("19.90", client.get(url).text)
            self.assertEqual(client.get(update+"/skip").status_code, 405)
            self.assertIn("今天已跳过", client.post(update+"/skip").text)
            self.assertNotIn("19.90", client.get(url).text)
            self.clock = service.to_utc(DONE.replace(hour=15))
            self.assertEqual(client.get(url).status_code, 409)
        self.send.assert_not_called()

    def test_placed_is_permanent_even_if_late_or_correcting_same_id(self):
        a = self.receipt("a", PART, 200, 300, 2397, buy_status="placed")
        b = self.receipt("b", DONE, 300, 0, 3595)
        self.record(b)
        for check in (a, b, self.check()):
            state = self.record(check)
            self.assertEqual(state["status"], "已有买单")
            self.assertNotIn("price", state)
        self.send.assert_not_called()

    def test_same_id_correction_to_placed_blocks_later_fill(self):
        self.record(self.receipt("a", PART, 200, 300, 2397, buy_status="unknown"))
        self.record(self.receipt("a", PART, 200, 300, 2397, buy_status="placed"))
        state = self.record(self.receipt("b", DONE, 300, 0, 3595))
        self.assertEqual(state["filled"], 500)
        self.assertEqual(state["status"], "已有买单")
        self.send.assert_not_called()

    def test_same_id_different_amount_requires_manual_review(self):
        self.record(self.receipt("a", PART, 200, 300, 2397))
        self.record(self.receipt("a", PART, 200, 300, 2250))
        state = self.record(self.receipt("b", DONE, 300, 0, 3595))
        self.assertEqual(state["status"], "待核")
        self.assertNotIn("price", state)
        self.assertEqual(state["filled"], 500)
        self.assertTrue(self.record(self.check())["satisfied"])
        self.send.assert_not_called()

    def test_changed_terms_need_new_confirmation_without_rearming_push(self):
        fill = self.receipt("a", DONE, 500, 0, 5992)
        self.record(fill)
        self.buy.buy_before = "14:50"
        later = DONE.replace(hour=14, minute=40)
        for state in (self.view(later)["waiting"][0], self.record(fill, later)):
            self.assertEqual(state["status"], "待核")
            self.assertNotIn("price", state)
        self.assertTrue(self.record(self.check(), later)["satisfied"])
        self.buy.buy_fee = 6
        self.assertNotIn("price", self.view(later)["waiting"][0])
        self.assertTrue(self.record(self.check(), later)["satisfied"])
        self.send.assert_called_once()

    def test_prior_only_can_check_and_skip_without_reviving_an_old_sale(self):
        old = self.db.scalar(select(TradePlanItem).where(TradePlanItem.name == "旧单0"))
        self.buy.funding_sell_no = None
        self.buy.prior_sell_id = old.id
        self.db.commit()
        state = self.view()["waiting"][0]
        self.assertTrue(state["editable"])
        self.assertTrue(state["prior_only"])
        self.assertEqual(state["target"], 100)
        self.assertIn("旧单0", state["message"])
        self.assertNotIn("等卖出", self.view()["caption"])
        self.assertIn("今天跳过", self.page())
        self.assertIn("核对旧账", self.page())
        with self.assertRaises(ValueError):
            self.record(self.receipt("x", DONE, 100, 0, 5992, sale_id=old.id))
        self.db.rollback()
        self.assertNotIn("price", self.record(self.check(filled=70, pending=30, sale_status="open")))
        self.assertTrue(self.record(self.check(filled=100))["satisfied"])
        self.assertEqual(self.record(None)["status"], "今天已跳过")
        self.assertEqual(self.record(self.check(filled=100))["status"], "今天已跳过")
        self.assertFalse(old.executed_qty)
        self.send.assert_not_called()

    def test_intraday_never_looks_up_old_sales_including_explicit_prior(self):
        self.buy.prior_sell_id = self.db.scalar(select(TradePlanItem.id).where(TradePlanItem.name == "旧单0"))
        self.db.commit()
        with (patch.object(funding, "previous_sales", side_effect=AssertionError("昨日对账")),
              patch.object(funding, "_prior_sale", side_effect=AssertionError("旧卖单"))):
            for no in (1, None):
                self.buy.funding_sell_no = no
                plan_id, summary, states, meta = intraday._plan(self.db, OWNER, PART)
                self.assertEqual(plan_id, self.plan.plan_id)
                self.assertNotRegex(str((summary, states, meta)), "旧单0|旧账|回款|19[.]90")
                self.assertEqual(meta["intraday"]["counts"]["buy"], 1)
                self.assertNotIn("条件待核", meta["intraday"]["caption"])
            self.plan.source = "weekly"
            self.db.commit()
            self.assertIsNone(intraday._plan(self.db, OWNER, PART)[0])
